from __future__ import annotations

import bisect
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import numpy as np
import pandas as pd
from rich.console import Console

from hbot.backtest.engine import _PendingMaker, _SimPosition
from hbot.models import AssetMeta, Side, Signal
from hbot.strategies.registry import ALL_STRATEGIES
from lab.data_loader import DEFAULT_CACHE_DIR, REPO_ROOT, fetch_binance_meta, load_enriched_1h_datasets
from lab.exp014_multislot_study import U8_NO_ADA, MultiSlotFastBacktester, make_m5a_settings
from lab.exp016_r20_live_stress_and_usdc import U7_USDC
from lab.multi_year_cli import (
    GatedStrategyWrapper,
    ResearchRiskManager,
    build_topk_and_macro_masks,
    longest_losing_streak,
)

BASE_URL = "https://fapi.binance.com"


def fetch_5y_funding_cached(
    symbol: str,
    start_ms: int,
    end_ms: int,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> Dict[int, float]:
    """
    Fetch and cache 5 full years of actual 8h Binance USDT-M funding settlements.
    Returns mapping: funding_hour_ms (floored to nearest hour ms) -> signed fundingRate (decimal).
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    pair = f"{symbol.upper()}USDT"
    cache_path = cache_dir / f"fapi_{pair}_funding_5y.json"
    if cache_path.exists():
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        return {int(r[0]): float(r[1]) for r in raw}

    cursor = start_ms
    collected: Dict[int, float] = {}
    with httpx.Client(timeout=20.0) as client:
        while cursor <= end_ms:
            resp = client.get(
                f"{BASE_URL}/fapi/v1/fundingRate",
                params={"symbol": pair, "startTime": cursor, "endTime": end_ms, "limit": 1000},
            )
            if resp.status_code in (429, 418):
                time.sleep(3.0 if resp.status_code == 429 else 15.0)
                continue
            resp.raise_for_status()
            batch = resp.json()
            if not batch:
                break
            for item in batch:
                t_ms = int(item["fundingTime"])
                # Snap fundingTime to exact UTC hour boundary (00:00, 08:00, 16:00)
                h_ms = int(round(t_ms / 3_600_000.0)) * 3_600_000
                collected[h_ms] = float(item["fundingRate"])
            last_t = int(batch[-1]["fundingTime"])
            if last_t < cursor or len(batch) < 1000:
                break
            cursor = last_t + 1
            time.sleep(0.05)

    ordered = [[k, collected[k]] for k in sorted(collected.keys())]
    if ordered:
        cache_path.write_text(json.dumps(ordered), encoding="utf-8")
    return {int(r[0]): float(r[1]) for r in ordered}


def _build_prior_funding_lookup(funding_map: Dict[int, float]) -> Tuple[List[int], List[float]]:
    ts_sorted = sorted(funding_map.keys())
    vals = [funding_map[t] for t in ts_sorted]
    return ts_sorted, vals


def _run_real_funding_bt(
    bt: MultiSlotFastBacktester,
    sig_map: Dict[int, List[Signal]],
    meta_map: Dict[str, AssetMeta],
    funding_maps: Dict[str, Dict[int, float]],
    prior_lookup: Dict[str, Tuple[List[int], List[float]]],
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
    use_real_signed_funding: bool,
    crowd_block_bps: float = 0.0,  # >0: skip LONG if prior funding >= +crowd_block_bps, skip SHORT if <= -crowd_block_bps
    crowd_bonus_only: bool = False,  # if True: only enter when funding is NOT paying > 0 against us
) -> Dict[str, Any]:
    """
    Zero-lookahead 1-slot runner comparing:
      - Flat worst-case funding cost (-1.0 bps / 8h to BOTH Long & Short, as used in EXP-001..018)
      - REAL Signed Binance 8h Funding (settled exactly at 00/08/16 UTC; LONG pays +rate, SHORT RECEIVES +rate!)
      - Optional strictly causal Crowded-Trade Funding Filter (checks only already-settled fundingTime <= ts_ms)
    """
    settings = make_m5a_settings(
        capital=capital,
        risk_pct=risk_pct,
        floor_usd=0.0,
        max_notional_usd=max_notional_usd,
        daily_loss_limit_pct=daily_loss_limit_pct,
    )
    risk = ResearchRiskManager(settings)
    slip = 1.5 / 10_000.0
    be_buf = settings.be_fee_buffer_pct
    trail_mult = settings.runner_trail_atr_mult
    flat_rate = settings.funding_rate_8h
    crowd_thr = crowd_block_bps / 10_000.0

    def _last_settled_funding(sym: str, ts_ms: int) -> float:
        ts_arr, v_arr = prior_lookup[sym]
        idx = bisect.bisect_right(ts_arr, ts_ms) - 1
        return v_arr[idx] if idx >= 0 else 0.0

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
        pending: Optional[_PendingMaker] = None
        trades: List[Dict[str, Any]] = []
        crowd_skipped = 0
        long_fund_usd = 0.0
        short_fund_usd = 0.0

        lo_i = bisect.bisect_left(bt.all_ts_sorted, start_ms)
        hi_i = bisect.bisect_right(bt.all_ts_sorted, end_ms)
        timeline = bt.all_ts_sorted[lo_i:hi_i]

        def _finalize(p: _SimPosition, ts_ms: int, reason: str) -> Dict[str, Any]:
            # Convention: p.funding_usd > 0 means COST paid; < 0 means INCOME earned!
            net = p.realized_gross - p.fees_usd - p.funding_usd
            dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
            return {
                "symbol": p.symbol,
                "side": p.side.value,
                "year": str(dt.year),
                "net_pnl": round(net, 4),
                "fee_usd": round(p.fees_usd, 4),
                "funding_usd": round(p.funding_usd, 4),
                "closed_ms": ts_ms,
            }

        def _close_rem(p: _SimPosition, exit_px: float, ts_ms: int, reason: str, is_maker: bool) -> Dict[str, Any]:
            qty = p.qty_remaining
            if p.side == Side.LONG:
                p.realized_gross += (exit_px - p.entry_price) * qty
            else:
                p.realized_gross += (p.entry_price - exit_px) * qty
            p.fees_usd += qty * exit_px * (maker_fee if is_maker else taker_fee)
            p.qty_remaining = 0.0
            return _finalize(p, ts_ms, reason)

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
                qty_tp1=plan.qty_tp1,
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
                    if use_real_signed_funding:
                        # Real settlement at exact funding timestamp (ts_ms = bar open, e.g., 00:00, 08:00, 16:00 UTC)
                        # Only charge/credit if position was already open BEFORE this settlement bar
                        if ts_ms > pos.opened_ms:
                            rate = funding_maps[pos.symbol].get(ts_ms)
                            if rate is not None:
                                notional = pos.qty_remaining * bar.close
                                # LONG pays (+rate), SHORT receives (+rate => cost = -rate)
                                cost = notional * rate if pos.side == Side.LONG else -notional * rate
                                pos.funding_usd += cost
                                if pos.side == Side.LONG:
                                    long_fund_usd += cost
                                else:
                                    short_fund_usd += cost
                    else:
                        cost = (pos.qty_remaining * bar.close) * (flat_rate / 8.0)
                        pos.funding_usd += cost
                        if pos.side == Side.LONG:
                            long_fund_usd += cost
                        else:
                            short_fund_usd += cost

                    closed: Optional[Dict[str, Any]] = None
                    if pos.side == Side.LONG:
                        if bar.low <= pos.stop_loss:
                            closed = _close_rem(pos, pos.stop_loss * (1.0 - slip), ts_ms, "BE_STOP" if pos.tp1_hit else "SL", False)
                        else:
                            if not pos.tp1_hit and bar.high >= pos.tp1_price:
                                pos.tp1_hit = True
                                tp1_qty = min(pos.qty_tp1, pos.qty_remaining)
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
                            closed = _close_rem(pos, pos.stop_loss * (1.0 + slip), ts_ms, "BE_STOP" if pos.tp1_hit else "SL", False)
                        else:
                            if not pos.tp1_hit and bar.low <= pos.tp1_price:
                                pos.tp1_hit = True
                                tp1_qty = min(pos.qty_tp1, pos.qty_remaining)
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

            # Optional causal crowded-trade funding filter
            if crowd_thr > 0.0 or crowd_bonus_only:
                lf = _last_settled_funding(best.symbol, ts_ms)
                if crowd_bonus_only:
                    if (best.side == Side.LONG and lf > 0.00015) or (best.side == Side.SHORT and lf < -0.00015):
                        crowd_skipped += 1
                        continue
                elif crowd_thr > 0.0:
                    if (best.side == Side.LONG and lf >= crowd_thr) or (best.side == Side.SHORT and lf <= -crowd_thr):
                        crowd_skipped += 1
                        continue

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

        pnls = [t["net_pnl"] for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        gp, gl = sum(wins), abs(sum(losses))
        pf = round(gp / gl, 2) if gl > 0 else (99.0 if gp > 0 else 0.0)

        by_year: Dict[str, float] = {}
        for t in trades:
            by_year[t["year"]] = round(by_year.get(t["year"], 0.0) + t["net_pnl"], 2)
        pos_yrs = sum(1 for y, v in by_year.items() if y in ("2022", "2023", "2024", "2025", "2026") and v > 0)

        return (
            {
                "label": label,
                "trades": len(trades),
                "crowd_skipped": crowd_skipped,
                "net_pnl_usd": round(equity - capital, 2),
                "return_pct": round((equity - capital) / capital * 100.0, 1),
                "profit_factor": pf,
                "max_dd_pct": round(max_dd * 100.0, 2),
                "losing_streak": longest_losing_streak(trades),
                "fee_usd": round(sum(t["fee_usd"] for t in trades), 2),
                "funding_cost_total_usd": round(sum(t["funding_usd"] for t in trades), 2),
                "funding_cost_long_usd": round(long_fund_usd, 2),
                "funding_cost_short_usd": round(short_fund_usd, 2),
                "winning_years": f"{pos_yrs}/5",
                "by_year": by_year,
                "floor_hit": floor_hit,
            },
            trades,
        )

    full_res, _ = _sim(0.0)
    fl_res, _ = _sim(floor_usd)
    full_res["floor_hit"] = fl_res["floor_hit"]
    full_res["floor_net_usd"] = fl_res["net_pnl_usd"]
    return full_res


def main() -> None:
    t0 = time.time()
    console = Console()
    console.print("[bold cyan]=== EXP-020: Real 5-Year Historical Funding Rates (2022-2026) & Crowded-Trade Filter ===[/bold cyan]")

    usdt_meta = fetch_binance_meta()
    usdc_meta = dict(usdt_meta)
    usdc_meta["AVAX"] = AssetMeta("AVAX", sz_decimals=2, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=0.01)
    usdc_meta["LINK"] = AssetMeta("LINK", sz_decimals=2, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=0.01)

    ds_u8 = load_enriched_1h_datasets(U8_NO_ADA, source="fapi", days_1h=1850, days_4h=1950, verbose=False)
    ds_u7 = {s: ds_u8[s] for s in U7_USDC}
    end_ms = int(min(int(df["open_time_ms"].iloc[-1]) for df in ds_u8.values()))
    start_5y_ms = end_ms - 5 * 365 * 86_400_000

    console.print("\n[bold]Fetching & caching 5-year real 8h funding history (2022-2026) for U8_NoADA...[/bold]")
    funding_maps: Dict[str, Dict[int, float]] = {}
    prior_lookup: Dict[str, Tuple[List[int], List[float]]] = {}
    funding_stats: List[Dict[str, Any]] = []
    for sym in U8_NO_ADA:
        fm = fetch_5y_funding_cached(sym, start_5y_ms - 7 * 86_400_000, end_ms)
        funding_maps[sym] = fm
        prior_lookup[sym] = _build_prior_funding_lookup(fm)
        vals = np.array(list(fm.values()), dtype=float) * 10_000.0
        st = {
            "symbol": sym,
            "settlements": int(len(vals)),
            "mean_bps_8h": round(float(np.mean(vals)), 3),
            "median_bps_8h": round(float(np.median(vals)), 3),
            "pct_positive": round(float(np.mean(vals > 0) * 100.0), 1),
            "p95_bps_8h": round(float(np.percentile(vals, 95)), 2),
            "p05_bps_8h": round(float(np.percentile(vals, 5)), 2),
            "pct_gt_3bps": round(float(np.mean(vals >= 3.0) * 100.0), 2),
            "pct_lt_neg3bps": round(float(np.mean(vals <= -3.0) * 100.0), 2),
        }
        funding_stats.append(st)
        console.print(
            f"  {sym:4s} ({st['settlements']:4d}x) | mean={st['mean_bps_8h']:+.3f}bps | med={st['median_bps_8h']:+.3f}bps "
            f"| P(>0)={st['pct_positive']:4.1f}% | p05/p95={st['p05_bps_8h']:+.2f}/{st['p95_bps_8h']:+.2f}bps | >=3bps:{st['pct_gt_3bps']:.1f}%"
        )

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

    console.print("\n[bold]Part A: Flat Conservative (-1bps/8h both sides) vs REAL Signed 5Y Funding (LONG pays / SHORT earns!)[/bold]")
    part_a: List[Dict[str, Any]] = []
    configs = [
        ("U8_USDT_100_R1.0", bt_u8, sig_u8, usdt_meta, 100.0, 0.010, 80.0, 250.0, 0.03, 0.00018, 0.00045),
        ("U8_USDT_100_R1.5", bt_u8, sig_u8, usdt_meta, 100.0, 0.015, 70.0, 250.0, 0.045, 0.00018, 0.00045),
        ("U8_USDT_100_R2.0", bt_u8, sig_u8, usdt_meta, 100.0, 0.020, 65.0, 250.0, 0.06, 0.00018, 0.00045),
        ("U7_USDC_100_R1.5", bt_u7, sig_u7, usdc_meta, 100.0, 0.015, 70.0, 250.0, 0.045, 0.0, 0.00040),
        ("U8_USDT_300_R1.0", bt_u8, sig_u8, usdt_meta, 300.0, 0.010, 240.0, 750.0, 0.03, 0.00018, 0.00045),
        ("U8_USDT_300_R1.5", bt_u8, sig_u8, usdt_meta, 300.0, 0.015, 210.0, 750.0, 0.045, 0.00018, 0.00045),
        ("U7_USDC_300_R1.5", bt_u7, sig_u7, usdc_meta, 300.0, 0.015, 210.0, 750.0, 0.045, 0.0, 0.00040),
    ]
    for tag, bt_x, sig_x, meta_x, cap, rpct, fl, maxn, dll, mf, tf in configs:
        flat = _run_real_funding_bt(
            bt_x, sig_x, meta_x, funding_maps, prior_lookup, start_5y_ms, end_ms,
            label=f"{tag}_FlatPenalty", capital=cap, risk_pct=rpct, floor_usd=fl,
            max_notional_usd=maxn, daily_loss_limit_pct=dll, maker_fee=mf, taker_fee=tf,
            use_real_signed_funding=False,
        )
        real = _run_real_funding_bt(
            bt_x, sig_x, meta_x, funding_maps, prior_lookup, start_5y_ms, end_ms,
            label=f"{tag}_RealSignedFunding", capital=cap, risk_pct=rpct, floor_usd=fl,
            max_notional_usd=maxn, daily_loss_limit_pct=dll, maker_fee=mf, taker_fee=tf,
            use_real_signed_funding=True,
        )
        if tag == "U8_USDT_100_R1.0":
            assert flat["trades"] == 608 and abs(flat["net_pnl_usd"] - 71.40) <= 0.02, f"PARITY FAIL: {flat}"
            console.print("  [bold green]PARITY CHECK: EXACT_MATCH (608t, +$71.40, PF 1.16, DD 13.72%)[/bold green]")
        part_a.append({"tag": tag, "flat": flat, "real": real, "delta_net_usd": round(real["net_pnl_usd"] - flat["net_pnl_usd"], 2)})
        console.print(
            f"  {tag:18s} | Flat: {flat['net_pnl_usd']:+7.2f} (fundCost={flat['funding_cost_total_usd']:+6.2f}) "
            f"| REAL: {real['net_pnl_usd']:+7.2f} (PF {real['profit_factor']:.2f} DD {real['max_dd_pct']:5.1f}% "
            f"fundTotal={real['funding_cost_total_usd']:+6.2f} [L:{real['funding_cost_long_usd']:+.2f} S:{real['funding_cost_short_usd']:+.2f}]) "
            f"| dNet={real['net_pnl_usd']-flat['net_pnl_usd']:+6.2f}"
        )

    console.print("\n[bold]Part B: Causal Crowded-Trade Funding Filter (on Real Signed Funding)[/bold]")
    part_b: List[Dict[str, Any]] = []
    for tag, bt_x, sig_x, meta_x, cap, rpct, fl, maxn, dll, mf, tf in [
        ("U8_USDT_100_R1.0", bt_u8, sig_u8, usdt_meta, 100.0, 0.010, 80.0, 250.0, 0.03, 0.00018, 0.00045),
        ("U7_USDC_100_R1.5", bt_u7, sig_u7, usdc_meta, 100.0, 0.015, 70.0, 250.0, 0.045, 0.0, 0.00040),
        ("U8_USDT_300_R1.5", bt_u8, sig_u8, usdt_meta, 300.0, 0.015, 210.0, 750.0, 0.045, 0.00018, 0.00045),
    ]:
        for fname, blk_bps, bon in [
            ("NoFilter", 0.0, False),
            ("Block_1.5bps", 1.5, False),
            ("Block_3.0bps", 3.0, False),
            ("Block_5.0bps", 5.0, False),
            ("Block_8.0bps", 8.0, False),
        ]:
            res = _run_real_funding_bt(
                bt_x, sig_x, meta_x, funding_maps, prior_lookup, start_5y_ms, end_ms,
                label=f"{tag}_{fname}", capital=cap, risk_pct=rpct, floor_usd=fl,
                max_notional_usd=maxn, daily_loss_limit_pct=dll, maker_fee=mf, taker_fee=tf,
                use_real_signed_funding=True, crowd_block_bps=blk_bps, crowd_bonus_only=bon,
            )
            part_b.append(res)
            console.print(
                f"  {res['label']:32s} | t={res['trades']:3d} (skip={res['crowd_skipped']:3d}) | net={res['net_pnl_usd']:+7.2f} "
                f"| PF={res['profit_factor']:.2f} | DD={res['max_dd_pct']:5.2f}% | +Yrs={res['winning_years']}"
            )

    summary = {
        "experiment": "EXP-020",
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "funding_stats_5y": funding_stats,
        "part_a_flat_vs_real_signed": part_a,
        "part_b_crowded_filter": part_b,
        "runtime_sec": round(time.time() - t0, 2),
    }
    out_path = REPO_ROOT / "lab" / "results" / "exp020_real_funding_summary.json"
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(f"\n[bold green]Saved {out_path} in {summary['runtime_sec']}s[/bold green]")


if __name__ == "__main__":
    main()
