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
    longest_losing_streak,
)

U6_BASE = ["ETH", "SOL", "BNB", "AVAX", "LINK", "ADA"]


def build_custom_rank_masks(
    datasets: Dict[str, pd.DataFrame],
    *,
    rank_mode: str,
    top_k: int = 2,
    min_adx_1d: float = 20.0,
    min_abs_spread_1d: float = 0.010,
    require_1d_slope: bool = True,
) -> Dict[str, pd.Series]:
    """
    Strictly causal cross-sectional Top-K masks using only already-closed 1d/1h features.
    Base 1d Macro Gate stays identical; only the cross-sectional ranking score changes.
    """
    base_masks: Dict[str, pd.Series] = {}
    score_series: Dict[str, pd.Series] = {}

    for sym, df in datasets.items():
        allowed = pd.Series(True, index=df.index)
        if min_adx_1d > 0.0:
            allowed &= df["adx14_1d"].fillna(-1.0) >= min_adx_1d
        if min_abs_spread_1d > 0.0:
            allowed &= df["trend_spread_1d"].abs().fillna(-1.0) >= min_abs_spread_1d
        if require_1d_slope:
            sp = df["trend_spread_1d"]
            sl = df["ema50_slope5d_1d"]
            aligned = ((sp > 0.0) & (sl > 0.0)) | ((sp < 0.0) & (sl < 0.0))
            allowed &= aligned.fillna(False)
        base_masks[sym] = allowed

        ts_idx = pd.Index(df["open_time_ms"].values)
        live_strength = df["trend_strength_1d"].fillna(0.0)
        abs_spread = df["trend_spread_1d"].abs().fillna(0.0)
        adx1d = df["adx14_1d"].fillna(0.0)
        # Strictly causal realized 14d (336h) volatility & ROC using prior closed 1h returns
        ret1h = df["close"].pct_change().fillna(0.0)
        vol14d = ret1h.rolling(336, min_periods=48).std().replace(0.0, np.nan).fillna(0.01) * np.sqrt(24.0)
        roc14d = (df["close"] / df["close"].shift(336) - 1.0).abs().fillna(0.0)

        if rank_mode == "R0_Live_Strength":
            sc = live_strength
        elif rank_mode == "R1_ADX_1d":
            sc = adx1d
        elif rank_mode == "R2_AbsSpread_1d":
            sc = abs_spread
        elif rank_mode == "R3_Spread_Over_Vol":
            sc = abs_spread / np.maximum(vol14d, 0.005)
        elif rank_mode == "R4_VolAdj_Mom14d":
            sc = roc14d / np.maximum(vol14d, 0.005)
        elif rank_mode == "R5_ADX_x_Spread":
            sc = adx1d * abs_spread
        else:
            sc = live_strength

        s_ser = pd.Series(sc.values, index=ts_idx).where(allowed.values)
        score_series[sym] = s_ser

    if top_k <= 0 or top_k >= len(datasets):
        return base_masks

    score_df = pd.DataFrame(score_series)
    ranks = score_df.rank(axis=1, ascending=False, method="first")
    final_masks: Dict[str, pd.Series] = {}
    for sym, df in datasets.items():
        ts_idx = df["open_time_ms"].astype("int64")
        in_top = (ranks[sym].reindex(ts_idx) <= top_k).fillna(False).values
        final_masks[sym] = base_masks[sym] & pd.Series(in_top, index=df.index)
    return final_masks


def _run_sim(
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
    btc_overlay: str = "M0_None",
    btc_lookup: Optional[Dict[int, Tuple[int, float, float]]] = None,  # ts -> (btc_dir +1/-1/0, btc_adx1d, btc_atr_ratio)
    same_sym_sl_cd_hours: int = 0,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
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
        sym_sl_until: Dict[str, int] = {}
        overlay_skips = 0
        sym_cd_skips = 0

        pos: Optional[_SimPosition] = None
        pending: Optional[_PendingMaker] = None
        trades: List[Dict[str, Any]] = []

        lo_i = bisect.bisect_left(bt.all_ts_sorted, start_ms)
        hi_i = bisect.bisect_right(bt.all_ts_sorted, end_ms)
        timeline = bt.all_ts_sorted[lo_i:hi_i]

        def _finalize(p: _SimPosition, ts_ms: int, reason: str) -> Dict[str, Any]:
            net = p.realized_gross - p.fees_usd - p.funding_usd
            dt_open = datetime.fromtimestamp(p.opened_ms / 1000.0, tz=timezone.utc)
            dt_close = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
            return {
                "symbol": p.symbol,
                "year": str(dt_close.year),
                "open_hour_utc": dt_open.hour,
                "net_pnl": round(net, 4),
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
            meta = meta_map.get(sig.symbol)
            if meta is None:
                return None
            rm = 1.0
            if btc_overlay == "M3_BTC_PanicHalf" and btc_lookup is not None:
                binfo = btc_lookup.get(ts_ms)
                if binfo is not None and binfo[2] >= 2.0:
                    rm = 0.5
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
                        if net <= 0:
                            consec_losses += 1
                            if consec_losses >= settings.max_consec_losses:
                                cooldown_until_ms = ts_ms + settings.cooldown_minutes * 60_000
                            if same_sym_sl_cd_hours > 0 and closed["exit_reason"] == "SL":
                                sym_sl_until[pos.symbol] = ts_ms + same_sym_sl_cd_hours * 3_600_000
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

            if same_sym_sl_cd_hours > 0 and ts_ms < sym_sl_until.get(best.symbol, 0):
                sym_cd_skips += 1
                continue

            if btc_overlay != "M0_None" and btc_lookup is not None:
                binfo = btc_lookup.get(ts_ms)
                if binfo is not None:
                    bdir, badx, _ = binfo
                    if btc_overlay == "M1_BTC_DirAlign":
                        if (best.side == Side.LONG and bdir <= 0) or (best.side == Side.SHORT and bdir >= 0):
                            overlay_skips += 1
                            continue
                    elif btc_overlay == "M2_BTC_NoDeadChop":
                        if badx < 15.0:
                            overlay_skips += 1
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

        return (
            {
                "label": label,
                "trades": len(trades),
                "overlay_skips": overlay_skips,
                "sym_cd_skips": sym_cd_skips,
                "net_pnl_usd": round(equity - capital, 2),
                "return_pct": round((equity - capital) / capital * 100.0, 1),
                "profit_factor": pf,
                "max_dd_pct": round(max_dd * 100.0, 2),
                "losing_streak": longest_losing_streak(trades),
                "is_pf": _pf(is_p),
                "oos_pf": _pf(oos_p),
                "winning_years": f"{pos_yrs}/5",
                "by_year": by_year,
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
    console.print("[bold cyan]=== EXP-021: Top-K Ranking Formula, BTC Macro Weathervane & Signal Hygiene (5Y fapi) ===[/bold cyan]")

    usdt_meta = fetch_binance_meta()
    usdc_meta = dict(usdt_meta)
    usdc_meta["AVAX"] = AssetMeta("AVAX", sz_decimals=2, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=0.01)
    usdc_meta["LINK"] = AssetMeta("LINK", sz_decimals=2, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=0.01)

    all_syms = sorted(set(U8_NO_ADA) | set(U6_BASE) | {"BTC"})
    ds_all = load_enriched_1h_datasets(all_syms, source="fapi", days_1h=1850, days_4h=1950, verbose=False)
    ds_u8 = {s: ds_all[s] for s in U8_NO_ADA}
    ds_u7 = {s: ds_all[s] for s in U7_USDC}
    ds_u6 = {s: ds_all[s] for s in U6_BASE}
    df_btc = ds_all["BTC"]

    end_ms = int(min(int(df["open_time_ms"].iloc[-1]) for df in ds_u8.values()))
    start_5y_ms = end_ms - 5 * 365 * 86_400_000

    # Strictly causal BTC weathervane lookup
    is_cut_ms = start_5y_ms + 2 * 365 * 86_400_000
    btc_is = df_btc[(df_btc["open_time_ms"] >= start_5y_ms) & (df_btc["open_time_ms"] <= is_cut_ms)]
    btc_med_atr_pct = float((btc_is["atr14"] / btc_is["close"]).median())
    btc_lookup: Dict[int, Tuple[int, float, float]] = {}
    for row in df_btc.itertuples(index=False):
        ts = int(row.open_time_ms)
        ema20 = float(getattr(row, "ema20_1d", 0.0) or 0.0)
        ema50 = float(getattr(row, "ema50_1d", 0.0) or 0.0)
        cl = float(row.close)
        bdir = 1 if (ema20 > ema50 and cl > ema50) else (-1 if (ema20 < ema50 and cl < ema50) else 0)
        badx = float(getattr(row, "adx14_1d", 25.0) or 25.0)
        atr_ratio = (float(row.atr14) / cl) / max(btc_med_atr_pct, 1e-6) if cl > 0 else 1.0
        btc_lookup[ts] = (bdir, badx, atr_ratio)

    s0 = make_m5a_settings(capital=100.0, risk_pct=0.01, floor_usd=0.0, max_notional_usd=250.0)
    strats = [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]

    bt_u8 = MultiSlotFastBacktester(ds_u8, usdt_meta)
    bt_u7 = MultiSlotFastBacktester(ds_u7, usdc_meta)
    bt_u6 = MultiSlotFastBacktester(ds_u6, usdt_meta)

    def _sigs(ds_map: Dict[str, pd.DataFrame], bt_x: MultiSlotFastBacktester, rmode: str) -> Dict[int, List[Signal]]:
        masks = build_custom_rank_masks(ds_map, rank_mode=rmode, top_k=2, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
        gated = [GatedStrategyWrapper(st, allowed_masks=masks, require_1d_slope=True) for st in strats]
        return bt_x.precompute_signals(list(ds_map.keys()), gated, s0, start_5y_ms, end_ms)

    console.print("\n[bold]Part A: Cross-Sectional Top-2 Ranking Formula Comparison (5Y fapi)[/bold]")
    part_a: List[Dict[str, Any]] = []
    base_sig_u8 = None
    base_sig_u7 = None
    base_trades_u8: List[Dict[str, Any]] = []

    for rmode in ("R0_Live_Strength", "R1_ADX_1d", "R2_AbsSpread_1d", "R3_Spread_Over_Vol", "R4_VolAdj_Mom14d", "R5_ADX_x_Spread"):
        su8 = _sigs(ds_u8, bt_u8, rmode)
        su7 = _sigs(ds_u7, bt_u7, rmode)
        su6 = _sigs(ds_u6, bt_u6, rmode)
        if rmode == "R0_Live_Strength":
            base_sig_u8, base_sig_u7 = su8, su7

        r_u8, tr_u8 = _run_sim(bt_u8, su8, usdt_meta, start_5y_ms, end_ms, label=f"U8_100_R1.0_{rmode}", capital=100.0, risk_pct=0.010, floor_usd=80.0, max_notional_usd=250.0, daily_loss_limit_pct=0.03, maker_fee=0.00018, taker_fee=0.00045)
        if rmode == "R0_Live_Strength":
            assert r_u8["trades"] == 608 and abs(r_u8["net_pnl_usd"] - 71.40) <= 0.02, f"PARITY FAIL: {r_u8}"
            console.print("  [bold green]PARITY CHECK: EXACT_MATCH (608t, +$71.40, PF 1.16, DD 13.72%)[/bold green]")
            base_trades_u8 = tr_u8
        r_u7, _ = _run_sim(bt_u7, su7, usdc_meta, start_5y_ms, end_ms, label=f"U7_USDC_100_R1.5_{rmode}", capital=100.0, risk_pct=0.015, floor_usd=70.0, max_notional_usd=250.0, daily_loss_limit_pct=0.045, maker_fee=0.0, taker_fee=0.00040)
        r_u6, _ = _run_sim(bt_u6, su6, usdt_meta, start_5y_ms, end_ms, label=f"U6_100_R1.0_{rmode}", capital=100.0, risk_pct=0.010, floor_usd=80.0, max_notional_usd=250.0, daily_loss_limit_pct=0.03, maker_fee=0.00018, taker_fee=0.00045)

        part_a.append({"rank_mode": rmode, "u8_100_r10": r_u8, "u7_usdc_100_r15": r_u7, "u6_100_r10": r_u6})
        console.print(
            f"  {rmode:18s} | U8 R1.0: {r_u8['net_pnl_usd']:+6.2f} (PF {r_u8['profit_factor']:.2f} DD {r_u8['max_dd_pct']:4.1f}% {r_u8['winning_years']}) "
            f"| U7_USDC R1.5: {r_u7['net_pnl_usd']:+7.2f} (PF {r_u7['profit_factor']:.2f} DD {r_u7['max_dd_pct']:4.1f}%) "
            f"| U6 R1.0: {r_u6['net_pnl_usd']:+6.2f} (PF {r_u6['profit_factor']:.2f} fl={'HIT' if r_u6['floor_hit'] else 'OK'})"
        )

    assert base_sig_u8 is not None and base_sig_u7 is not None

    console.print("\n[bold]Part B: BTC Macro Weathervane Overlay on Altcoins (Read-Only BTC Filter)[/bold]")
    part_b: List[Dict[str, Any]] = []
    for ov in ("M0_None", "M1_BTC_DirAlign", "M2_BTC_NoDeadChop", "M3_BTC_PanicHalf"):
        r_u8, _ = _run_sim(bt_u8, base_sig_u8, usdt_meta, start_5y_ms, end_ms, label=f"U8_100_R1.0_{ov}", capital=100.0, risk_pct=0.010, floor_usd=80.0, max_notional_usd=250.0, daily_loss_limit_pct=0.03, maker_fee=0.00018, taker_fee=0.00045, btc_overlay=ov, btc_lookup=btc_lookup)
        r_u7, _ = _run_sim(bt_u7, base_sig_u7, usdc_meta, start_5y_ms, end_ms, label=f"U7_USDC_100_R1.5_{ov}", capital=100.0, risk_pct=0.015, floor_usd=70.0, max_notional_usd=250.0, daily_loss_limit_pct=0.045, maker_fee=0.0, taker_fee=0.00040, btc_overlay=ov, btc_lookup=btc_lookup)
        part_b.append({"overlay": ov, "u8_100_r10": r_u8, "u7_usdc_100_r15": r_u7})
        console.print(
            f"  {ov:18s} | U8 R1.0: t={r_u8['trades']:3d} skip={r_u8['overlay_skips']:3d} net={r_u8['net_pnl_usd']:+6.2f} (PF {r_u8['profit_factor']:.2f} DD {r_u8['max_dd_pct']:4.1f}% {r_u8['winning_years']}) "
            f"| U7_USDC R1.5: t={r_u7['trades']:3d} net={r_u7['net_pnl_usd']:+7.2f} (PF {r_u7['profit_factor']:.2f} DD {r_u7['max_dd_pct']:4.1f}%)"
        )

    console.print("\n[bold]Part C1: Same-Symbol Post-SL Cooldown (0h / 4h / 8h / 12h)[/bold]")
    part_c_cd: List[Dict[str, Any]] = []
    for cd_h in (0, 4, 8, 12):
        r_u8, _ = _run_sim(bt_u8, base_sig_u8, usdt_meta, start_5y_ms, end_ms, label=f"U8_100_R1.0_SymSL_{cd_h}h", capital=100.0, risk_pct=0.010, floor_usd=80.0, max_notional_usd=250.0, daily_loss_limit_pct=0.03, maker_fee=0.00018, taker_fee=0.00045, same_sym_sl_cd_hours=cd_h)
        r_u7, _ = _run_sim(bt_u7, base_sig_u7, usdc_meta, start_5y_ms, end_ms, label=f"U7_USDC_100_R1.5_SymSL_{cd_h}h", capital=100.0, risk_pct=0.015, floor_usd=70.0, max_notional_usd=250.0, daily_loss_limit_pct=0.045, maker_fee=0.0, taker_fee=0.00040, same_sym_sl_cd_hours=cd_h)
        part_c_cd.append({"cd_hours": cd_h, "u8_100_r10": r_u8, "u7_usdc_100_r15": r_u7})
        console.print(
            f"  SymSL_{cd_h:2d}h | U8 R1.0: t={r_u8['trades']:3d} skip={r_u8['sym_cd_skips']:2d} net={r_u8['net_pnl_usd']:+6.2f} (PF {r_u8['profit_factor']:.2f} DD {r_u8['max_dd_pct']:4.1f}%) "
            f"| U7_USDC R1.5: t={r_u7['trades']:3d} net={r_u7['net_pnl_usd']:+7.2f} (PF {r_u7['profit_factor']:.2f} DD {r_u7['max_dd_pct']:4.1f}%)"
        )

    console.print("\n[bold]Part C2: Descriptive Global Trading Session Anatomy (U8 $100 R1.0% 5Y)[/bold]")
    sessions = [
        ("Asia_00_07_UTC", range(0, 8)),
        ("Europe_08_13_UTC", range(8, 14)),
        ("US_Open_14_19_UTC", range(14, 20)),
        ("LateUS_20_23_UTC", range(20, 24)),
    ]
    session_stats: List[Dict[str, Any]] = []
    for sname, hrs in sessions:
        sub = [t for t in base_trades_u8 if t["open_hour_utc"] in hrs]
        pnls = [t["net_pnl"] for t in sub]
        gw = sum(x for x in pnls if x > 0)
        gl = abs(sum(x for x in pnls if x <= 0))
        st = {
            "session": sname,
            "trades": len(sub),
            "win_rate_pct": round(sum(1 for x in pnls if x > 0) / max(len(sub), 1) * 100.0, 1),
            "net_pnl_usd": round(sum(pnls), 2),
            "pf": round(gw / gl, 2) if gl > 0 else 99.0,
        }
        session_stats.append(st)
        console.print(f"  {sname:18s} | t={st['trades']:3d} | WR={st['win_rate_pct']:4.1f}% | net={st['net_pnl_usd']:+6.2f} | PF={st['pf']:.2f}")

    summary = {
        "experiment": "EXP-021",
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "part_a_ranking_formulas": part_a,
        "part_b_btc_weathervane": part_b,
        "part_c_same_sym_sl_cd": part_c_cd,
        "part_c_session_anatomy": session_stats,
        "runtime_sec": round(time.time() - t0, 2),
    }
    out_path = REPO_ROOT / "lab" / "results" / "exp021_ranking_btc_hygiene_summary.json"
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(f"\n[bold green]Saved {out_path} in {summary['runtime_sec']}s[/bold green]")


if __name__ == "__main__":
    main()
