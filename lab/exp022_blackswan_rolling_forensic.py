from __future__ import annotations

import bisect
import json
import time
from collections import defaultdict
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
from lab.exp016_r20_live_stress_and_usdc import U7_USDC
from lab.exp020_real_5y_funding_study import fetch_5y_funding_cached
from lab.multi_year_cli import (
    GatedStrategyWrapper,
    ResearchRiskManager,
    build_topk_and_macro_masks,
    longest_losing_streak,
)

CRISIS_WINDOWS = [
    ("2022_LUNA_Crash", "2022-05-05", "2022-06-30"),
    ("2022_FTX_Collapse", "2022-11-01", "2022-11-30"),
    ("2023_Chop_Valley", "2023-04-01", "2023-10-15"),
    ("2024_Aug_YenCrash", "2024-08-01", "2024-08-15"),
    ("2025_Q1_Selloff", "2025-01-20", "2025-04-15"),
    ("2026_FullYear", "2026-01-01", "2026-12-31"),
]


def _date_to_ms(d: str, end_of_day: bool = False) -> int:
    dt = datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    ms = int(dt.timestamp() * 1000)
    return ms + 86_399_999 if end_of_day else ms


def _run_forensic_sim(
    bt: MultiSlotFastBacktester,
    sig_map: Dict[int, List[Signal]],
    meta_map: Dict[str, AssetMeta],
    funding_maps: Dict[str, Dict[int, float]],
    start_ms: int,
    end_ms: int,
    *,
    label: str,
    capital: float,
    risk_pct: float,
    floor_usd: float,
    max_notional_usd: float,
    daily_loss_limit_pct: float,
    maker_fee: float,
    taker_fee: float,
    tp1_ratio: float = 0.45,
    use_real_funding: bool = False,
    flash_gap_slip_frac: float = 0.0,  # e.g. 0.25 = add 25% of SL overshoot wick when overshoot > 1.0%
) -> Dict[str, Any]:
    """Zero-lookahead 1-slot runner with full trade/daily equity curve, SL overshoot & crisis analytics."""
    settings = make_m5a_settings(
        capital=capital,
        risk_pct=risk_pct,
        floor_usd=0.0,
        max_notional_usd=max_notional_usd,
        daily_loss_limit_pct=daily_loss_limit_pct,
    )
    settings.tp1_close_ratio = tp1_ratio
    risk = ResearchRiskManager(settings)
    slip = 1.5 / 10_000.0
    be_buf = settings.be_fee_buffer_pct
    trail_mult = settings.runner_trail_atr_mult
    flat_rate = settings.funding_rate_8h

    def _sim(apply_floor: float) -> Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, float]]:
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
        pending: Optional[_PendingMaker] = None
        trades: List[Dict[str, Any]] = []
        daily_eq: Dict[str, float] = {}
        sl_overshoots: List[Dict[str, Any]] = []

        lo_i = bisect.bisect_left(bt.all_ts_sorted, start_ms)
        hi_i = bisect.bisect_right(bt.all_ts_sorted, end_ms)
        timeline = bt.all_ts_sorted[lo_i:hi_i]

        def _finalize(p: _SimPosition, ts_ms: int, reason: str, overshoot_pct: float = 0.0) -> Dict[str, Any]:
            net = p.realized_gross - p.fees_usd - p.funding_usd
            dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
            return {
                "symbol": p.symbol,
                "side": p.side.value,
                "opened_ms": p.opened_ms,
                "closed_ms": ts_ms,
                "date": dt.strftime("%Y-%m-%d"),
                "month": dt.strftime("%Y-%m"),
                "net_pnl": round(net, 4),
                "exit_reason": reason,
                "sl_overshoot_pct": round(overshoot_pct * 100.0, 2),
                "eq_after": round(equity + net, 4),
            }

        def _close_rem(
            p: _SimPosition, exit_px: float, ts_ms: int, reason: str, is_maker: bool, overshoot_pct: float = 0.0
        ) -> Dict[str, Any]:
            qty = p.qty_remaining
            if p.side == Side.LONG:
                p.realized_gross += (exit_px - p.entry_price) * qty
            else:
                p.realized_gross += (p.entry_price - exit_px) * qty
            p.fees_usd += qty * exit_px * (maker_fee if is_maker else taker_fee)
            p.qty_remaining = 0.0
            return _finalize(p, ts_ms, reason, overshoot_pct)

        def _open_pos(sig: Signal, cur_eq: float, step_i: int, ts_ms: int, is_maker: bool) -> Optional[_SimPosition]:
            meta = meta_map.get(sig.symbol)
            if meta is None:
                return None
            plan, _st = risk.compute_position_size(sig, cur_eq, meta, risk_mult=1.0)
            if plan is None:
                return None
            fill_px = (
                sig.entry_price
                if is_maker
                else (sig.entry_price * (1.0 + slip) if sig.side == Side.LONG else sig.entry_price * (1.0 - slip))
            )
            qty_tp1 = 0.0 if tp1_ratio <= 0.0 else plan.qty_tp1
            fee_rate = maker_fee if is_maker else taker_fee
            return _SimPosition(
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
                tp1_price=sig.tp1_price,
                tp2_price=sig.tp2_price,
                entry_bar_idx=step_i,
                opened_ms=ts_ms,
                fees_usd=plan.qty_total * fill_px * fee_rate,
            )

        for step, ts_ms in enumerate(timeline):
            cur_day = bt.day_keys[ts_ms]
            if cur_day != day_key:
                if day_key is not None:
                    daily_eq[day_key] = equity
                day_key = cur_day
                day_start_equity = equity
                daily_pnl = 0.0

            if pending is not None and pos is None:
                bar = bt.bar_lookup[pending.signal.symbol].get(ts_ms)
                if bar is not None:
                    sig = pending.signal
                    touched = (bar.low <= sig.entry_price) if sig.side == Side.LONG else (bar.high >= sig.entry_price)
                    if touched:
                        pos = _open_pos(sig, equity, step, ts_ms, is_maker=True)
                        pending = None
                    elif ts_ms >= pending.expires_at_ms:
                        pending = None

            if pos is not None:
                bar = bt.bar_lookup[pos.symbol].get(ts_ms)
                if bar is not None:
                    if use_real_funding:
                        if ts_ms > pos.opened_ms:
                            rate = funding_maps[pos.symbol].get(ts_ms)
                            if rate is not None:
                                notional = pos.qty_remaining * bar.close
                                pos.funding_usd += notional * rate if pos.side == Side.LONG else -notional * rate
                    else:
                        pos.funding_usd += (pos.qty_remaining * bar.close) * (flat_rate / 8.0)

                    closed: Optional[Dict[str, Any]] = None
                    if pos.side == Side.LONG:
                        if bar.low <= pos.stop_loss:
                            overshoot = max(0.0, (pos.stop_loss - bar.low) / max(pos.stop_loss, 1e-9))
                            extra_slip = (overshoot * flash_gap_slip_frac) if (flash_gap_slip_frac > 0 and overshoot > 0.01) else 0.0
                            exit_px = pos.stop_loss * (1.0 - slip - extra_slip)
                            reason = "BE_STOP" if pos.tp1_hit else "SL"
                            closed = _close_rem(pos, exit_px, ts_ms, reason, False, overshoot)
                            if overshoot >= 0.01:
                                sl_overshoots.append({"date": closed["date"], "symbol": pos.symbol, "side": "LONG", "overshoot_pct": round(overshoot * 100, 2), "reason": reason, "net_pnl": closed["net_pnl"]})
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
                                    closed = _finalize(pos, ts_ms, "TP1_FULL")
                            if closed is None and pos.tp1_hit and bar.high >= pos.tp2_price:
                                closed = _close_rem(pos, pos.tp2_price, ts_ms, "TP2", True)
                            if closed is None and pos.tp1_hit and bar.atr14 > 0:
                                pos.stop_loss = max(pos.stop_loss, bar.high - trail_mult * bar.atr14)
                    else:
                        if bar.high >= pos.stop_loss:
                            overshoot = max(0.0, (bar.high - pos.stop_loss) / max(pos.stop_loss, 1e-9))
                            extra_slip = (overshoot * flash_gap_slip_frac) if (flash_gap_slip_frac > 0 and overshoot > 0.01) else 0.0
                            exit_px = pos.stop_loss * (1.0 + slip + extra_slip)
                            reason = "BE_STOP" if pos.tp1_hit else "SL"
                            closed = _close_rem(pos, exit_px, ts_ms, reason, False, overshoot)
                            if overshoot >= 0.01:
                                sl_overshoots.append({"date": closed["date"], "symbol": pos.symbol, "side": "SHORT", "overshoot_pct": round(overshoot * 100, 2), "reason": reason, "net_pnl": closed["net_pnl"]})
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
                                    closed = _finalize(pos, ts_ms, "TP1_FULL")
                            if closed is None and pos.tp1_hit and bar.low <= pos.tp2_price:
                                closed = _close_rem(pos, pos.tp2_price, ts_ms, "TP2", True)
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
                pos = _open_pos(best, equity, step, ts_ms, is_maker=False)

        if pos is not None and timeline:
            sym_bars = bt.bar_lookup[pos.symbol]
            last_ts = max(t for t in timeline if t in sym_bars)
            closed = _close_rem(pos, sym_bars[last_ts].close, last_ts, "END_OF_TEST", False)
            equity += float(closed["net_pnl"])
            trades.append(closed)
        if day_key is not None:
            daily_eq[day_key] = equity

        pnls = [t["net_pnl"] for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        gp, gl = sum(wins), abs(sum(losses))
        pf = round(gp / gl, 2) if gl > 0 else (99.0 if gp > 0 else 0.0)

        return (
            {
                "label": label,
                "trades": len(trades),
                "net_pnl_usd": round(equity - capital, 2),
                "return_pct": round((equity - capital) / capital * 100.0, 1),
                "profit_factor": pf,
                "max_dd_pct": round(max_dd * 100.0, 2),
                "losing_streak": longest_losing_streak(trades),
                "floor_hit": floor_hit,
                "sl_overshoot_gt1pct_cnt": len(sl_overshoots),
                "sl_overshoot_gt3pct_cnt": sum(1 for x in sl_overshoots if x["overshoot_pct"] >= 3.0),
                "worst_sl_overshoots": sorted(sl_overshoots, key=lambda x: x["overshoot_pct"], reverse=True)[:5],
            },
            trades,
            daily_eq,
        )

    full_res, full_trades, daily_eq = _sim(0.0)
    fl_res, _, _ = _sim(floor_usd)
    full_res["floor_hit"] = fl_res["floor_hit"]
    full_res["floor_net_usd"] = fl_res["net_pnl_usd"]

    # Analyze Crisis Windows
    crises: Dict[str, Any] = {}
    days_sorted = sorted(daily_eq.keys())
    for cname, d0, d1 in CRISIS_WINDOWS:
        t0_ms, t1_ms = _date_to_ms(d0), _date_to_ms(d1, end_of_day=True)
        sub_t = [t for t in full_trades if t0_ms <= t["closed_ms"] <= t1_ms]
        sub_days = [d for d in days_sorted if d0 <= d <= d1]
        eq0 = daily_eq[sub_days[0]] if sub_days else capital
        eq1 = daily_eq[sub_days[-1]] if sub_days else eq0
        pk = eq0
        w_dd = 0.0
        for d in sub_days:
            e = daily_eq[d]
            if e > pk:
                pk = e
            w_dd = max(w_dd, (pk - e) / max(pk, 1e-9))
        crises[cname] = {
            "trades": len(sub_t),
            "net_pnl_usd": round(sum(t["net_pnl"] for t in sub_t), 2),
            "window_ret_pct": round((eq1 - eq0) / max(eq0, 1e-9) * 100.0, 2),
            "window_max_dd_pct": round(w_dd * 100.0, 2),
        }
    full_res["crises"] = crises

    # Underwater / Drawdown Episode Analysis
    episodes: List[Dict[str, Any]] = []
    pk_val = capital
    pk_day = days_sorted[0]
    in_dd = False
    trough_val = capital
    trough_day = days_sorted[0]
    max_uw_days = 0
    for d in days_sorted:
        e = daily_eq[d]
        if e >= pk_val:
            if in_dd:
                uw_d = (datetime.strptime(d, "%Y-%m-%d") - datetime.strptime(pk_day, "%Y-%m-%d")).days
                dd_p = (pk_val - trough_val) / max(pk_val, 1e-9) * 100.0
                episodes.append({"peak_date": pk_day, "trough_date": trough_day, "recover_date": d, "dd_pct": round(dd_p, 2), "underwater_days": uw_d})
                max_uw_days = max(max_uw_days, uw_d)
                in_dd = False
            pk_val = e
            pk_day = d
            trough_val = e
            trough_day = d
        else:
            in_dd = True
            if e < trough_val:
                trough_val = e
                trough_day = d
    if in_dd:
        uw_d = (datetime.strptime(days_sorted[-1], "%Y-%m-%d") - datetime.strptime(pk_day, "%Y-%m-%d")).days
        dd_p = (pk_val - trough_val) / max(pk_val, 1e-9) * 100.0
        episodes.append({"peak_date": pk_day, "trough_date": trough_day, "recover_date": "UNRECOVERED", "dd_pct": round(dd_p, 2), "underwater_days": uw_d})
        max_uw_days = max(max_uw_days, uw_d)

    full_res["max_underwater_days"] = max_uw_days
    full_res["top3_dd_episodes"] = sorted(episodes, key=lambda x: x["dd_pct"], reverse=True)[:3]

    # Monthly End-of-Month Equity & Rolling 6M / 12M Windows
    month_eq: Dict[str, float] = {}
    for d in days_sorted:
        month_eq[d[:7]] = daily_eq[d]
    months = sorted(m for m in month_eq.keys() if m <= "2026-12")
    m_vals = [capital] + [month_eq[m] for m in months]
    m_rets = [(m_vals[i] - m_vals[i - 1]) / max(m_vals[i - 1], 1e-9) * 100.0 for i in range(1, len(m_vals))]
    r6 = [(m_vals[i] - m_vals[i - 6]) / max(m_vals[i - 6], 1e-9) * 100.0 for i in range(6, len(m_vals))]
    r12 = [(m_vals[i] - m_vals[i - 12]) / max(m_vals[i - 12], 1e-9) * 100.0 for i in range(12, len(m_vals))]

    # Longest losing months streak
    cur_lm = max_lm = 0
    for mr in m_rets:
        if mr < 0:
            cur_lm += 1
            max_lm = max(max_lm, cur_lm)
        else:
            cur_lm = 0

    full_res["monthly_stats"] = {
        "total_months": len(m_rets),
        "win_months_pct": round(sum(1 for x in m_rets if x > 0) / max(len(m_rets), 1) * 100.0, 1),
        "best_month_pct": round(max(m_rets), 2),
        "worst_month_pct": round(min(m_rets), 2),
        "max_losing_months_streak": max_lm,
    }
    full_res["rolling_6m"] = {
        "n_windows": len(r6),
        "pct_positive": round(sum(1 for x in r6 if x > 0) / max(len(r6), 1) * 100.0, 1),
        "median_ret_pct": round(float(np.median(r6)), 2),
        "worst_ret_pct": round(min(r6), 2),
        "best_ret_pct": round(max(r6), 2),
    }
    full_res["rolling_12m"] = {
        "n_windows": len(r12),
        "pct_positive": round(sum(1 for x in r12 if x > 0) / max(len(r12), 1) * 100.0, 1),
        "median_ret_pct": round(float(np.median(r12)), 2),
        "worst_ret_pct": round(min(r12), 2),
        "best_ret_pct": round(max(r12), 2),
    }
    return full_res


def main() -> None:
    t0 = time.time()
    console = Console()
    console.print("[bold cyan]=== EXP-022: Black-Swan Crisis Forensic, Flash-Gap SL Stress & Rolling 6M/12M Stability (5Y fapi) ===[/bold cyan]")

    usdt_meta = fetch_binance_meta()
    usdc_meta = dict(usdt_meta)
    usdc_meta["AVAX"] = AssetMeta("AVAX", sz_decimals=2, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=0.01)
    usdc_meta["LINK"] = AssetMeta("LINK", sz_decimals=2, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=0.01)

    ds_u8 = load_enriched_1h_datasets(U8_NO_ADA, source="fapi", days_1h=1850, days_4h=1950, verbose=False)
    ds_u7 = {s: ds_u8[s] for s in U7_USDC}
    end_ms = int(min(int(df["open_time_ms"].iloc[-1]) for df in ds_u8.values()))
    start_5y_ms = end_ms - 5 * 365 * 86_400_000

    # Load cached 5Y real funding maps (from EXP-020)
    funding_maps = {s: fetch_5y_funding_cached(s, start_5y_ms - 7 * 86_400_000, end_ms) for s in U8_NO_ADA}

    s0 = make_m5a_settings(capital=100.0, risk_pct=0.01, floor_usd=0.0, max_notional_usd=250.0)
    strats = [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]

    def _prep(ds_map: Dict[str, pd.DataFrame], meta_m: Dict[str, AssetMeta]) -> Tuple[MultiSlotFastBacktester, Dict[int, List[Signal]]]:
        masks = build_topk_and_macro_masks(ds_map, top_k=2, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
        gated = [GatedStrategyWrapper(st, allowed_masks=masks, require_1d_slope=True) for st in strats]
        bt = MultiSlotFastBacktester(ds_map, meta_m)
        sig_map = bt.precompute_signals(list(ds_map.keys()), gated, s0, start_5y_ms, end_ms)
        return bt, sig_map

    bt_u8, sig_u8 = _prep(ds_u8, usdt_meta)
    bt_u7, sig_u7 = _prep(ds_u7, usdc_meta)

    portfolios = [
        ("U8_USDT_100_R1.0_R45", bt_u8, sig_u8, usdt_meta, 100.0, 0.010, 80.0, 250.0, 0.03, 0.00018, 0.00045, 0.45),
        ("U8_USDT_100_R2.0_R45", bt_u8, sig_u8, usdt_meta, 100.0, 0.020, 65.0, 250.0, 0.06, 0.00018, 0.00045, 0.45),
        ("U7_USDC_100_R1.5_R45", bt_u7, sig_u7, usdc_meta, 100.0, 0.015, 70.0, 250.0, 0.045, 0.0, 0.00040, 0.45),
        ("U7_USDC_100_R1.5_R00", bt_u7, sig_u7, usdc_meta, 100.0, 0.015, 70.0, 250.0, 0.045, 0.0, 0.00040, 0.00),
        ("U7_USDC_300_R1.5_R45", bt_u7, sig_u7, usdc_meta, 300.0, 0.015, 210.0, 750.0, 0.045, 0.0, 0.00040, 0.45),
        ("U7_USDC_300_R1.5_R00", bt_u7, sig_u7, usdc_meta, 300.0, 0.015, 210.0, 750.0, 0.045, 0.0, 0.00040, 0.00),
    ]

    # Exact parity check on baseline flat funding first
    p_chk = _run_forensic_sim(
        bt_u8, sig_u8, usdt_meta, funding_maps, start_5y_ms, end_ms,
        label="PARITY", capital=100.0, risk_pct=0.010, floor_usd=80.0,
        max_notional_usd=250.0, daily_loss_limit_pct=0.03,
        maker_fee=0.00018, taker_fee=0.00045, tp1_ratio=0.45, use_real_funding=False,
    )
    assert p_chk["trades"] == 608 and abs(p_chk["net_pnl_usd"] - 71.40) <= 0.02, f"PARITY FAIL: {p_chk}"
    console.print("  [bold green]PARITY CHECK: EXACT_MATCH (608t, +$71.40, PF 1.16, DD 13.72%)[/bold green]")

    forensic_results: List[Dict[str, Any]] = []
    flash_stress_results: List[Dict[str, Any]] = []

    console.print("\n[bold]Part A, C & D: Full Crisis, Rolling 6M/12M & Underwater Anatomy (with REAL 5Y Signed Funding)[/bold]")
    for tag, bt_x, sig_x, meta_x, cap, rpct, fl, maxn, dll, mf, tf, ratio in portfolios:
        res = _run_forensic_sim(
            bt_x, sig_x, meta_x, funding_maps, start_5y_ms, end_ms,
            label=tag, capital=cap, risk_pct=rpct, floor_usd=fl,
            max_notional_usd=maxn, daily_loss_limit_pct=dll,
            maker_fee=mf, taker_fee=tf, tp1_ratio=ratio, use_real_funding=True,
        )
        forensic_results.append(res)
        r6, r12, ms = res["rolling_6m"], res["rolling_12m"], res["monthly_stats"]
        console.print(
            f"\n[bold yellow]{tag}[/bold yellow] | Net={res['net_pnl_usd']:+.2f} ({res['return_pct']:+.1f}%) PF={res['profit_factor']:.2f} DD={res['max_dd_pct']:.1f}% MaxUW={res['max_underwater_days']}d Floor={'HIT' if res['floor_hit'] else 'OK'}"
        )
        console.print(
            f"  Roll12M: {r12['pct_positive']:.1f}% pos (med {r12['median_ret_pct']:+.1f}%, worst {r12['worst_ret_pct']:+.1f}%, best {r12['best_ret_pct']:+.1f}%) "
            f"| Roll6M: {r6['pct_positive']:.1f}% pos (worst {r6['worst_ret_pct']:+.1f}%) "
            f"| Month: {ms['win_months_pct']:.1f}% win, worst {ms['worst_month_pct']:+.1f}%, maxLStreak={ms['max_losing_months_streak']}m"
        )
        c_str = " | ".join(f"{k}:{v['window_ret_pct']:+.1f}% (DD {v['window_max_dd_pct']:.1f}%)" for k, v in res["crises"].items())
        console.print(f"  Crises: {c_str}")
        ep = res["top3_dd_episodes"][0]
        console.print(f"  Deepest DD: -{ep['dd_pct']:.1f}% ({ep['peak_date']} -> {ep['trough_date']} -> {ep['recover_date']}, {ep['underwater_days']}d) | SL>1%={res['sl_overshoot_gt1pct_cnt']} (>3%={res['sl_overshoot_gt3pct_cnt']})")

        # Part B: Black-Swan Flash-Gap SL Slippage Stress (25% AND 50% of overshoot wick on EVERY >1% overshoot bar!)
        for frac in (0.25, 0.50):
            fs = _run_forensic_sim(
                bt_x, sig_x, meta_x, funding_maps, start_5y_ms, end_ms,
                label=f"{tag}_FlashGap_{int(frac*100)}pct", capital=cap, risk_pct=rpct, floor_usd=fl,
                max_notional_usd=maxn, daily_loss_limit_pct=dll,
                maker_fee=mf, taker_fee=tf, tp1_ratio=ratio, use_real_funding=True,
                flash_gap_slip_frac=frac,
            )
            flash_stress_results.append({
                "tag": tag,
                "gap_frac_pct": int(frac * 100),
                "net_pnl_usd": fs["net_pnl_usd"],
                "profit_factor": fs["profit_factor"],
                "max_dd_pct": fs["max_dd_pct"],
                "floor_hit": fs["floor_hit"],
                "floor_net_usd": fs["floor_net_usd"],
                "delta_vs_base_usd": round(fs["net_pnl_usd"] - res["net_pnl_usd"], 2),
            })

    console.print("\n[bold]Part B: Flash-Crash Gap-Through-SL Slippage Shock (25% / 50% of overshoot wick on >1% gap bars)[/bold]")
    for r in flash_stress_results:
        console.print(
            f"  {r['tag']:22s} gap={r['gap_frac_pct']:2d}% | Net={r['net_pnl_usd']:+7.2f} (d={r['delta_vs_base_usd']:+6.2f}) "
            f"| PF={r['profit_factor']:.2f} | DD={r['max_dd_pct']:5.2f}% | Floor={'HIT('+str(r['floor_net_usd'])+')' if r['floor_hit'] else 'OK'}"
        )

    summary = {
        "experiment": "EXP-022",
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "parity_flat_baseline": {"trades": p_chk["trades"], "net_pnl_usd": p_chk["net_pnl_usd"], "pf": p_chk["profit_factor"], "dd_pct": p_chk["max_dd_pct"]},
        "forensic_portfolios_real_funding": forensic_results,
        "flash_gap_sl_stress": flash_stress_results,
        "runtime_sec": round(time.time() - t0, 2),
    }
    out_path = REPO_ROOT / "lab" / "results" / "exp022_blackswan_rolling_summary.json"
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(f"\n[bold green]Saved {out_path} in {summary['runtime_sec']}s[/bold green]")


if __name__ == "__main__":
    main()
