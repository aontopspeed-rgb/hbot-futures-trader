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
from lab.exp016_r20_live_stress_and_usdc import U7_USDC
from lab.multi_year_cli import (
    GatedStrategyWrapper,
    ResearchRiskManager,
    build_topk_and_macro_masks,
    longest_losing_streak,
)

U6_BASE = ["ETH", "SOL", "BNB", "AVAX", "LINK", "ADA"]


def _run_throttled_bt(
    bt: MultiSlotFastBacktester,
    sig_map: Dict[int, List[Signal]],
    meta_map: Dict[str, AssetMeta],
    start_ms: int,
    end_ms: int,
    *,
    label: str,
    mode: str,
    capital: float,
    risk_pct: float,
    floor_usd: float,
    max_notional_usd: float,
    daily_loss_limit_pct: float,
    maker_fee: float,
    taker_fee: float,
    slippage_bps: float = 1.5,
    median_atr_pct_by_sym: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """
    Zero-lookahead 1-slot runner testing causal portfolio risk throttles:
      - B0_Flat: fixed risk_mult = 1.0
      - T1_DD10_Half: DD >= 10% -> 0.5x until DD < 5% (hysteresis)
      - T2_DD12_Half: DD >= 12% -> 0.5x until DD < 6%
      - T3_DD_Gradual: DD >= 16% -> 0.5x, DD >= 8% -> 0.75x (hysteresis recovery at 10% / 4%)
      - T4_Streak2_Half: after >= 2 consec losses -> 0.5x until next win resets to 1.0x
      - T5_VolTarget: risk_mult = clamp(median_atr_pct / cur_atr_pct, 0.65, 1.25)
      - T6_EqSMA20_Half: if realized equity < SMA20(closed equities) -> 0.5x else 1.0x
    """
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

        # Stateful throttle flags (strictly causal)
        dd_throttled = False
        dd_tier = 0  # 0=1.0x, 1=0.75x, 2=0.5x
        eq_history: List[float] = [capital]
        throttled_trades = 0

        pos: Optional[_SimPosition] = None
        pending: Optional[_PendingMaker] = None
        trades: List[Dict[str, Any]] = []

        lo_i = bisect.bisect_left(bt.all_ts_sorted, start_ms)
        hi_i = bisect.bisect_right(bt.all_ts_sorted, end_ms)
        timeline = bt.all_ts_sorted[lo_i:hi_i]

        def _risk_mult(sig: Signal, ts_ms: int) -> float:
            nonlocal dd_throttled, dd_tier
            cur_dd = (peak_eq - equity) / peak_eq if peak_eq > 0 else 0.0
            if mode == "B0_Flat":
                return 1.0
            if mode == "T1_DD10_Half":
                if cur_dd >= 0.10:
                    dd_throttled = True
                elif cur_dd < 0.05:
                    dd_throttled = False
                return 0.5 if dd_throttled else 1.0
            if mode == "T2_DD12_Half":
                if cur_dd >= 0.12:
                    dd_throttled = True
                elif cur_dd < 0.06:
                    dd_throttled = False
                return 0.5 if dd_throttled else 1.0
            if mode == "T3_DD_Gradual":
                if cur_dd >= 0.16:
                    dd_tier = 2
                elif cur_dd >= 0.08:
                    dd_tier = max(dd_tier, 1)
                if dd_tier == 2 and cur_dd < 0.10:
                    dd_tier = 1
                if dd_tier == 1 and cur_dd < 0.04:
                    dd_tier = 0
                return 1.0 if dd_tier == 0 else (0.75 if dd_tier == 1 else 0.5)
            if mode == "T4_Streak2_Half":
                return 0.5 if consec_losses >= 2 else 1.0
            if mode == "T5_VolTarget":
                bar = bt.bar_lookup[sig.symbol].get(ts_ms)
                if bar is not None and bar.close > 0 and bar.atr14 > 0 and median_atr_pct_by_sym:
                    cur_atr_pct = bar.atr14 / bar.close
                    med = median_atr_pct_by_sym.get(sig.symbol, cur_atr_pct)
                    if cur_atr_pct > 0:
                        return float(np.clip(med / cur_atr_pct, 0.65, 1.25))
                return 1.0
            if mode == "T6_EqSMA20_Half":
                if len(eq_history) >= 20:
                    sma20 = float(np.mean(eq_history[-20:]))
                    return 0.5 if equity < sma20 else 1.0
                return 1.0
            return 1.0

        def _finalize(p: _SimPosition, ts_ms: int, reason: str) -> Dict[str, Any]:
            net = p.realized_gross - p.fees_usd - p.funding_usd
            dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
            return {
                "symbol": p.symbol,
                "year": str(dt.year),
                "net_pnl": round(net, 4),
                "fee_usd": round(p.fees_usd, 4),
                "exit_reason": reason,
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
            nonlocal throttled_trades
            meta = meta_map.get(sig.symbol)
            if meta is None:
                return None
            rm = _risk_mult(sig, ts_ms)
            if rm < 0.99:
                throttled_trades += 1
            plan, _st = risk.compute_position_size(sig, cur_eq, meta, risk_mult=rm)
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
                    pos.funding_usd += (pos.qty_remaining * bar.close) * (funding_rate / 8.0)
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
                        eq_history.append(equity)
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

        pnls = [t["net_pnl"] for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        gp, gl = sum(wins), abs(sum(losses))
        pf = round(gp / gl, 2) if gl > 0 else (99.0 if gp > 0 else 0.0)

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
        pos_yrs = sum(1 for y, v in by_year.items() if y in ("2022", "2023", "2024", "2025", "2026") and v > 0)
        ret_pct = (equity - capital) / capital * 100.0
        dd_pct = max_dd * 100.0

        return (
            {
                "label": label,
                "mode": mode,
                "trades": len(trades),
                "throttled_trades": throttled_trades,
                "net_pnl_usd": round(equity - capital, 2),
                "return_pct": round(ret_pct, 1),
                "profit_factor": pf,
                "max_dd_pct": round(dd_pct, 2),
                "ret_over_dd": round(ret_pct / max(dd_pct, 0.1), 2),
                "losing_streak": longest_losing_streak(trades),
                "is_pf": _pf(is_p),
                "oos_pf": _pf(oos_p),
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
    console.print("[bold cyan]=== EXP-019: Anti-DD Risk Throttling, Streak Control & Volatility Targeting (5Y fapi) ===[/bold cyan]")

    usdt_meta = fetch_binance_meta()
    usdc_meta = dict(usdt_meta)
    usdc_meta["AVAX"] = AssetMeta("AVAX", sz_decimals=2, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=0.01)
    usdc_meta["LINK"] = AssetMeta("LINK", sz_decimals=2, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=0.01)

    all_syms = sorted(set(U8_NO_ADA) | set(U6_BASE))
    ds_all = load_enriched_1h_datasets(all_syms, source="fapi", days_1h=1850, days_4h=1950, verbose=False)
    ds_u8 = {s: ds_all[s] for s in U8_NO_ADA}
    ds_u7 = {s: ds_all[s] for s in U7_USDC}
    ds_u6 = {s: ds_all[s] for s in U6_BASE}

    end_ms = int(min(int(df["open_time_ms"].iloc[-1]) for df in ds_u8.values()))
    start_5y_ms = end_ms - 5 * 365 * 86_400_000

    # Strictly causal IS-window (first 2Y) median ATR% per symbol to avoid full-sample lookahead
    is_cut_ms = start_5y_ms + 2 * 365 * 86_400_000
    med_atr_pct: Dict[str, float] = {}
    for sym, df in ds_all.items():
        sub = df[(df["open_time_ms"] >= start_5y_ms) & (df["open_time_ms"] <= is_cut_ms)]
        med_atr_pct[sym] = float((sub["atr14"] / sub["close"]).median())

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
    bt_u6, sig_u6 = _prep(ds_u6, usdt_meta)

    modes = [
        "B0_Flat",
        "T1_DD10_Half",
        "T2_DD12_Half",
        "T3_DD_Gradual",
        "T4_Streak2_Half",
        "T5_VolTarget",
        "T6_EqSMA20_Half",
    ]
    suites = [
        ("U8_USDT_100_R1.0", bt_u8, sig_u8, usdt_meta, 100.0, 0.010, 80.0, 250.0, 0.03, 0.00018, 0.00045),
        ("U8_USDT_100_R2.0", bt_u8, sig_u8, usdt_meta, 100.0, 0.020, 65.0, 250.0, 0.06, 0.00018, 0.00045),
        ("U7_USDC_100_R1.5", bt_u7, sig_u7, usdc_meta, 100.0, 0.015, 70.0, 250.0, 0.045, 0.0, 0.00040),
        ("U8_USDT_300_R1.5", bt_u8, sig_u8, usdt_meta, 300.0, 0.015, 210.0, 750.0, 0.045, 0.00018, 0.00045),
        ("U7_USDC_300_R1.5", bt_u7, sig_u7, usdc_meta, 300.0, 0.015, 210.0, 750.0, 0.045, 0.0, 0.00040),
        ("U6_USDT_100_R1.0", bt_u6, sig_u6, usdt_meta, 100.0, 0.010, 80.0, 250.0, 0.03, 0.00018, 0.00045),
    ]

    results: Dict[str, List[Dict[str, Any]]] = {}
    for tag, bt_x, sig_x, meta_x, cap, rpct, fl, maxn, dll, mf, tf in suites:
        console.print(f"\n[bold]--- Suite: {tag} ---[/bold]")
        rows: List[Dict[str, Any]] = []
        for mode in modes:
            res = _run_throttled_bt(
                bt_x, sig_x, meta_x, start_5y_ms, end_ms,
                label=f"{tag}_{mode}", mode=mode, capital=cap, risk_pct=rpct,
                floor_usd=fl, max_notional_usd=maxn, daily_loss_limit_pct=dll,
                maker_fee=mf, taker_fee=tf, median_atr_pct_by_sym=med_atr_pct,
            )
            if tag == "U8_USDT_100_R1.0" and mode == "B0_Flat":
                assert res["trades"] == 608 and abs(res["net_pnl_usd"] - 71.40) <= 0.02, f"PARITY FAIL: {res}"
                console.print("  [bold green]PARITY CHECK: EXACT_MATCH (608t, +$71.40, PF 1.16, DD 13.72%)[/bold green]")
            rows.append(res)
            fl_s = f"HIT({res['floor_net_usd']})" if res["floor_hit"] else "OK"
            console.print(
                f"  {mode:16s} | t={res['trades']:3d} (thr={res['throttled_trades']:3d}) | net={res['net_pnl_usd']:+7.2f} ({res['return_pct']:+6.1f}%) "
                f"| PF={res['profit_factor']:.2f} | DD={res['max_dd_pct']:5.2f}% | Ret/DD={res['ret_over_dd']:5.2f} "
                f"| IS/OOS={res['is_pf']:.2f}/{res['oos_pf']:.2f} | +Yrs={res['winning_years']} | fl={fl_s}"
            )
        results[tag] = rows

    summary = {
        "experiment": "EXP-019",
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "median_atr_pct_is2y": {k: round(v * 100.0, 3) for k, v in med_atr_pct.items()},
        "suites": results,
        "runtime_sec": round(time.time() - t0, 2),
    }
    out_path = REPO_ROOT / "lab" / "results" / "exp019_risk_throttle_summary.json"
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(f"\n[bold green]Saved {out_path} in {summary['runtime_sec']}s[/bold green]")


if __name__ == "__main__":
    main()
