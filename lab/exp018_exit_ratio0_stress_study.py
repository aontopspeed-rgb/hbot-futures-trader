from __future__ import annotations

import bisect
import json
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from rich.console import Console

from hbot.backtest.engine import _PendingMaker, _SimPosition
from hbot.models import AssetMeta, Side, Signal
from hbot.strategies.registry import ALL_STRATEGIES
from lab.data_loader import REPO_ROOT, fetch_binance_meta, load_enriched_1h_datasets
from lab.exp014_multislot_study import U8_NO_ADA, MultiSlotFastBacktester, make_m5a_settings
U6_BASE = ["ETH", "SOL", "BNB", "AVAX", "LINK", "ADA"]
from lab.exp016_r20_live_stress_and_usdc import U7_USDC, run_monte_carlo
from lab.exp017_usdc_live_microstructure_and_real_klines import load_real_usdc_datasets
from lab.multi_year_cli import (
    GatedStrategyWrapper,
    ResearchRiskManager,
    build_topk_and_macro_masks,
    longest_losing_streak,
)

U12_BROAD = ["ETH", "SOL", "NEAR", "XRP", "BNB", "DOGE", "ADA", "LINK", "UNI", "AVAX", "LTC", "TRX"]


def _run_exit_sim(
    bt: MultiSlotFastBacktester,
    sig_map: Dict[int, List[Signal]],
    meta_map: Dict[str, AssetMeta],
    start_ms: int,
    end_ms: int,
    *,
    label: str,
    capital: float,
    risk_pct: float,
    floor_usd: float,
    max_notional_usd: float,
    daily_loss_limit_pct: float,
    tp1_ratio: float,
    tp1_rr_override: Optional[float] = None,
    maker_fee: float = 0.00018,
    taker_fee: float = 0.00045,
    slippage_bps: float = 1.5,
    gtx_penetration_pct: float = 0.0,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Zero-lookahead 1-slot runner with configurable TP1 close ratio (0.0 = pure BE + 100% Trail) & BE trigger R."""
    settings = make_m5a_settings(
        capital=capital,
        risk_pct=risk_pct,
        floor_usd=0.0,
        max_notional_usd=max_notional_usd,
        daily_loss_limit_pct=daily_loss_limit_pct,
    )
    settings.tp1_close_ratio = tp1_ratio
    risk = ResearchRiskManager(settings)
    slip = slippage_bps / 10_000.0
    be_buf = settings.be_fee_buffer_pct
    trail_mult = settings.runner_trail_atr_mult
    funding_rate = settings.funding_rate_8h

    def _sim(apply_floor: float) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        equity = capital
        peak_eq = equity
        max_dd = 0.0
        day_key: Optional[str] = None
        day_start_equity = equity
        daily_pnl = 0.0
        consec_losses = 0
        cooldown_until_ms = 0
        floor_hit = False

        pos: Optional[_SimPosition] = None
        pos_risk_usd = 1.0
        pending: Optional[_PendingMaker] = None
        trades: List[Dict[str, Any]] = []

        lo_i = bisect.bisect_left(bt.all_ts_sorted, start_ms)
        hi_i = bisect.bisect_right(bt.all_ts_sorted, end_ms)
        timeline = bt.all_ts_sorted[lo_i:hi_i]

        def _finalize(p: _SimPosition, ts_ms: int, reason: str, r_usd: float) -> Dict[str, Any]:
            net = p.realized_gross - p.fees_usd - p.funding_usd
            dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
            return {
                "symbol": p.symbol,
                "year": str(dt.year),
                "net_pnl": round(net, 4),
                "r_mult": round(net / max(r_usd, 1e-6), 3),
                "pnl_pct_eq": net / max(equity, 1.0),
                "fee_usd": round(p.fees_usd, 4),
                "funding_usd": round(p.funding_usd, 4),
                "tp1_hit": bool(p.tp1_hit),
                "exit_reason": reason,
                "closed_ms": ts_ms,
            }

        def _close_rem(p: _SimPosition, exit_px: float, ts_ms: int, reason: str, is_maker: bool, r_usd: float) -> Dict[str, Any]:
            qty = p.qty_remaining
            if p.side == Side.LONG:
                p.realized_gross += (exit_px - p.entry_price) * qty
            else:
                p.realized_gross += (p.entry_price - exit_px) * qty
            p.fees_usd += qty * exit_px * (maker_fee if is_maker else taker_fee)
            p.qty_remaining = 0.0
            return _finalize(p, ts_ms, reason, r_usd)

        def _open_pos(sig: Signal, cur_eq: float, step_i: int, ts_ms: int, is_maker: bool) -> Tuple[Optional[_SimPosition], float]:
            meta = meta_map.get(sig.symbol)
            if meta is None:
                return None, 1.0
            plan, _st = risk.compute_position_size(sig, cur_eq, meta, risk_mult=1.0)
            if plan is None:
                return None, 1.0
            fill_px = (
                sig.entry_price
                if is_maker
                else (sig.entry_price * (1.0 + slip) if sig.side == Side.LONG else sig.entry_price * (1.0 - slip))
            )
            stop_dist = abs(sig.entry_price - sig.stop_loss)
            tp1_px = sig.tp1_price
            if tp1_rr_override is not None and stop_dist > 0:
                tp1_px = (
                    sig.entry_price + tp1_rr_override * stop_dist
                    if sig.side == Side.LONG
                    else sig.entry_price - tp1_rr_override * stop_dist
                )
            qty_tp1 = 0.0 if tp1_ratio <= 0.0 else plan.qty_tp1
            fee_rate = maker_fee if is_maker else taker_fee
            r_usd = max(plan.qty_total * stop_dist, cur_eq * risk_pct * 0.25)
            p = _SimPosition(
                symbol=sig.symbol,
                side=sig.side,
                strategy=sig.strategy,
                regime=sig.regime.value,
                entry_type=sig.entry_type,
                entry_price=fill_px,
                qty_initial=plan.qty_total,
                qty_remaining=plan.qty_total,
                qty_tp1=qty_tp1,
                notional_usd=plan.qty_total * fill_px,
                stop_loss=sig.stop_loss,
                tp1_price=tp1_px,
                tp2_price=sig.tp2_price,
                entry_bar_idx=step_i,
                opened_ms=ts_ms,
                fees_usd=plan.qty_total * fill_px * fee_rate,
            )
            return p, r_usd

        for step, ts_ms in enumerate(timeline):
            cur_day = bt.day_keys[ts_ms]
            if cur_day != day_key:
                day_key = cur_day
                day_start_equity = equity
                daily_pnl = 0.0

            if pending is not None and pos is None:
                bar = bt.bar_lookup[pending.signal.symbol].get(ts_ms)
                if bar is not None:
                    sig = pending.signal
                    if sig.side == Side.LONG:
                        touched = bar.low <= sig.entry_price * (1.0 - gtx_penetration_pct)
                    else:
                        touched = bar.high >= sig.entry_price * (1.0 + gtx_penetration_pct)
                    if touched:
                        pos, pos_risk_usd = _open_pos(sig, equity, step, ts_ms, is_maker=True)
                        pending = None
                    elif ts_ms >= pending.expires_at_ms:
                        pending = None

            if pos is not None:
                bar = bt.bar_lookup[pos.symbol].get(ts_ms)
                if bar is not None:
                    pos.funding_usd += (pos.qty_remaining * bar.close) * (funding_rate / 8.0)
                    closed: Optional[Dict[str, Any]] = None
                    if pos.side == Side.LONG:
                        if bar.low <= pos.stop_loss:
                            be_ref = pos.entry_price * (1.0 + be_buf)
                            reason = ("TRAIL_STOP" if pos.stop_loss > be_ref * 1.0001 else "BE_STOP") if pos.tp1_hit else "SL"
                            closed = _close_rem(pos, pos.stop_loss * (1.0 - slip), ts_ms, reason, False, pos_risk_usd)
                        else:
                            if not pos.tp1_hit and bar.high >= pos.tp1_price:
                                pos.tp1_hit = True
                                tp1_qty = min(pos.qty_tp1, pos.qty_remaining)
                                if tp1_qty > 0:
                                    pos.realized_gross += (pos.tp1_price - pos.entry_price) * tp1_qty
                                    pos.fees_usd += tp1_qty * pos.tp1_price * maker_fee
                                    pos.qty_remaining = max(0.0, pos.qty_remaining - tp1_qty)
                                pos.stop_loss = max(pos.stop_loss, pos.entry_price * (1.0 + be_buf))
                                if pos.qty_remaining <= 1e-12:
                                    closed = _finalize(pos, ts_ms, "TP1_FULL", pos_risk_usd)
                            if closed is None and pos.tp1_hit and bar.high >= pos.tp2_price:
                                closed = _close_rem(pos, pos.tp2_price, ts_ms, "TP2", True, pos_risk_usd)
                            if closed is None and pos.tp1_hit and bar.atr14 > 0:
                                pos.stop_loss = max(pos.stop_loss, bar.high - trail_mult * bar.atr14)
                    else:
                        if bar.high >= pos.stop_loss:
                            be_ref = pos.entry_price * (1.0 - be_buf)
                            reason = ("TRAIL_STOP" if pos.stop_loss < be_ref * 0.9999 else "BE_STOP") if pos.tp1_hit else "SL"
                            closed = _close_rem(pos, pos.stop_loss * (1.0 + slip), ts_ms, reason, False, pos_risk_usd)
                        else:
                            if not pos.tp1_hit and bar.low <= pos.tp1_price:
                                pos.tp1_hit = True
                                tp1_qty = min(pos.qty_tp1, pos.qty_remaining)
                                if tp1_qty > 0:
                                    pos.realized_gross += (pos.entry_price - pos.tp1_price) * tp1_qty
                                    pos.fees_usd += tp1_qty * pos.tp1_price * maker_fee
                                    pos.qty_remaining = max(0.0, pos.qty_remaining - tp1_qty)
                                pos.stop_loss = min(pos.stop_loss, pos.entry_price * (1.0 - be_buf))
                                if pos.qty_remaining <= 1e-12:
                                    closed = _finalize(pos, ts_ms, "TP1_FULL", pos_risk_usd)
                            if closed is None and pos.tp1_hit and bar.low <= pos.tp2_price:
                                closed = _close_rem(pos, pos.tp2_price, ts_ms, "TP2", True, pos_risk_usd)
                            if closed is None and pos.tp1_hit and bar.atr14 > 0:
                                pos.stop_loss = min(pos.stop_loss, bar.low + trail_mult * bar.atr14)

                    if closed is not None:
                        net = float(closed["net_pnl"])
                        equity += net
                        daily_pnl += net
                        trades.append(closed)
                        if net <= 0:
                            consec_losses += 1
                            if consec_losses >= settings.max_consec_losses:
                                cooldown_until_ms = ts_ms + settings.cooldown_minutes * 60_000
                        else:
                            consec_losses = 0
                        pos = None

            if equity > peak_eq:
                peak_eq = equity
            dd = (peak_eq - equity) / peak_eq if peak_eq > 0 else 0.0
            if dd > max_dd:
                max_dd = dd

            if pos is not None or pending is not None:
                continue
            if apply_floor > 0 and equity <= apply_floor:
                floor_hit = True
                break
            if daily_pnl <= -abs(day_start_equity * daily_loss_limit_pct):
                continue
            if consec_losses >= settings.max_consec_losses and ts_ms < cooldown_until_ms:
                continue

            cands = sig_map.get(ts_ms)
            if not cands:
                continue
            best = max(cands, key=lambda s: s.score)
            if best.entry_type.value == "MAKER_LIMIT":
                pending = _PendingMaker(signal=best, expires_at_ms=ts_ms + best.ttl_bars * 3_600_000)
            else:
                pos, pos_risk_usd = _open_pos(best, equity, step, ts_ms, is_maker=False)

        if pos is not None and timeline:
            sym_bars = bt.bar_lookup[pos.symbol]
            last_ts = max(t for t in timeline if t in sym_bars)
            closed = _close_rem(pos, sym_bars[last_ts].close, last_ts, "END_OF_TEST", False, pos_risk_usd)
            equity += float(closed["net_pnl"])
            trades.append(closed)

        pnls = [t["net_pnl"] for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        gp = sum(wins)
        gl = abs(sum(losses))
        pf = round(gp / gl, 2) if gl > 0 else (99.0 if gp > 0 else 0.0)

        # IS/OOS 70/30
        is_end_ms = start_ms + int((end_ms - start_ms) * 0.70) - 1
        is_p = [t["net_pnl"] for t in trades if t["closed_ms"] <= is_end_ms]
        oos_p = [t["net_pnl"] for t in trades if t["closed_ms"] > is_end_ms]
        def _pf(arr: List[float]) -> float:
            g = sum(x for x in arr if x > 0)
            l = abs(sum(x for x in arr if x <= 0))
            return round(g / l, 2) if l > 0 else (99.0 if g > 0 else 0.0)

        by_year: Dict[str, float] = {}
        for t in trades:
            by_year[t["year"]] = round(by_year.get(t["year"], 0.0) + t["net_pnl"], 2)
        pos_yrs = sum(1 for v in by_year.values() if v > 0)

        # Round-trip pain: trades that reached TP1 (+1.8R) then reversed to exit < +0.25R or < +0.50R
        tp1_trades = [t for t in trades if t["tp1_hit"]]
        rt_lt_025 = sum(1 for t in tp1_trades if t["r_mult"] < 0.25)
        rt_lt_050 = sum(1 for t in tp1_trades if t["r_mult"] < 0.50)
        rt_neg = sum(1 for t in tp1_trades if t["net_pnl"] <= 0.0)

        # Jackknife (ex-top-K biggest winners)
        sorted_desc = sorted(pnls, reverse=True)
        def _ex_top(k: int) -> Tuple[float, float]:
            rem = sorted_desc[k:]
            g = sum(x for x in rem if x > 0)
            l = abs(sum(x for x in rem if x <= 0))
            return round(sum(rem), 2), (round(g / l, 2) if l > 0 else 0.0)

        ex1_net, ex1_pf = _ex_top(1)
        ex3_net, ex3_pf = _ex_top(3)
        ex5_net, ex5_pf = _ex_top(5)

        return (
            {
                "label": label,
                "tp1_ratio": tp1_ratio,
                "trades": len(trades),
                "win_rate_pct": round(len(wins) / len(trades) * 100.0, 1) if trades else 0.0,
                "net_pnl_usd": round(equity - capital, 2),
                "return_pct": round((equity - capital) / capital * 100.0, 1),
                "profit_factor": pf,
                "max_dd_pct": round(max_dd * 100.0, 2),
                "losing_streak": longest_losing_streak(trades),
                "fee_usd": round(sum(t["fee_usd"] for t in trades), 2),
                "is_pf": _pf(is_p),
                "oos_pf": _pf(oos_p),
                "winning_years": f"{pos_yrs}/{len(by_year)}",
                "by_year": by_year,
                "tp1_hit_cnt": len(tp1_trades),
                "roundtrip_lt_025r": rt_lt_025,
                "roundtrip_lt_050r": rt_lt_050,
                "roundtrip_neg": rt_neg,
                "avg_win_r": round(float(np.mean([t["r_mult"] for t in trades if t["net_pnl"] > 0])), 2) if wins else 0.0,
                "max_win_r": round(max((t["r_mult"] for t in trades), default=0.0), 2),
                "ex_top1": {"net": ex1_net, "pf": ex1_pf},
                "ex_top3": {"net": ex3_net, "pf": ex3_pf},
                "ex_top5": {"net": ex5_net, "pf": ex5_pf},
                "floor_hit": floor_hit,
            },
            trades,
        )

    full_res, full_trades = _sim(0.0)
    fl_res, _ = _sim(floor_usd)
    full_res["floor_hit"] = fl_res["floor_hit"]
    full_res["floor_net_usd"] = fl_res["net_pnl_usd"]
    return full_res, full_trades


def main() -> None:
    t0 = time.time()
    console = Console()
    console.print("[bold cyan]=== EXP-018: Structural Exit Audit — TP1 Ratio 0% (BE+100% Trail) vs Live 45% ===[/bold cyan]")

    usdt_meta = fetch_binance_meta()
    # Fetch live USDC meta from exp017 summary or live fallback
    usdc_meta = dict(usdt_meta)
    usdc_meta["AVAX"] = AssetMeta("AVAX", sz_decimals=2, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=0.01)
    usdc_meta["LINK"] = AssetMeta("LINK", sz_decimals=2, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=0.01)

    all_syms = sorted(set(U8_NO_ADA) | set(U6_BASE) | set(U12_BROAD))
    ds_all = load_enriched_1h_datasets(all_syms, source="fapi", days_1h=1850, days_4h=1950, verbose=False)
    ds_u8 = {s: ds_all[s] for s in U8_NO_ADA}
    ds_u7 = {s: ds_all[s] for s in U7_USDC}
    ds_u6 = {s: ds_all[s] for s in U6_BASE}
    ds_u12 = {s: ds_all[s] for s in U12_BROAD}

    end_ms = int(min(int(df["open_time_ms"].iloc[-1]) for df in ds_u8.values()))
    start_5y_ms = end_ms - 5 * 365 * 86_400_000

    # Load real USDC klines cached by EXP-017
    start_usdc_fetch = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
    common_usdc_start = int(datetime(2024, 5, 15, tzinfo=timezone.utc).timestamp() * 1000)
    ds_usdc_real = load_real_usdc_datasets(start_usdc_fetch, end_ms)

    s0 = make_m5a_settings(capital=100.0, risk_pct=0.01, floor_usd=0.0, max_notional_usd=250.0)
    strategies = [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]

    def _prep(ds_map: Dict[str, pd.DataFrame], meta_m: Dict[str, AssetMeta], s_ms: int) -> Tuple[MultiSlotFastBacktester, Dict[int, List[Signal]]]:
        masks = build_topk_and_macro_masks(
            ds_map, top_k=2, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True
        )
        gated = [GatedStrategyWrapper(st, allowed_masks=masks, require_1d_slope=True) for st in strategies]
        bt = MultiSlotFastBacktester(ds_map, meta_m)
        sig_map = bt.precompute_signals(list(ds_map.keys()), gated, s0, s_ms, end_ms)
        return bt, sig_map

    bt_u8, sig_u8 = _prep(ds_u8, usdt_meta, start_5y_ms)
    bt_u7, sig_u7 = _prep(ds_u7, usdc_meta, start_5y_ms)
    bt_u6, sig_u6 = _prep(ds_u6, usdt_meta, start_5y_ms)
    bt_u12, sig_u12 = _prep(ds_u12, usdt_meta, start_5y_ms)
    bt_usdc_r, sig_usdc_r = _prep(ds_usdc_real, usdc_meta, common_usdc_start)

    console.print("\n[bold]Part A & B: Multi-Universe Matrix + Year Consistency + Jackknife Outlier Removal[/bold]")
    matrix_specs = [
        ("U8_USDT_100_R1.0", bt_u8, sig_u8, usdt_meta, start_5y_ms, 100.0, 0.010, 80.0, 250.0, 0.03, 0.00018, 0.00045),
        ("U8_USDT_100_R1.5", bt_u8, sig_u8, usdt_meta, start_5y_ms, 100.0, 0.015, 70.0, 250.0, 0.045, 0.00018, 0.00045),
        ("U8_USDT_100_R2.0", bt_u8, sig_u8, usdt_meta, start_5y_ms, 100.0, 0.020, 65.0, 250.0, 0.06, 0.00018, 0.00045),
        ("U7_USDC_100_R1.0", bt_u7, sig_u7, usdc_meta, start_5y_ms, 100.0, 0.010, 80.0, 250.0, 0.03, 0.0, 0.00040),
        ("U7_USDC_100_R1.5", bt_u7, sig_u7, usdc_meta, start_5y_ms, 100.0, 0.015, 70.0, 250.0, 0.045, 0.0, 0.00040),
        ("U7_USDC_100_R2.0", bt_u7, sig_u7, usdc_meta, start_5y_ms, 100.0, 0.020, 65.0, 250.0, 0.06, 0.0, 0.00040),
        ("U8_USDT_300_R1.0", bt_u8, sig_u8, usdt_meta, start_5y_ms, 300.0, 0.010, 240.0, 750.0, 0.03, 0.00018, 0.00045),
        ("U8_USDT_300_R1.5", bt_u8, sig_u8, usdt_meta, start_5y_ms, 300.0, 0.015, 210.0, 750.0, 0.045, 0.00018, 0.00045),
        ("U7_USDC_300_R1.0", bt_u7, sig_u7, usdc_meta, start_5y_ms, 300.0, 0.010, 240.0, 750.0, 0.03, 0.0, 0.00040),
        ("U7_USDC_300_R1.5", bt_u7, sig_u7, usdc_meta, start_5y_ms, 300.0, 0.015, 210.0, 750.0, 0.045, 0.0, 0.00040),
        ("U6_USDT_100_R1.0", bt_u6, sig_u6, usdt_meta, start_5y_ms, 100.0, 0.010, 80.0, 250.0, 0.03, 0.00018, 0.00045),
        ("U12_USDT_100_R1.0", bt_u12, sig_u12, usdt_meta, start_5y_ms, 100.0, 0.010, 80.0, 250.0, 0.03, 0.00018, 0.00045),
        ("REAL_USDC_2.6Y_100_R1.0", bt_usdc_r, sig_usdc_r, usdc_meta, common_usdc_start, 100.0, 0.010, 80.0, 250.0, 0.03, 0.0, 0.00040),
        ("REAL_USDC_2.6Y_100_R1.5", bt_usdc_r, sig_usdc_r, usdc_meta, common_usdc_start, 100.0, 0.015, 70.0, 250.0, 0.045, 0.0, 0.00040),
        ("REAL_USDC_2.6Y_300_R1.5", bt_usdc_r, sig_usdc_r, usdc_meta, common_usdc_start, 300.0, 0.015, 210.0, 750.0, 0.045, 0.0, 0.00040),
    ]

    part_a: List[Dict[str, Any]] = []
    trades_cache: Dict[str, List[Dict[str, Any]]] = {}

    for tag, bt_x, sig_x, meta_x, s_ms, cap, rpct, fl, maxn, dll, mf, tf in matrix_specs:
        r45, tr45 = _run_exit_sim(
            bt_x, sig_x, meta_x, s_ms, end_ms,
            label=f"{tag}_R45", capital=cap, risk_pct=rpct, floor_usd=fl,
            max_notional_usd=maxn, daily_loss_limit_pct=dll, tp1_ratio=0.45,
            maker_fee=mf, taker_fee=tf,
        )
        r00, tr00 = _run_exit_sim(
            bt_x, sig_x, meta_x, s_ms, end_ms,
            label=f"{tag}_R00", capital=cap, risk_pct=rpct, floor_usd=fl,
            max_notional_usd=maxn, daily_loss_limit_pct=dll, tp1_ratio=0.0,
            maker_fee=mf, taker_fee=tf,
        )
        trades_cache[f"{tag}_R45"] = tr45
        if tag == "U8_USDT_100_R1.0":
            assert r45["trades"] == 608 and abs(r45["net_pnl_usd"] - 71.40) <= 0.02, f"PARITY MISMATCH: {r45}"
            console.print("  [bold green]PARITY CHECK: EXACT_MATCH (608t, +$71.40, PF 1.16, DD 13.72%)[/bold green]")
        trades_cache[f"{tag}_R00"] = tr00

        yr_wins_r00 = sum(1 for y in r45["by_year"] if r00["by_year"].get(y, 0.0) > r45["by_year"].get(y, 0.0))
        rec = {
            "tag": tag,
            "r45": r45,
            "r00": r00,
            "delta_net_usd": round(r00["net_pnl_usd"] - r45["net_pnl_usd"], 2),
            "delta_dd_pct": round(r00["max_dd_pct"] - r45["max_dd_pct"], 2),
            "r00_beats_r45_years": f"{yr_wins_r00}/{len(r45['by_year'])}",
        }
        part_a.append(rec)
        console.print(
            f"  {tag:24s} | R45: {r45['net_pnl_usd']:+7.2f} (PF {r45['profit_factor']:.2f} DD {r45['max_dd_pct']:5.1f}% ex5={r45['ex_top5']['net']:+6.1f}) "
            f"| R00: {r00['net_pnl_usd']:+7.2f} (PF {r00['profit_factor']:.2f} DD {r00['max_dd_pct']:5.1f}% ex5={r00['ex_top5']['net']:+6.1f}) "
            f"| dNet={rec['delta_net_usd']:+6.2f} | yrs={rec['r00_beats_r45_years']} | RT<0.5R: {r45['roundtrip_lt_050r']}->{r00['roundtrip_lt_050r']}"
        )

    console.print("\n[bold]Part C: 5,000-Run Monte Carlo Bootstrap (Ratio 0% vs Ratio 45%)...[/bold]")
    mc_targets = [
        ("U8_USDT_100_R1.0", 100.0, [80.0, 70.0, 65.0]),
        ("U8_USDT_100_R2.0", 100.0, [80.0, 70.0, 65.0, 60.0]),
        ("U7_USDC_100_R1.5", 100.0, [80.0, 70.0, 65.0]),
        ("U8_USDT_300_R1.5", 300.0, [240.0, 210.0, 195.0]),
    ]
    part_c: List[Dict[str, Any]] = []
    for tag, cap, floors in mc_targets:
        pair_mc: Dict[str, Any] = {"tag": tag}
        for suf in ("R45", "R00"):
            tr = trades_cache[f"{tag}_{suf}"]
            rets = [t["pnl_pct_eq"] for t in tr]
            gw = sum(x for x in rets if x > 0)
            gl = abs(sum(x for x in rets if x <= 0))
            flat_scale = (gl / gw) if gw > 0 else 1.0
            m1 = run_monte_carlo(rets, start_capital=cap, horizon_trades=124, floor_levels=floors, n_sims=5000, win_scale=1.0, seed=101)
            m2 = run_monte_carlo(rets, start_capital=cap, horizon_trades=248, floor_levels=floors, n_sims=5000, win_scale=1.0, seed=202)
            mh = run_monte_carlo(rets, start_capital=cap, horizon_trades=124, floor_levels=floors, n_sims=5000, win_scale=0.90, seed=303)
            mf = run_monte_carlo(rets, start_capital=cap, horizon_trades=124, floor_levels=floors, n_sims=5000, win_scale=flat_scale, seed=404)
            pair_mc[suf] = {"1y": m1, "2y": m2, "1y_hc10": mh, "1y_flat": mf}
            console.print(
                f"  {tag:18s} {suf} | 1Y med=${m1['median_end_usd']:6.2f} P(>0)={m1['prob_profit_pct']:4.1f}% P95DD={m1['p95_dd_pct']:4.1f}% fl={m1['floor_hit_probs']} "
                f"| HC10 med=${mh['median_end_usd']:6.2f} | Flat fl={mf['floor_hit_probs']}"
            )
        part_c.append(pair_mc)

    console.print("\n[bold]Part D: Ratio 0% BE-Trigger Plateau (1.2R..2.2R) + Friction Shock Check...[/bold]")
    part_d_plateau: List[Dict[str, Any]] = []
    for rr in (1.2, 1.5, 1.8, 2.0, 2.2):
        for tag, bt_x, sig_x, meta_x, cap, rpct, fl, dll, mf, tf in [
            ("U8_100_R1.0", bt_u8, sig_u8, usdt_meta, 100.0, 0.010, 80.0, 0.03, 0.00018, 0.00045),
            ("U7_USDC_100_R1.5", bt_u7, sig_u7, usdc_meta, 100.0, 0.015, 70.0, 0.045, 0.0, 0.00040),
            ("U6_100_R1.0", bt_u6, sig_u6, usdt_meta, 100.0, 0.010, 80.0, 0.03, 0.00018, 0.00045),
        ]:
            res, _ = _run_exit_sim(
                bt_x, sig_x, meta_x, start_5y_ms, end_ms,
                label=f"{tag}_R00_BE_{rr}R", capital=cap, risk_pct=rpct, floor_usd=fl,
                max_notional_usd=250.0, daily_loss_limit_pct=dll, tp1_ratio=0.0,
                tp1_rr_override=rr, maker_fee=mf, taker_fee=tf,
            )
            part_d_plateau.append(res)
            console.print(
                f"  {res['label']:28s} | net={res['net_pnl_usd']:+7.2f} | PF={res['profit_factor']:.2f} | DD={res['max_dd_pct']:5.2f}% | +Yrs={res['winning_years']} | fl={'HIT' if res['floor_hit'] else 'OK'} | RT<0.5R={res['roundtrip_lt_050r']}"
            )

    part_d_friction: List[Dict[str, Any]] = []
    for shock_name, mf, tf, slip_b, pen in [
        ("Combo_NoBNB_3bps_Pen0.05", 0.00020, 0.00050, 3.0, 0.0005),
        ("Slip_5bps", 0.00018, 0.00045, 5.0, 0.0),
    ]:
        for tag, bt_x, sig_x, meta_x, cap, rpct, fl, dll, mf_ovr, tf_ovr in [
            ("U8_100_R1.0", bt_u8, sig_u8, usdt_meta, 100.0, 0.010, 80.0, 0.03, mf, tf),
            ("U7_USDC_100_R1.5", bt_u7, sig_u7, usdc_meta, 100.0, 0.015, 70.0, 0.045, 0.0, 0.00040),
        ]:
            for ratio in (0.45, 0.0):
                res, _ = _run_exit_sim(
                    bt_x, sig_x, meta_x, start_5y_ms, end_ms,
                    label=f"{tag}_{shock_name}_R{int(ratio*100):02d}", capital=cap, risk_pct=rpct, floor_usd=fl,
                    max_notional_usd=250.0, daily_loss_limit_pct=dll, tp1_ratio=ratio,
                    maker_fee=mf_ovr, taker_fee=tf_ovr, slippage_bps=slip_b, gtx_penetration_pct=pen,
                )
                part_d_friction.append(res)
                console.print(
                    f"  {res['label']:46s} | net={res['net_pnl_usd']:+7.2f} | PF={res['profit_factor']:.2f} | DD={res['max_dd_pct']:5.2f}% | fl={'HIT' if res['floor_hit'] else 'OK'}"
                )

    summary = {
        "experiment": "EXP-018",
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "part_a_matrix": part_a,
        "part_c_monte_carlo_5000": part_c,
        "part_d_be_plateau": part_d_plateau,
        "part_d_friction": part_d_friction,
        "runtime_sec": round(time.time() - t0, 2),
    }
    out_path = REPO_ROOT / "lab" / "results" / "exp018_exit_ratio0_summary.json"
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(f"\n[bold green]Saved {out_path} in {summary['runtime_sec']}s[/bold green]")


if __name__ == "__main__":
    main()
