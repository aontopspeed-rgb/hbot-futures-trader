from __future__ import annotations

import bisect
import json
import random
import time
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from rich.console import Console

from hbot.backtest.engine import _PendingMaker, _SimPosition
from hbot.config import Settings
from hbot.models import AssetMeta, Side, Signal
from hbot.strategies.registry import ALL_STRATEGIES
from lab.data_loader import REPO_ROOT, fetch_binance_meta, load_enriched_1h_datasets
from lab.exp014_multislot_study import U8_NO_ADA, MultiSlotFastBacktester, make_m5a_settings
from lab.multi_year_cli import (
    GatedStrategyWrapper,
    ResearchRiskManager,
    build_topk_and_macro_masks,
    longest_losing_streak,
)

U7_USDC = ["ETH", "SOL", "BNB", "AVAX", "LINK", "DOGE", "XRP"]  # DOT has no DOTUSDC perpetual on Binance fapi


def _run_friction_bt(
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
    maker_fee: float,
    taker_fee: float,
    slippage_bps: float,
    gtx_penetration_pct: float = 0.0,
    missed_gtx_prob: float = 0.0,
    seed: int = 42,
) -> Dict[str, Any]:
    """Zero-lookahead 1-slot runner supporting custom fee profiles, slippage, GTX penetration, and random missed-GTX."""
    settings = make_m5a_settings(
        capital=capital,
        risk_pct=risk_pct,
        floor_usd=0.0,
        max_notional_usd=max_notional_usd,
        daily_loss_limit_pct=daily_loss_limit_pct,
    )
    risk = ResearchRiskManager(settings)
    slip = slippage_bps / 10_000.0
    be_buf = settings.be_fee_buffer_pct
    trail_mult = settings.runner_trail_atr_mult
    funding_rate = settings.funding_rate_8h
    rng = random.Random(seed)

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
        maker_sigs = 0
        maker_fills = 0
        gtx_missed_drop = 0

        lo_i = bisect.bisect_left(bt.all_ts_sorted, start_ms)
        hi_i = bisect.bisect_right(bt.all_ts_sorted, end_ms)
        timeline = bt.all_ts_sorted[lo_i:hi_i]

        def _finalize(p: _SimPosition, ts_ms: int, reason: str) -> Dict[str, Any]:
            net = p.realized_gross - p.fees_usd - p.funding_usd
            return {
                "symbol": p.symbol,
                "net_pnl": round(net, 4),
                "fee_usd": round(p.fees_usd, 4),
                "funding_usd": round(p.funding_usd, 4),
                "exit_reason": reason,
                "pnl_pct_eq": net / max(equity, 1.0),
                "closed_at": datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat(),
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
                    if sig.side == Side.LONG:
                        fill_thr = sig.entry_price * (1.0 - gtx_penetration_pct)
                        touched = bar.low <= fill_thr
                    else:
                        fill_thr = sig.entry_price * (1.0 + gtx_penetration_pct)
                        touched = bar.high >= fill_thr
                    if touched:
                        if missed_gtx_prob > 0.0 and rng.random() < missed_gtx_prob:
                            gtx_missed_drop += 1
                            pending = None
                        else:
                            pos = _open_pos(sig, equity, step, ts_ms, is_maker=True)
                            if pos is not None:
                                maker_fills += 1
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
                            closed = _close_rem(pos, pos.stop_loss * (1.0 - slip), ts_ms, "BE_STOP" if pos.tp1_hit else "SL", False)
                        else:
                            if not pos.tp1_hit and bar.high >= pos.tp1_price:
                                qty = min(pos.qty_tp1, pos.qty_remaining)
                                pos.realized_gross += (pos.tp1_price - pos.entry_price) * qty
                                pos.fees_usd += qty * pos.tp1_price * maker_fee
                                pos.qty_remaining = max(0.0, pos.qty_remaining - qty)
                                pos.tp1_hit = True
                                pos.stop_loss = pos.entry_price * (1.0 + be_buf)
                                if pos.qty_remaining <= 1e-12:
                                    closed = _finalize(pos, ts_ms, "TP1_FULL")
                            if closed is None and pos.tp1_hit and bar.high >= pos.tp2_price:
                                closed = _close_rem(pos, pos.tp2_price, ts_ms, "TP2", True)
                            if closed is None and pos.tp1_hit and trail_mult > 0 and bar.atr14 > 0:
                                pos.stop_loss = max(pos.stop_loss, bar.high - trail_mult * bar.atr14)
                    else:
                        if bar.high >= pos.stop_loss:
                            closed = _close_rem(pos, pos.stop_loss * (1.0 + slip), ts_ms, "BE_STOP" if pos.tp1_hit else "SL", False)
                        else:
                            if not pos.tp1_hit and bar.low <= pos.tp1_price:
                                qty = min(pos.qty_tp1, pos.qty_remaining)
                                pos.realized_gross += (pos.entry_price - pos.tp1_price) * qty
                                pos.fees_usd += qty * pos.tp1_price * maker_fee
                                pos.qty_remaining = max(0.0, pos.qty_remaining - qty)
                                pos.tp1_hit = True
                                pos.stop_loss = pos.entry_price * (1.0 - be_buf)
                                if pos.qty_remaining <= 1e-12:
                                    closed = _finalize(pos, ts_ms, "TP1_FULL")
                            if closed is None and pos.tp1_hit and bar.low <= pos.tp2_price:
                                closed = _close_rem(pos, pos.tp2_price, ts_ms, "TP2", True)
                            if closed is None and pos.tp1_hit and trail_mult > 0 and bar.atr14 > 0:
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
                maker_sigs += 1
                pending = _PendingMaker(signal=best, expires_at_ms=ts_ms + best.ttl_bars * 3_600_000)
            else:
                pos = _open_pos(best, equity, step, ts_ms, is_maker=False)

        if pos is not None:
            sym_bars = bt.bar_lookup[pos.symbol]
            last_ts = max(t for t in timeline if t in sym_bars)
            closed = _close_rem(pos, sym_bars[last_ts].close, last_ts, "END_OF_TEST", False)
            equity += float(closed["net_pnl"])
            trades.append(closed)

        n = len(trades)
        wins = [t["net_pnl"] for t in trades if t["net_pnl"] > 0]
        losses = [t["net_pnl"] for t in trades if t["net_pnl"] <= 0]
        gw, gl = sum(wins), abs(sum(losses))
        pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
        net_pnl = equity - capital
        return (
            {
                "label": label,
                "trades": n,
                "win_rate_pct": round(100.0 * len(wins) / n, 1) if n else 0.0,
                "net_pnl_usd": round(net_pnl, 2),
                "return_pct": round(100.0 * net_pnl / capital, 2),
                "profit_factor": round(pf, 2),
                "max_dd_pct": round(100.0 * max_dd, 2),
                "losing_streak": longest_losing_streak(trades),
                "fee_usd": round(sum(t["fee_usd"] for t in trades), 2),
                "funding_usd": round(sum(t["funding_usd"] for t in trades), 2),
                "maker_fill_rate_pct": round(100.0 * maker_fills / maker_sigs, 1) if maker_sigs else 100.0,
                "floor_hit": floor_hit,
            },
            trades,
        )

    unh, tr_list = _sim(0.0)
    flr, _ = _sim(floor_usd)
    unh["floor_hit"] = flr["floor_hit"]
    unh["floor_net_usd"] = flr["net_pnl_usd"]
    unh["pnl_pct_series"] = [t["pnl_pct_eq"] for t in tr_list]
    return unh


def run_monte_carlo(
    pnl_pct_series: Sequence[float],
    *,
    start_capital: float,
    horizon_trades: int,
    n_sims: int = 5000,
    win_scale: float = 1.0,
    floor_levels: Sequence[float] = (80.0, 70.0, 65.0, 60.0),
    seed: int = 42,
) -> Dict[str, Any]:
    """Vectorized 5,000-run bootstrap Monte Carlo on empirical trade returns (% equity per trade)."""
    rng = np.random.default_rng(seed)
    arr = np.array(pnl_pct_series, dtype=np.float64)
    if win_scale != 1.0:
        arr = np.where(arr > 0.0, arr * win_scale, arr)

    # Calculate resulting PF of resampled pool
    gw = float(arr[arr > 0].sum())
    gl = float(abs(arr[arr <= 0].sum()))
    pool_pf = round(gw / gl, 2) if gl > 0 else 99.0

    idx = rng.integers(0, len(arr), size=(n_sims, horizon_trades))
    rets = arr[idx]
    # Exact geometric equity paths: shape (n_sims, horizon_trades)
    factors = np.clip(1.0 + rets, 0.01, None)
    eq_paths = start_capital * np.cumprod(factors, axis=1)
    # Include starting capital column for accurate peak/drawdown from t=0
    full_paths = np.concatenate([np.full((n_sims, 1), start_capital), eq_paths], axis=1)
    peaks = np.maximum.accumulate(full_paths, axis=1)
    dds = (peaks - full_paths) / np.maximum(peaks, 1e-9)
    max_dds = dds.max(axis=1) * 100.0
    min_eqs = full_paths.min(axis=1)
    end_eqs = eq_paths[:, -1]

    out: Dict[str, Any] = {
        "pool_pf": pool_pf,
        "horizon_trades": horizon_trades,
        "n_sims": n_sims,
        "median_end_usd": round(float(np.median(end_eqs)), 2),
        "p10_end_usd": round(float(np.percentile(end_eqs, 10)), 2),
        "p05_end_usd": round(float(np.percentile(end_eqs, 5)), 2),
        "p90_end_usd": round(float(np.percentile(end_eqs, 90)), 2),
        "prob_profit_pct": round(float(np.mean(end_eqs > start_capital) * 100.0), 1),
        "median_dd_pct": round(float(np.median(max_dds)), 1),
        "p95_dd_pct": round(float(np.percentile(max_dds, 95)), 1),
        "prob_dd_ge_30_pct": round(float(np.mean(max_dds >= 30.0) * 100.0), 1),
        "prob_dd_ge_50_pct": round(float(np.mean(max_dds >= 50.0) * 100.0), 1),
        "floor_hit_probs": {
            f"${int(fl)}": round(float(np.mean(min_eqs <= fl) * 100.0), 1) for fl in floor_levels
        },
    }
    return out


def main() -> None:
    t0 = time.time()
    console = Console(width=160)
    meta_usdt = fetch_binance_meta()
    # Exact live Binance USDC-M Futures specs (queried from /fapi/v1/exchangeInfo)
    meta_usdc = dict(meta_usdt)
    meta_usdc["AVAX"] = replace(meta_usdt["AVAX"], sz_decimals=2, min_qty=0.01, min_notional=5.0)
    meta_usdc["LINK"] = replace(meta_usdt["LINK"], sz_decimals=2, min_qty=0.01, min_notional=5.0)

    all_ds = load_enriched_1h_datasets(
        U8_NO_ADA,
        source="fapi",
        days_1h=1850,
        days_4h=1950,
        allow_vision_fallback=False,
    )
    common_end_ms = min(int(df["open_time_ms"].iloc[-1]) for df in all_ds.values())
    start_5y_ms = common_end_ms - 365 * 5 * 86_400_000

    bt = MultiSlotFastBacktester(all_ds, meta_usdt)
    strats = [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]
    sig_cfg = make_m5a_settings(capital=100.0, risk_pct=0.01, floor_usd=0.0, max_notional_usd=250.0)

    def _sig_map(syms: List[str]) -> Dict[int, List[Signal]]:
        sub = {s: all_ds[s] for s in syms}
        masks = build_topk_and_macro_masks(sub, top_k=2, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
        gated = [GatedStrategyWrapper(st, allowed_masks=masks, require_1d_slope=True) for st in strats]
        return bt.precompute_signals(syms, gated, sig_cfg, start_5y_ms, common_end_ms)

    sm_u8 = _sig_map(U8_NO_ADA)
    sm_u7 = _sig_map(U7_USDC)

    # Part A: Empirical 5Y runs for R1.0%, R1.5%, R2.0%, R2.5% ($100) + $300 R1.0%/1.5%/2.0% -> 5,000-run Monte Carlo
    mc_results: List[Dict[str, Any]] = []
    for cap, r_pct, flr, max_n, dlim, flr_grid, tag in [
        (100.0, 0.010, 80.0, 250.0, 0.03, (80.0, 70.0, 65.0), "100_R1.0"),
        (100.0, 0.015, 70.0, 250.0, 0.045, (80.0, 70.0, 65.0), "100_R1.5"),
        (100.0, 0.020, 65.0, 250.0, 0.06, (80.0, 70.0, 65.0, 60.0), "100_R2.0"),
        (100.0, 0.025, 60.0, 250.0, 0.075, (70.0, 65.0, 60.0, 50.0), "100_R2.5"),
        (300.0, 0.010, 240.0, 750.0, 0.03, (240.0, 210.0, 195.0), "300_R1.0"),
        (300.0, 0.015, 210.0, 750.0, 0.045, (240.0, 210.0, 195.0), "300_R1.5"),
        (300.0, 0.020, 210.0, 750.0, 0.06, (240.0, 210.0, 195.0, 180.0), "300_R2.0"),
    ]:
        base = _run_friction_bt(
            bt, sm_u8, meta_usdt, start_5y_ms, common_end_ms,
            label=tag, capital=cap, risk_pct=r_pct, floor_usd=flr,
            max_notional_usd=max_n, daily_loss_limit_pct=dlim,
            maker_fee=0.00018, taker_fee=0.00045, slippage_bps=1.5,
        )
        series = base.pop("pnl_pct_series")
        arr = np.array(series, dtype=np.float64)
        # Find exact win_scale for PF = 1.00 (Flat/Sideways year)
        gw = float(arr[arr > 0].sum())
        gl = float(abs(arr[arr <= 0].sum()))
        flat_scale = gl / gw if gw > 0 else 1.0

        mc_results.append({
            "tag": tag,
            "capital": cap,
            "risk_pct": round(r_pct * 100.0, 2),
            "historical_5y": base,
            "mc_1y_empirical": run_monte_carlo(series, start_capital=cap, horizon_trades=124, n_sims=5000, win_scale=1.0, floor_levels=flr_grid),
            "mc_2y_empirical": run_monte_carlo(series, start_capital=cap, horizon_trades=248, n_sims=5000, win_scale=1.0, floor_levels=flr_grid),
            "mc_1y_haircut_10pct": run_monte_carlo(series, start_capital=cap, horizon_trades=124, n_sims=5000, win_scale=0.90, floor_levels=flr_grid),
            "mc_1y_flat_pf100": run_monte_carlo(series, start_capital=cap, horizon_trades=124, n_sims=5000, win_scale=flat_scale, floor_levels=flr_grid),
        })

    # Part B: Execution Friction Shock Matrix (Slippage, Fees, GTX Penetration, Random Missed GTX)
    friction_rows: List[Dict[str, Any]] = []
    for cap, r_pct, flr, max_n, dlim, tag in [
        (100.0, 0.010, 80.0, 250.0, 0.03, "100_R1.0"),
        (100.0, 0.020, 65.0, 250.0, 0.06, "100_R2.0"),
        (300.0, 0.010, 240.0, 750.0, 0.03, "300_R1.0"),
    ]:
        cases = [
            ("Base_BNB10_1.5bps", 0.00018, 0.00045, 1.5, 0.0),
            ("USDT_NoBNB_1.5bps", 0.00020, 0.00050, 1.5, 0.0),
            ("USDC_FeeOnly_1.5bps", 0.00000, 0.00040, 1.5, 0.0),
            ("Slip_3.0bps", 0.00018, 0.00045, 3.0, 0.0),
            ("Slip_5.0bps", 0.00018, 0.00045, 5.0, 0.0),
            ("Slip_8.0bps", 0.00018, 0.00045, 8.0, 0.0),
            ("GTX_Pen_0.05pct", 0.00018, 0.00045, 1.5, 0.0005),
            ("GTX_Pen_0.10pct", 0.00018, 0.00045, 1.5, 0.0010),
            ("GTX_Pen_0.15pct", 0.00018, 0.00045, 1.5, 0.0015),
            ("Stress_NoBNB_3bps_Pen0.05", 0.00020, 0.00050, 3.0, 0.0005),
        ]
        for cname, mf, tf, sl_bps, pen in cases:
            res = _run_friction_bt(
                bt, sm_u8, meta_usdt, start_5y_ms, common_end_ms,
                label=f"{tag}_{cname}", capital=cap, risk_pct=r_pct, floor_usd=flr,
                max_notional_usd=max_n, daily_loss_limit_pct=dlim,
                maker_fee=mf, taker_fee=tf, slippage_bps=sl_bps, gtx_penetration_pct=pen,
            )
            res.pop("pnl_pct_series", None)
            friction_rows.append(res)

        # Random missed GTX (15% and 25% averaged across 20 seeds)
        for drop_p in (0.15, 0.25):
            runs = []
            for sd in range(100, 120):
                r = _run_friction_bt(
                    bt, sm_u8, meta_usdt, start_5y_ms, common_end_ms,
                    label=f"{tag}_RandMiss_{int(drop_p*100)}pct", capital=cap, risk_pct=r_pct, floor_usd=flr,
                    max_notional_usd=max_n, daily_loss_limit_pct=dlim,
                    maker_fee=0.00018, taker_fee=0.00045, slippage_bps=1.5, missed_gtx_prob=drop_p, seed=sd,
                )
                r.pop("pnl_pct_series", None)
                runs.append(r)
            friction_rows.append({
                "label": f"{tag}_RandMiss_{int(drop_p*100)}pct_Avg20",
                "trades": round(float(np.mean([x["trades"] for x in runs])), 1),
                "win_rate_pct": round(float(np.mean([x["win_rate_pct"] for x in runs])), 1),
                "net_pnl_usd": round(float(np.mean([x["net_pnl_usd"] for x in runs])), 2),
                "return_pct": round(float(np.mean([x["return_pct"] for x in runs])), 2),
                "profit_factor": round(float(np.mean([x["profit_factor"] for x in runs])), 2),
                "max_dd_pct": round(float(np.mean([x["max_dd_pct"] for x in runs])), 2),
                "losing_streak": round(float(np.mean([x["losing_streak"] for x in runs])), 1),
                "fee_usd": round(float(np.mean([x["fee_usd"] for x in runs])), 2),
                "funding_usd": round(float(np.mean([x["funding_usd"] for x in runs])), 2),
                "maker_fill_rate_pct": round(float(np.mean([x["maker_fill_rate_pct"] for x in runs])), 1),
                "floor_hit_rate_20": f"{sum(1 for x in runs if x['floor_hit'])}/20",
            })

    # Part C: Apples-to-Apples Live Binance USDC-M vs USDT-M Comparison (Exact Live 7-coin U7_USDC + Hypothetical U8)
    usdc_rows: List[Dict[str, Any]] = []
    for cap, r_pct, flr, max_n, dlim, tag in [
        (100.0, 0.010, 80.0, 250.0, 0.03, "100_R1.0"),
        (100.0, 0.015, 70.0, 250.0, 0.045, "100_R1.5"),
        (100.0, 0.020, 65.0, 250.0, 0.06, "100_R2.0"),
        (300.0, 0.010, 240.0, 750.0, 0.03, "300_R1.0"),
    ]:
        # U8 USDT vs U8 with USDC specs+fees (isolates pure specs+fee gain without dropping DOT)
        r_u8_usdt = _run_friction_bt(
            bt, sm_u8, meta_usdt, start_5y_ms, common_end_ms,
            label=f"U8_{tag}_USDT_BNB10", capital=cap, risk_pct=r_pct, floor_usd=flr,
            max_notional_usd=max_n, daily_loss_limit_pct=dlim, maker_fee=0.00018, taker_fee=0.00045, slippage_bps=1.5,
        )
        r_u8_usdc_specs = _run_friction_bt(
            bt, sm_u8, meta_usdc, start_5y_ms, common_end_ms,
            label=f"U8_{tag}_USDC_SpecsAndFee", capital=cap, risk_pct=r_pct, floor_usd=flr,
            max_notional_usd=max_n, daily_loss_limit_pct=dlim, maker_fee=0.00000, taker_fee=0.00040, slippage_bps=1.5,
        )
        # U7 (real live Binance USDC universe, excluding DOT which has no DOTUSDC)
        r_u7_usdt = _run_friction_bt(
            bt, sm_u7, meta_usdt, start_5y_ms, common_end_ms,
            label=f"U7_{tag}_USDT_BNB10", capital=cap, risk_pct=r_pct, floor_usd=flr,
            max_notional_usd=max_n, daily_loss_limit_pct=dlim, maker_fee=0.00018, taker_fee=0.00045, slippage_bps=1.5,
        )
        r_u7_usdc = _run_friction_bt(
            bt, sm_u7, meta_usdc, start_5y_ms, common_end_ms,
            label=f"U7_{tag}_USDC_LiveSpecs", capital=cap, risk_pct=r_pct, floor_usd=flr,
            max_notional_usd=max_n, daily_loss_limit_pct=dlim, maker_fee=0.00000, taker_fee=0.00040, slippage_bps=1.5,
        )
        for rr in (r_u8_usdt, r_u8_usdc_specs, r_u7_usdt, r_u7_usdc):
            rr.pop("pnl_pct_series", None)
            usdc_rows.append(rr)

    out_path = REPO_ROOT / "lab" / "results" / "exp016_summary.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "experiment": "EXP-016",
        "date": "2027-01-02",
        "source": "fapi",
        "live_usdc_pairs_in_u8": U7_USDC,
        "missing_usdc_pairs_in_u8": ["DOT"],
        "usdc_spec_advantages": {"AVAX": "stepSize 0.01 (vs 1 on USDT)", "LINK": "minNotional $5 (vs $20 on USDT)", "MakerFee": "0.000% (vs 0.018%-0.020% on USDT)"},
        "part_a_monte_carlo_5000": mc_results,
        "part_b_friction_shocks": friction_rows,
        "part_c_usdt_vs_usdc": usdc_rows,
        "runtime_sec": round(time.time() - t0, 2),
    }
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    console.print(f"[bold green]EXP-016 done & saved to {out_path} in {time.time() - t0:.1f}s[/bold green]")


if __name__ == "__main__":
    main()
