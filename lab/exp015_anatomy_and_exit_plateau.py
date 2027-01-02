from __future__ import annotations

import json
import time
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd
from rich.console import Console
from rich.table import Table

from hbot.config import Settings
from hbot.models import AssetMeta, PositionSizePlan, Regime, Side, Signal
from hbot.risk import floor_to_decimals
from hbot.strategies.base import BaseStrategy
from hbot.strategies.registry import ALL_STRATEGIES
from lab.data_loader import REPO_ROOT, fetch_binance_meta, load_enriched_1h_datasets
from lab.exp014_multislot_study import (
    U6,
    U8_NO_ADA,
    MultiSlotFastBacktester,
    make_m5a_settings,
)
from lab.multi_year_cli import (
    GatedStrategyWrapper,
    ResearchRiskManager,
    build_topk_and_macro_masks,
    longest_losing_streak,
    winning_months,
)

ALL_NEEDED = sorted(set(U6 + U8_NO_ADA))


class HalfSplitRiskManager(ResearchRiskManager):
    """
    Tests integer-lot rounding fix (e.g., AVAX qty_total=2):
    when floor(qty * tp1_ratio) < min_qty but qty_total >= 2 * min_qty,
    split into (min_qty, qty_total - min_qty) instead of collapsing 100% into TP1.
    """

    def compute_position_size(
        self,
        signal: Signal,
        equity: float,
        asset_meta: AssetMeta,
        risk_mult: float = 1.0,
    ) -> Tuple[Optional[PositionSizePlan], str]:
        plan, status = super().compute_position_size(signal, equity, asset_meta, risk_mult=risk_mult)
        if plan is None:
            return None, status
        if plan.qty_tp2 == 0.0 and asset_meta.min_qty > 0 and plan.qty_total >= 2.0 * asset_meta.min_qty - 1e-12:
            q1 = floor_to_decimals(asset_meta.min_qty, asset_meta.sz_decimals)
            q2 = floor_to_decimals(plan.qty_total - q1, asset_meta.sz_decimals)
            if q1 >= asset_meta.min_qty and q2 >= asset_meta.min_qty:
                return (
                    PositionSizePlan(
                        symbol=plan.symbol,
                        side=plan.side,
                        qty_total=plan.qty_total,
                        qty_tp1=q1,
                        qty_tp2=q2,
                        notional_usd=plan.notional_usd,
                        margin_usd=plan.margin_usd,
                        risk_usd=plan.risk_usd,
                        sl_pct=plan.sl_pct,
                        leverage=plan.leverage,
                    ),
                    "OK",
                )
        return plan, status


def _bucket_stats(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(trades)
    if n == 0:
        return {"trades": 0, "win_rate_pct": 0.0, "pf": 0.0, "net_pnl_usd": 0.0, "avg_pnl_usd": 0.0}
    wins = [float(t["net_pnl"]) for t in trades if float(t["net_pnl"]) > 0]
    losses = [float(t["net_pnl"]) for t in trades if float(t["net_pnl"]) <= 0]
    gw, gl = sum(wins), abs(sum(losses))
    net = sum(float(t["net_pnl"]) for t in trades)
    return {
        "trades": n,
        "win_rate_pct": round(100.0 * len(wins) / n, 1),
        "pf": round(gw / gl, 2) if gl > 0 else (99.0 if gw > 0 else 0.0),
        "net_pnl_usd": round(net, 2),
        "avg_pnl_usd": round(net / n, 3),
    }


def _retarget_signals_tp1_rr(
    sig_map: Dict[int, List[Signal]],
    tp1_rr: float,
    strategy_filter: Optional[str] = None,
    side_filter: Optional[Side] = None,
) -> Dict[int, List[Signal]]:
    out: Dict[int, List[Signal]] = {}
    for ts, cands in sig_map.items():
        new_cands: List[Signal] = []
        for s in cands:
            if strategy_filter is not None and s.strategy != strategy_filter:
                continue
            if side_filter is not None and s.side != side_filter:
                continue
            sl_dist = abs(s.entry_price - s.stop_loss)
            new_tp1 = (s.entry_price + tp1_rr * sl_dist) if s.side == Side.LONG else (s.entry_price - tp1_rr * sl_dist)
            new_cands.append(replace(s, tp1_price=new_tp1))
        if new_cands:
            out[ts] = new_cands
    return out


def _run_1slot(
    bt: MultiSlotFastBacktester,
    sig_map: Dict[int, List[Signal]],
    start_ms: int,
    end_ms: int,
    *,
    label: str,
    capital: float = 100.0,
    risk_pct: float = 0.01,
    floor_usd: float = 80.0,
    max_notional_usd: float = 250.0,
    daily_loss_limit_pct: float = 0.03,
    tp1_close_ratio: float = 0.45,
    runner_trail_atr_mult: float = 2.3,
    time_stop_hours: int = 0,
    use_half_split_rm: bool = False,
) -> Dict[str, Any]:
    s_unh = make_m5a_settings(
        capital=capital,
        risk_pct=risk_pct,
        floor_usd=0.0,
        max_notional_usd=max_notional_usd,
        daily_loss_limit_pct=daily_loss_limit_pct,
    ).model_copy(
        update={
            "tp1_close_ratio": tp1_close_ratio if tp1_close_ratio >= 0.2 else 0.45,
            "runner_trail_atr_mult": runner_trail_atr_mult,
            "time_stop_minutes": time_stop_hours * 60,
        }
    )
    # Bypass pydantic validator for pure-trail (tp1_close_ratio=0.0) research if requested
    if tp1_close_ratio < 0.2:
        object.__setattr__(s_unh, "tp1_close_ratio", tp1_close_ratio)

    s_flr = s_unh.model_copy(update={"equity_floor_usd": floor_usd})
    if tp1_close_ratio < 0.2:
        object.__setattr__(s_flr, "tp1_close_ratio", tp1_close_ratio)

    # Support optional time_stop & HalfSplitRiskManager via lightweight monkeypatch-free runner
    res_unh = _run_with_extensions(bt, sig_map, s_unh, start_ms, end_ms, label, use_half_split_rm)
    res_flr = _run_with_extensions(bt, sig_map, s_flr, start_ms, end_ms, f"{label}_FLR", use_half_split_rm)

    is_end_ms = start_ms + int((end_ms - start_ms) * 0.70) - 1
    oos_start_ms = is_end_ms + 1
    res_is = _run_with_extensions(bt, sig_map, s_unh, start_ms, is_end_ms, f"{label}_IS", use_half_split_rm)
    res_oos = _run_with_extensions(bt, sig_map, s_unh, oos_start_ms, end_ms, f"{label}_OOS", use_half_split_rm)

    ann: Dict[str, Any] = {}
    win_yrs = 0
    for yr in (2022, 2023, 2024, 2025, 2026):
        y_start = int(datetime(yr, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
        y_end = min(end_ms, int(datetime(yr + 1, 1, 1, tzinfo=timezone.utc).timestamp() * 1000) - 1)
        y_res = _run_with_extensions(bt, sig_map, s_unh, y_start, y_end, f"{label}_{yr}", use_half_split_rm)
        if y_res["net_pnl_usd"] > 0:
            win_yrs += 1
        ann[str(yr)] = {
            "trades": y_res["trades"],
            "net_pnl_usd": y_res["net_pnl_usd"],
            "pf": y_res["profit_factor"],
            "max_dd_pct": y_res["max_dd_pct"],
        }

    trades = res_unh["trades_list"]
    by_strat = defaultdict(list)
    by_side = defaultdict(list)
    by_reason = defaultdict(list)
    by_sym = defaultdict(list)
    for t in trades:
        by_strat[t["strategy"]].append(t)
        by_side[t["side"]].append(t)
        by_reason[t["exit_reason"]].append(t)
        by_sym[t["symbol"]].append(t)

    win_mo, tot_mo = winning_months(trades)
    return {
        "label": label,
        "trades": res_unh["trades"],
        "win_rate_pct": res_unh["win_rate_pct"],
        "net_pnl_usd": res_unh["net_pnl_usd"],
        "return_pct": res_unh["return_pct"],
        "profit_factor": res_unh["profit_factor"],
        "max_dd_pct": res_unh["max_dd_pct"],
        "net_over_dd": round(res_unh["return_pct"] / max(res_unh["max_dd_pct"], 0.1), 2),
        "losing_streak": longest_losing_streak(trades),
        "fee_usd": res_unh["fee_usd"],
        "funding_usd": res_unh["funding_usd"],
        "tp1_hit_rate_pct": res_unh["tp1_hit_rate_pct"],
        "avg_hold_hours": round(res_unh["avg_hold_minutes"] / 60.0, 1),
        "win_months": f"{win_mo}/{tot_mo}",
        "is_pf": res_is["profit_factor"],
        "oos_pf": res_oos["profit_factor"],
        "oos_net_pnl": res_oos["net_pnl_usd"],
        "floor_hit": res_flr["floor_hit"],
        "floor_net_usd": res_flr["net_pnl_usd"],
        "winning_years": f"{win_yrs}/5",
        "annual": ann,
        "by_strategy": {k: _bucket_stats(v) for k, v in sorted(by_strat.items())},
        "by_side": {k: _bucket_stats(v) for k, v in sorted(by_side.items())},
        "by_exit_reason": {k: _bucket_stats(v) for k, v in sorted(by_reason.items())},
        "by_symbol": {k: _bucket_stats(v) for k, v in sorted(by_sym.items())},
    }


def _run_with_extensions(
    bt: MultiSlotFastBacktester,
    sig_map: Dict[int, List[Signal]],
    settings: Settings,
    start_ms: int,
    end_ms: int,
    label: str,
    use_half_split_rm: bool,
) -> Dict[str, Any]:
    """Fast 1-slot runner matching MultiSlotFastBacktester with optional Time Stop, Pure Trail (tp1_ratio=0), and HalfSplitRiskManager."""
    import bisect
    from hbot.backtest.engine import _PendingMaker, _SimPosition

    risk = HalfSplitRiskManager(settings) if use_half_split_rm else ResearchRiskManager(settings)
    maker_fee, taker_fee, slip_bps = settings.effective_fee_profile()
    slip = slip_bps / 10_000.0
    runner_trail_atr_mult = settings.runner_trail_atr_mult
    be_buf = settings.be_fee_buffer_pct
    funding_rate = settings.funding_rate_8h
    max_hold_bars = settings.time_stop_minutes // 60 if settings.time_stop_minutes > 0 else 0
    pure_trail = settings.tp1_close_ratio <= 1e-9

    equity = settings.initial_capital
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

    lo_i = bisect.bisect_left(bt.all_ts_sorted, start_ms)
    hi_i = bisect.bisect_right(bt.all_ts_sorted, end_ms)
    timeline = bt.all_ts_sorted[lo_i:hi_i]

    def _finalize(p: _SimPosition, ts_ms: int, reason: str) -> Dict[str, Any]:
        avg_exit = p.exit_weighted_sum / max(p.exit_qty_sum, 1e-12)
        net = p.realized_gross - p.fees_usd - p.funding_usd
        return {
            "symbol": p.symbol,
            "side": p.side.value,
            "strategy": p.strategy,
            "net_pnl": round(net, 4),
            "fee_usd": round(p.fees_usd, 4),
            "funding_usd": round(p.funding_usd, 4),
            "exit_reason": reason,
            "tp1_hit": p.tp1_hit,
            "hold_minutes": round(max(0.0, (ts_ms - p.opened_ms) / 60_000.0), 1),
            "opened_at": datetime.fromtimestamp(p.opened_ms / 1000.0, tz=timezone.utc).isoformat(),
            "closed_at": datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat(),
            "avg_exit_price": round(avg_exit, 6),
        }

    def _close_rem(p: _SimPosition, exit_px: float, ts_ms: int, reason: str, is_maker: bool) -> Dict[str, Any]:
        qty = p.qty_remaining
        if p.side == Side.LONG:
            p.realized_gross += (exit_px - p.entry_price) * qty
        else:
            p.realized_gross += (p.entry_price - exit_px) * qty
        p.fees_usd += qty * exit_px * (maker_fee if is_maker else taker_fee)
        p.exit_weighted_sum += exit_px * qty
        p.exit_qty_sum += qty
        p.qty_remaining = 0.0
        return _finalize(p, ts_ms, reason)

    def _open_pos(sig: Signal, cur_eq: float, step_i: int, ts_ms: int, is_maker: bool) -> Optional[_SimPosition]:
        meta = bt.meta_map.get(sig.symbol)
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
        qty_tp1 = 0.0 if pure_trail else plan.qty_tp1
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
            day_key = cur_day
            day_start_equity = equity
            daily_pnl = 0.0

        if pending is not None and pos is None:
            bar = bt.bar_lookup[pending.signal.symbol].get(ts_ms)
            if bar is not None:
                sig = pending.signal
                filled = (sig.side == Side.LONG and bar.low <= sig.entry_price) or (
                    sig.side == Side.SHORT and bar.high >= sig.entry_price
                )
                if filled:
                    pos = _open_pos(sig, equity, step, ts_ms, is_maker=True)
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
                        be_ref = pos.entry_price * (1.0 + be_buf * 1.5)
                        rsn = ("TRAIL_STOP" if pos.stop_loss > be_ref else "BE_STOP") if pos.tp1_hit else "SL"
                        closed = _close_rem(pos, pos.stop_loss * (1.0 - slip), ts_ms, rsn, False)
                    else:
                        if not pos.tp1_hit and bar.high >= pos.tp1_price:
                            if pure_trail:
                                pos.tp1_hit = True
                                pos.stop_loss = max(pos.stop_loss, pos.entry_price * (1.0 + be_buf))
                            else:
                                qty = min(pos.qty_tp1, pos.qty_remaining)
                                pos.realized_gross += (pos.tp1_price - pos.entry_price) * qty
                                pos.fees_usd += qty * pos.tp1_price * maker_fee
                                pos.exit_weighted_sum += pos.tp1_price * qty
                                pos.exit_qty_sum += qty
                                pos.qty_remaining = max(0.0, pos.qty_remaining - qty)
                                pos.tp1_hit = True
                                pos.stop_loss = pos.entry_price * (1.0 + be_buf)
                                if pos.qty_remaining <= 1e-12:
                                    closed = _finalize(pos, ts_ms, "TP1_FULL")
                        if closed is None and pos.tp1_hit and bar.high >= pos.tp2_price:
                            closed = _close_rem(pos, pos.tp2_price, ts_ms, "TP2", True)
                        if closed is None and max_hold_bars > 0 and (step - pos.entry_bar_idx) >= max_hold_bars:
                            closed = _close_rem(pos, bar.close * (1.0 - slip), ts_ms, "TIME_STOP", False)
                        if closed is None and pos.tp1_hit and runner_trail_atr_mult > 0 and bar.atr14 > 0:
                            pos.stop_loss = max(pos.stop_loss, bar.high - runner_trail_atr_mult * bar.atr14)
                else:
                    if bar.high >= pos.stop_loss:
                        be_ref = pos.entry_price * (1.0 - be_buf * 1.5)
                        rsn = ("TRAIL_STOP" if pos.stop_loss < be_ref else "BE_STOP") if pos.tp1_hit else "SL"
                        closed = _close_rem(pos, pos.stop_loss * (1.0 + slip), ts_ms, rsn, False)
                    else:
                        if not pos.tp1_hit and bar.low <= pos.tp1_price:
                            if pure_trail:
                                pos.tp1_hit = True
                                pos.stop_loss = min(pos.stop_loss, pos.entry_price * (1.0 - be_buf))
                            else:
                                qty = min(pos.qty_tp1, pos.qty_remaining)
                                pos.realized_gross += (pos.entry_price - pos.tp1_price) * qty
                                pos.fees_usd += qty * pos.tp1_price * maker_fee
                                pos.exit_weighted_sum += pos.tp1_price * qty
                                pos.exit_qty_sum += qty
                                pos.qty_remaining = max(0.0, pos.qty_remaining - qty)
                                pos.tp1_hit = True
                                pos.stop_loss = pos.entry_price * (1.0 - be_buf)
                                if pos.qty_remaining <= 1e-12:
                                    closed = _finalize(pos, ts_ms, "TP1_FULL")
                        if closed is None and pos.tp1_hit and bar.low <= pos.tp2_price:
                            closed = _close_rem(pos, pos.tp2_price, ts_ms, "TP2", True)
                        if closed is None and max_hold_bars > 0 and (step - pos.entry_bar_idx) >= max_hold_bars:
                            closed = _close_rem(pos, bar.close * (1.0 + slip), ts_ms, "TIME_STOP", False)
                        if closed is None and pos.tp1_hit and runner_trail_atr_mult > 0 and bar.atr14 > 0:
                            pos.stop_loss = min(pos.stop_loss, bar.low + runner_trail_atr_mult * bar.atr14)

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
        if settings.equity_floor_usd > 0 and equity <= settings.equity_floor_usd:
            floor_hit = True
            break
        if daily_pnl <= -abs(day_start_equity * settings.daily_loss_limit_pct):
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
    net_pnl = equity - settings.initial_capital
    return {
        "label": label,
        "trades": n,
        "win_rate_pct": round(100.0 * len(wins) / n, 1) if n else 0.0,
        "net_pnl_usd": round(net_pnl, 2),
        "return_pct": round(100.0 * net_pnl / settings.initial_capital, 2),
        "profit_factor": round(pf, 2),
        "max_dd_pct": round(100.0 * max_dd, 2),
        "fee_usd": round(sum(t["fee_usd"] for t in trades), 2),
        "funding_usd": round(sum(t["funding_usd"] for t in trades), 2),
        "tp1_hit_rate_pct": round(100.0 * sum(1 for t in trades if t["tp1_hit"]) / n, 1) if n else 0.0,
        "avg_hold_minutes": round(sum(t["hold_minutes"] for t in trades) / n, 1) if n else 0.0,
        "floor_hit": floor_hit,
        "trades_list": trades,
    }


def main() -> None:
    t0 = time.time()
    console = Console(width=160)
    meta_map = fetch_binance_meta()
    all_ds = load_enriched_1h_datasets(
        ALL_NEEDED,
        source="fapi",
        days_1h=1850,
        days_4h=1950,
        allow_vision_fallback=False,
    )
    common_end_ms = min(int(df["open_time_ms"].iloc[-1]) for df in all_ds.values())
    start_5y_ms = common_end_ms - 365 * 5 * 86_400_000

    bt = MultiSlotFastBacktester(all_ds, meta_map)
    strats = [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]
    sig_cfg = make_m5a_settings(capital=100.0, risk_pct=0.01, floor_usd=0.0, max_notional_usd=250.0)

    def _sig_map(syms: List[str], top_k: int) -> Dict[int, List[Signal]]:
        sub = {s: all_ds[s] for s in syms}
        masks = build_topk_and_macro_masks(sub, top_k=top_k, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
        gated = [GatedStrategyWrapper(st, allowed_masks=masks, require_1d_slope=True) for st in strats]
        return bt.precompute_signals(syms, gated, sig_cfg, start_5y_ms, common_end_ms)

    sm_u8 = _sig_map(U8_NO_ADA, 2)
    sm_u6 = _sig_map(U6, 2)

    # Sanity parity check with EXP-011/014
    base_chk = _run_1slot(bt, sm_u8, start_5y_ms, common_end_ms, label="U8_Base_R1.0", risk_pct=0.01, floor_usd=80.0)
    assert base_chk["trades"] == 608 and base_chk["net_pnl_usd"] == 71.40, f"Parity mismatch: {base_chk}"
    console.print(f"[bold green]PARITY OK: 608t, +$71.40, PF 1.16, DD {base_chk['max_dd_pct']}%[/bold green]")

    # Part A: Strategy & Direction Anatomy (Combined vs Standalone Pullback / Donchian / Long / Short)
    part_a: List[Dict[str, Any]] = []
    for cap, r_pct, flr, max_n, dlim, tag in [
        (100.0, 0.010, 80.0, 250.0, 0.03, "100_R1.0"),
        (100.0, 0.020, 65.0, 250.0, 0.06, "100_R2.0"),
        (300.0, 0.010, 240.0, 750.0, 0.03, "300_R1.0"),
    ]:
        part_a.append(_run_1slot(bt, sm_u8, start_5y_ms, common_end_ms, label=f"U8_{tag}_Combined", capital=cap, risk_pct=r_pct, floor_usd=flr, max_notional_usd=max_n, daily_loss_limit_pct=dlim))
        part_a.append(_run_1slot(bt, _retarget_signals_tp1_rr(sm_u8, 1.80, strategy_filter="h1_pullback_cta"), start_5y_ms, common_end_ms, label=f"U8_{tag}_PullbackOnly", capital=cap, risk_pct=r_pct, floor_usd=flr, max_notional_usd=max_n, daily_loss_limit_pct=dlim))
        part_a.append(_run_1slot(bt, _retarget_signals_tp1_rr(sm_u8, 1.80, strategy_filter="h1_donchian_48"), start_5y_ms, common_end_ms, label=f"U8_{tag}_DonchianOnly", capital=cap, risk_pct=r_pct, floor_usd=flr, max_notional_usd=max_n, daily_loss_limit_pct=dlim))
        if tag == "100_R1.0":
            part_a.append(_run_1slot(bt, _retarget_signals_tp1_rr(sm_u8, 1.80, side_filter=Side.LONG), start_5y_ms, common_end_ms, label=f"U8_{tag}_LongOnly", capital=cap, risk_pct=r_pct, floor_usd=flr, max_notional_usd=max_n, daily_loss_limit_pct=dlim))
            part_a.append(_run_1slot(bt, _retarget_signals_tp1_rr(sm_u8, 1.80, side_filter=Side.SHORT), start_5y_ms, common_end_ms, label=f"U8_{tag}_ShortOnly", capital=cap, risk_pct=r_pct, floor_usd=flr, max_notional_usd=max_n, daily_loss_limit_pct=dlim))
    # Cross-check U6 Pullback vs Donchian
    part_a.append(_run_1slot(bt, sm_u6, start_5y_ms, common_end_ms, label="U6_100_R1.0_Combined", risk_pct=0.01, floor_usd=80.0))
    part_a.append(_run_1slot(bt, _retarget_signals_tp1_rr(sm_u6, 1.80, strategy_filter="h1_pullback_cta"), start_5y_ms, common_end_ms, label="U6_100_R1.0_PullbackOnly", risk_pct=0.01, floor_usd=80.0))
    part_a.append(_run_1slot(bt, _retarget_signals_tp1_rr(sm_u6, 1.80, strategy_filter="h1_donchian_48"), start_5y_ms, common_end_ms, label="U6_100_R1.0_DonchianOnly", risk_pct=0.01, floor_usd=80.0))

    # Part B: Exit Parameter Plateau Sweep (TP1 RR, TP1 Ratio, Trail ATR Mult, Time Stop) on U8_K2 & U6_K2
    part_b_tp1_rr: List[Dict[str, Any]] = []
    for rr in (1.4, 1.6, 1.8, 2.0, 2.2, 2.5):
        sm_u8_rr = _retarget_signals_tp1_rr(sm_u8, rr)
        sm_u6_rr = _retarget_signals_tp1_rr(sm_u6, rr)
        part_b_tp1_rr.append(_run_1slot(bt, sm_u8_rr, start_5y_ms, common_end_ms, label=f"U8_R1.0_TP1_{rr:.1f}R", risk_pct=0.01, floor_usd=80.0))
        part_b_tp1_rr.append(_run_1slot(bt, sm_u8_rr, start_5y_ms, common_end_ms, label=f"U8_R2.0_TP1_{rr:.1f}R", risk_pct=0.02, floor_usd=65.0, daily_loss_limit_pct=0.06))
        part_b_tp1_rr.append(_run_1slot(bt, sm_u6_rr, start_5y_ms, common_end_ms, label=f"U6_R1.0_TP1_{rr:.1f}R", risk_pct=0.01, floor_usd=80.0))

    part_b_tp1_ratio: List[Dict[str, Any]] = []
    for ratio in (0.0, 0.30, 0.40, 0.45, 0.50, 0.60):
        part_b_tp1_ratio.append(_run_1slot(bt, sm_u8, start_5y_ms, common_end_ms, label=f"U8_R1.0_Ratio_{int(ratio*100)}", risk_pct=0.01, floor_usd=80.0, tp1_close_ratio=ratio))
        part_b_tp1_ratio.append(_run_1slot(bt, sm_u8, start_5y_ms, common_end_ms, label=f"U8_R2.0_Ratio_{int(ratio*100)}", risk_pct=0.02, floor_usd=65.0, daily_loss_limit_pct=0.06, tp1_close_ratio=ratio))
        part_b_tp1_ratio.append(_run_1slot(bt, sm_u6, start_5y_ms, common_end_ms, label=f"U6_R1.0_Ratio_{int(ratio*100)}", risk_pct=0.01, floor_usd=80.0, tp1_close_ratio=ratio))

    part_b_trail: List[Dict[str, Any]] = []
    for tr_m in (1.8, 2.0, 2.3, 2.6, 3.0, 3.5):
        part_b_trail.append(_run_1slot(bt, sm_u8, start_5y_ms, common_end_ms, label=f"U8_R1.0_Trail_{tr_m:.1f}x", risk_pct=0.01, floor_usd=80.0, runner_trail_atr_mult=tr_m))
        part_b_trail.append(_run_1slot(bt, sm_u8, start_5y_ms, common_end_ms, label=f"U8_R2.0_Trail_{tr_m:.1f}x", risk_pct=0.02, floor_usd=65.0, daily_loss_limit_pct=0.06, runner_trail_atr_mult=tr_m))
        part_b_trail.append(_run_1slot(bt, sm_u6, start_5y_ms, common_end_ms, label=f"U6_R1.0_Trail_{tr_m:.1f}x", risk_pct=0.01, floor_usd=80.0, runner_trail_atr_mult=tr_m))

    part_b_timestop: List[Dict[str, Any]] = []
    for ts_h in (0, 48, 72, 120, 168):
        part_b_timestop.append(_run_1slot(bt, sm_u8, start_5y_ms, common_end_ms, label=f"U8_R1.0_TimeStop_{ts_h}h", risk_pct=0.01, floor_usd=80.0, time_stop_hours=ts_h))
        part_b_timestop.append(_run_1slot(bt, sm_u6, start_5y_ms, common_end_ms, label=f"U6_R1.0_TimeStop_{ts_h}h", risk_pct=0.01, floor_usd=80.0, time_stop_hours=ts_h))

    # Part C: Integer-Lot 2-unit TP1 Split Fix (AVAX qty=2 -> 1+1 instead of 2+0)
    part_c_intlot: List[Dict[str, Any]] = []
    for r_pct, flr, dlim, tag in [(0.010, 80.0, 0.03, "R1.0"), (0.015, 70.0, 0.045, "R1.5"), (0.020, 65.0, 0.06, "R2.0")]:
        part_c_intlot.append(_run_1slot(bt, sm_u8, start_5y_ms, common_end_ms, label=f"U8_{tag}_CurrentSplit", risk_pct=r_pct, floor_usd=flr, daily_loss_limit_pct=dlim, use_half_split_rm=False))
        part_c_intlot.append(_run_1slot(bt, sm_u8, start_5y_ms, common_end_ms, label=f"U8_{tag}_HalfSplit2", risk_pct=r_pct, floor_usd=flr, daily_loss_limit_pct=dlim, use_half_split_rm=True))

    out_path = REPO_ROOT / "lab" / "results" / "exp015_summary.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "experiment": "EXP-015",
        "date": "2027-01-02",
        "source": "fapi",
        "window_start": datetime.fromtimestamp(start_5y_ms / 1000, timezone.utc).isoformat(),
        "window_end": datetime.fromtimestamp(common_end_ms / 1000, timezone.utc).isoformat(),
        "part_a_anatomy": part_a,
        "part_b_tp1_rr": part_b_tp1_rr,
        "part_b_tp1_ratio": part_b_tp1_ratio,
        "part_b_trail": part_b_trail,
        "part_b_timestop": part_b_timestop,
        "part_c_integer_lot_split": part_c_intlot,
        "runtime_sec": round(time.time() - t0, 2),
    }
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    console.print(f"[bold green]EXP-015 done & saved to {out_path} in {time.time() - t0:.1f}s[/bold green]")


if __name__ == "__main__":
    main()
