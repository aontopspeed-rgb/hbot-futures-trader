from __future__ import annotations

import bisect
import json
import math
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd
from rich.console import Console
from rich.table import Table

from hbot.backtest.engine import _PendingMaker, _SimPosition, compute_walk_forward_split
from hbot.config import Settings
from hbot.models import AssetMeta, BacktestMetrics, EntryType, PositionSizePlan, Regime, Side, Signal
from hbot.risk import floor_to_decimals
from hbot.strategies.base import BaseStrategy
from hbot.strategies.registry import ALL_STRATEGIES
from lab.data_loader import REPO_ROOT, fetch_binance_meta, load_enriched_1h_datasets
from lab.exp010_topk_robustness import LabDonchian48Strategy, LabPullbackCtaStrategy
from lab.exp011_symbol_cooldown_macro_blackout import HOUR_MS, LabFastBacktester, summarize_metrics
from lab.multi_year_cli import (
    GatedStrategyWrapper,
    ResearchRiskManager,
    build_topk_and_macro_masks,
    make_research_settings,
)

CRYPTO_U3 = ["ETH", "SOL", "BNB"]
CRYPTO_U8 = ["ETH", "SOL", "BNB", "AVAX", "LINK", "DOGE", "XRP", "DOT"]
TRADFI_10 = ["XAU", "XAG", "TSLA", "MSTR", "NVDA", "CL", "QQQ", "MU", "SNDK", "SOXL"]
TRADFI_9_WARM = ["XAU", "XAG", "TSLA", "MSTR", "NVDA", "CL", "QQQ", "MU", "SNDK"]
TRADFI_CORE6 = ["XAU", "XAG", "CL", "NVDA", "MU", "TSLA"]
TRADFI_COMMOD3 = ["XAU", "XAG", "CL"]
TRADFI_LOWVOL = ["XAU", "QQQ", "CL"]
TRADFI_SET = set(TRADFI_10)


def is_tradfi_session_blocked(ts_ms: int, guard: str) -> bool:
    """Strictly causal UTC session guard for TradFi Perpetuals (no look-ahead)."""
    if guard == "G0_24x7":
        return False
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    wd = dt.weekday()  # Mon=0 .. Sun=6
    hr = dt.hour
    if guard == "G1_NoSatSun":
        return wd in (5, 6)
    if guard == "G2_USSessionGuard":
        return (wd == 4 and hr >= 21) or (wd in (5, 6)) or (wd == 0 and hr < 15)
    raise ValueError(f"Unknown guard: {guard}")


class FlexPullbackCta(BaseStrategy):
    """Exact mirror of h1_pullback_cta supporting per-symbol min_sl_pct overrides (lab only)."""

    name = "h1_pullback_cta"
    allowed_regimes = (Regime.TRENDING_UP, Regime.TRENDING_DOWN)

    def __init__(self, min_sl_pct: float = 0.008):
        self.min_sl_pct = min_sl_pct

    def generate_signal(
        self, df: pd.DataFrame, idx: int, symbol: str, regime: Regime, settings: Settings
    ) -> Optional[Signal]:
        if idx < 60 or regime not in self.allowed_regimes:
            return None
        row = df.iloc[idx]
        if (
            pd.isna(row.get("trend_spread_1d"))
            or pd.isna(row.get("trend_spread_4h"))
            or pd.isna(row.get("adx14_4h"))
            or pd.isna(row.get("atr14"))
            or float(row["atr14"]) <= 0
        ):
            return None
        close = float(row["close"])
        open_ = float(row["open"])
        high = float(row["high"])
        low = float(row["low"])
        atr_val = float(row["atr14"])
        ema21 = float(row["ema21"])
        ema50 = float(row["ema50"])
        rsi14 = float(row["rsi14"])
        sp1d = float(row["trend_spread_1d"])
        sp4h = float(row["trend_spread_4h"])
        adx4h = float(row["adx14_4h"])
        if adx4h < 22.0:
            return None
        sl_dist = 1.8 * atr_val
        sl_pct = sl_dist / close
        if sl_pct < self.min_sl_pct or sl_pct > 0.060:
            return None

        if (
            regime == Regime.TRENDING_UP and sp1d > 0.005 and sp4h > 0.003
            and low <= ema50 * 1.003 and close > ema21 and close > open_ and 38.0 <= rsi14 <= 56.0
        ):
            entry = close - 0.08 * atr_val
            return Signal(
                symbol=symbol, side=Side.LONG, strategy=self.name, regime=regime,
                entry_type=EntryType.MAKER_LIMIT, entry_price=entry,
                stop_loss=entry - sl_dist, tp1_price=entry + 1.80 * sl_dist, tp2_price=entry + 8.00 * sl_dist,
                score=min(100.0, 55.0 + adx4h * 0.7 + abs(sp1d) * 500.0),
                reason="1d+4h macro uptrend; 1h EMA50 pullback bounce (CTA)",
                timestamp_ms=int(row["close_time_ms"]), ttl_bars=2,
            )
        if (
            regime == Regime.TRENDING_DOWN and sp1d < -0.005 and sp4h < -0.003
            and high >= ema50 * 0.997 and close < ema21 and close < open_ and 44.0 <= rsi14 <= 62.0
        ):
            entry = close + 0.08 * atr_val
            return Signal(
                symbol=symbol, side=Side.SHORT, strategy=self.name, regime=regime,
                entry_type=EntryType.MAKER_LIMIT, entry_price=entry,
                stop_loss=entry + sl_dist, tp1_price=entry - 1.80 * sl_dist, tp2_price=entry - 8.00 * sl_dist,
                score=min(100.0, 55.0 + adx4h * 0.7 + abs(sp1d) * 500.0),
                reason="1d+4h macro downtrend; 1h EMA50 relief rally rejected (CTA)",
                timestamp_ms=int(row["close_time_ms"]), ttl_bars=2,
            )
        return None


class FlexDonchian48(BaseStrategy):
    """Exact mirror of h1_donchian_48 supporting min_adx_4h and custom min_sl_pct (lab only)."""

    name = "h1_donchian_48"
    allowed_regimes = (Regime.TRENDING_UP, Regime.TRENDING_DOWN)

    def __init__(self, min_adx_4h: float = 22.0, min_sl_pct: float = 0.008):
        self.min_adx_4h = min_adx_4h
        self.min_sl_pct = min_sl_pct

    def generate_signal(
        self, df: pd.DataFrame, idx: int, symbol: str, regime: Regime, settings: Settings
    ) -> Optional[Signal]:
        if idx < 60 or regime not in self.allowed_regimes:
            return None
        row = df.iloc[idx]
        if (
            pd.isna(row.get("trend_spread_1d"))
            or pd.isna(row.get("trend_spread_4h"))
            or pd.isna(row.get("prev_high_48"))
            or pd.isna(row.get("atr14"))
            or float(row["atr14"]) <= 0
        ):
            return None
        if self.min_adx_4h > 0.0:
            adx4h_raw = row.get("adx14_4h")
            if pd.isna(adx4h_raw) or float(adx4h_raw) < self.min_adx_4h:
                return None
        close = float(row["close"])
        open_ = float(row["open"])
        atr_val = float(row["atr14"])
        sp1d = float(row["trend_spread_1d"])
        sp4h = float(row["trend_spread_4h"])
        vol_ratio = float(row["vol_ratio"]) if not pd.isna(row.get("vol_ratio")) else 0.0
        if vol_ratio < 1.20:
            return None
        sl_dist = 2.2 * atr_val
        sl_pct = sl_dist / close
        if sl_pct < self.min_sl_pct or sl_pct > 0.060:
            return None

        if (
            regime == Regime.TRENDING_UP and sp1d > 0.005 and sp4h > 0.003
            and close > float(row["prev_high_48"]) and close > open_
        ):
            return Signal(
                symbol=symbol, side=Side.LONG, strategy=self.name, regime=regime,
                entry_type=EntryType.TAKER_MARKET, entry_price=close,
                stop_loss=close - sl_dist, tp1_price=close + 1.80 * sl_dist, tp2_price=close + 8.00 * sl_dist,
                score=min(100.0, 52.0 + vol_ratio * 12.0 + abs(sp1d) * 400.0),
                reason="1d+4h macro uptrend; 48h Donchian breakout with volume",
                timestamp_ms=int(row["close_time_ms"]), ttl_bars=1,
            )
        if (
            regime == Regime.TRENDING_DOWN and sp1d < -0.005 and sp4h < -0.003
            and close < float(row["prev_low_48"]) and close < open_
        ):
            return Signal(
                symbol=symbol, side=Side.SHORT, strategy=self.name, regime=regime,
                entry_type=EntryType.TAKER_MARKET, entry_price=close,
                stop_loss=close + sl_dist, tp1_price=close - 1.80 * sl_dist, tp2_price=close - 8.00 * sl_dist,
                score=min(100.0, 52.0 + vol_ratio * 12.0 + abs(sp1d) * 400.0),
                reason="1d+4h macro downtrend; 48h Donchian breakdown with volume",
                timestamp_ms=int(row["close_time_ms"]), ttl_bars=1,
            )
        return None


class FlexRiskManager(ResearchRiskManager):
    """Lab RiskManager allowing custom min_sl_pct override per symbol (for low-vol TradFi test)."""

    def __init__(self, settings: Settings, min_sl_override: float = 0.008):
        super().__init__(settings)
        self.min_sl_override = min_sl_override

    def compute_position_size(
        self, signal: Signal, equity: float, asset_meta: AssetMeta, risk_mult: float = 1.0
    ) -> Tuple[Optional[PositionSizePlan], str]:
        sl_pct = signal.sl_distance_pct
        if sl_pct <= 0 or sl_pct < self.min_sl_override * 0.999:
            return None, f"SL_TOO_TIGHT ({sl_pct:.4%} < {self.min_sl_override:.4%})"
        max_sl = self.settings.effective_max_sl_pct()
        if sl_pct > max_sl:
            return None, f"SL_TOO_WIDE ({sl_pct:.4%} > {max_sl:.4%})"

        leverage = min(self.settings.leverage, asset_meta.max_leverage)
        effective_risk_pct = max(0.003, min(0.025, self.settings.risk_per_trade_pct * risk_mult))
        raw_notional = (equity * effective_risk_pct) / sl_pct
        notional = min(raw_notional, self.settings.max_notional_usd, equity * leverage * 0.65)
        if notional < self.settings.min_notional_usd:
            return None, "NOTIONAL_BELOW_MIN"

        qty_total = floor_to_decimals(notional / signal.entry_price, asset_meta.sz_decimals)
        actual_notional = qty_total * signal.entry_price
        venue_min = asset_meta.min_notional if asset_meta.min_notional > 0 else 10.0
        if qty_total <= 0 or (asset_meta.min_qty > 0 and qty_total < asset_meta.min_qty) or actual_notional < venue_min:
            return None, "ROUNDED_NOTIONAL_BELOW_MIN"

        qty_tp1 = floor_to_decimals(qty_total * self.settings.tp1_close_ratio, asset_meta.sz_decimals)
        qty_tp2 = floor_to_decimals(qty_total - qty_tp1, asset_meta.sz_decimals)
        if qty_tp1 <= 0 or (asset_meta.min_qty > 0 and qty_tp1 < asset_meta.min_qty):
            qty_tp1, qty_tp2 = qty_total, 0.0
        elif qty_tp2 > 0 and asset_meta.min_qty > 0 and qty_tp2 < asset_meta.min_qty:
            qty_tp1, qty_tp2 = qty_total, 0.0

        margin_usd = actual_notional / leverage
        if margin_usd > equity * 0.70:
            return None, "MARGIN_TOO_HIGH"

        return PositionSizePlan(
            symbol=signal.symbol, side=signal.side, qty_total=qty_total,
            qty_tp1=qty_tp1, qty_tp2=qty_tp2, notional_usd=actual_notional,
            margin_usd=margin_usd, risk_usd=actual_notional * sl_pct, sl_pct=sl_pct, leverage=leverage,
        ), "OK"


class TradFiFastBacktester(LabFastBacktester):
    """Extends LabFastBacktester with causal TradFi-only session guard & optional min_sl override."""

    def run_tradfi(
        self,
        *,
        label: str,
        sig_map: Dict[int, List[Signal]],
        settings: Settings,
        start_ms: int,
        end_ms: int,
        session_guard: str = "G0_24x7",
        tradfi_symbols: Sequence[str] = TRADFI_10,
        min_sl_override: Optional[float] = None,
    ) -> BacktestMetrics:
        tf_set = set(tradfi_symbols)
        risk = FlexRiskManager(settings, min_sl_override=min_sl_override) if min_sl_override is not None else ResearchRiskManager(settings)
        maker_fee, taker_fee, slip_bps = settings.effective_fee_profile()
        slip = slip_bps / 10_000.0
        funding_bars_per_8h = 8.0
        runner_trail_atr_mult = settings.runner_trail_atr_mult
        be_buf = settings.be_fee_buffer_pct
        funding_rate = settings.funding_rate_8h

        equity = settings.initial_capital
        peak_equity = equity
        max_dd_pct = 0.0
        day_key: Optional[str] = None
        day_start_equity = equity
        daily_pnl = 0.0
        consec_losses = 0
        cooldown_until_ms = 0

        pos: Optional[_SimPosition] = None
        pending: Optional[_PendingMaker] = None
        trades: List[Dict[str, Any]] = []
        equity_curve: List[Dict[str, Any]] = []
        signals_generated = 0
        signals_skipped_unfilled = 0
        maker_signals = 0
        maker_filled = 0

        lo_i = bisect.bisect_left(self.all_ts_sorted, start_ms)
        hi_i = bisect.bisect_right(self.all_ts_sorted, end_ms)
        timeline = self.all_ts_sorted[lo_i:hi_i]

        def _finalize(p: _SimPosition, ts_ms: int, reason: str) -> Dict[str, Any]:
            avg_exit = p.exit_weighted_sum / max(p.exit_qty_sum, 1e-12)
            net = p.realized_gross - p.fees_usd - p.funding_usd
            hold_mins = max(0.0, (ts_ms - p.opened_ms) / 60_000.0)
            return {
                "symbol": p.symbol, "side": p.side.value, "strategy": p.strategy, "regime": p.regime,
                "entry_price": round(p.entry_price, 6), "avg_exit_price": round(avg_exit, 6),
                "qty": p.qty_initial, "notional_usd": round(p.notional_usd, 2),
                "gross_pnl": round(p.realized_gross, 4), "fee_usd": round(p.fees_usd, 4),
                "funding_usd": round(p.funding_usd, 4), "net_pnl": round(net, 4),
                "exit_reason": reason, "tp1_hit": p.tp1_hit, "hold_minutes": round(hold_mins, 1),
                "opened_at": datetime.fromtimestamp(p.opened_ms / 1000.0, tz=timezone.utc).isoformat(),
                "closed_at": datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat(),
            }

        def _close_rem(p: _SimPosition, exit_px: float, ts_ms: int, reason: str, is_maker: bool) -> Dict[str, Any]:
            qty = p.qty_remaining
            p.realized_gross += ((exit_px - p.entry_price) if p.side == Side.LONG else (p.entry_price - exit_px)) * qty
            p.fees_usd += qty * exit_px * (maker_fee if is_maker else taker_fee)
            p.exit_weighted_sum += exit_px * qty
            p.exit_qty_sum += qty
            p.qty_remaining = 0.0
            return _finalize(p, ts_ms, reason)

        def _open_pos(sig: Signal, cur_eq: float, step_i: int, ts_ms: int, is_maker: bool) -> Optional[_SimPosition]:
            meta = self.meta_map.get(sig.symbol)
            if meta is None:
                return None
            plan, _ = risk.compute_position_size(sig, cur_eq, meta, risk_mult=1.0)
            if plan is None:
                return None
            fill_px = sig.entry_price if is_maker else (sig.entry_price * (1.0 + slip) if sig.side == Side.LONG else sig.entry_price * (1.0 - slip))
            return _SimPosition(
                symbol=sig.symbol, side=sig.side, strategy=sig.strategy, regime=sig.regime.value,
                entry_type=sig.entry_type, entry_price=fill_px, qty_initial=plan.qty_total,
                qty_remaining=plan.qty_total, qty_tp1=plan.qty_tp1, notional_usd=plan.qty_total * fill_px,
                stop_loss=sig.stop_loss, tp1_price=sig.tp1_price, tp2_price=sig.tp2_price,
                entry_bar_idx=step_i, opened_ms=ts_ms, fees_usd=plan.qty_total * fill_px * (maker_fee if is_maker else taker_fee),
            )

        for step, ts_ms in enumerate(timeline):
            cur_day = self.day_keys[ts_ms]
            if cur_day != day_key:
                day_key = cur_day
                day_start_equity = equity
                daily_pnl = 0.0

            # Cancel resting TradFi pending limit order entering a blocked weekend/session window
            if pending is not None and pos is None and session_guard != "G0_24x7" and pending.signal.symbol in tf_set:
                if is_tradfi_session_blocked(ts_ms, session_guard) or is_tradfi_session_blocked(ts_ms + HOUR_MS, session_guard):
                    signals_skipped_unfilled += 1
                    pending = None

            if pending is not None and pos is None:
                sym = pending.signal.symbol
                bar = self.bar_lookup[sym].get(ts_ms)
                if bar is not None:
                    sig = pending.signal
                    filled = (sig.side == Side.LONG and bar.low <= sig.entry_price) or (sig.side == Side.SHORT and bar.high >= sig.entry_price)
                    if filled:
                        pos = _open_pos(sig, equity, step, ts_ms, is_maker=True)
                        if pos is not None:
                            maker_filled += 1
                        pending = None
                    elif ts_ms >= pending.expires_at_ms:
                        signals_skipped_unfilled += 1
                        pending = None

            if pos is not None:
                bar = self.bar_lookup[pos.symbol].get(ts_ms)
                if bar is not None:
                    pos.funding_usd += (pos.qty_remaining * bar.close) * (funding_rate / funding_bars_per_8h)
                    closed_trade: Optional[Dict[str, Any]] = None
                    if pos.side == Side.LONG:
                        if bar.low <= pos.stop_loss:
                            closed_trade = _close_rem(pos, pos.stop_loss * (1.0 - slip), ts_ms, "BE_STOP" if pos.tp1_hit else "SL", False)
                        else:
                            if not pos.tp1_hit and bar.high >= pos.tp1_price:
                                qty = min(pos.qty_tp1, pos.qty_remaining)
                                pos.realized_gross += (pos.tp1_price - pos.entry_price) * qty
                                pos.fees_usd += qty * pos.tp1_price * maker_fee
                                pos.exit_weighted_sum += pos.tp1_price * qty
                                pos.exit_qty_sum += qty
                                pos.qty_remaining = max(0.0, pos.qty_remaining - qty)
                                pos.tp1_hit = True
                                pos.stop_loss = pos.entry_price * (1.0 + be_buf)
                                if pos.qty_remaining <= 1e-12:
                                    closed_trade = _finalize(pos, ts_ms, "TP1_FULL")
                            if closed_trade is None and pos.tp1_hit and bar.high >= pos.tp2_price:
                                closed_trade = _close_rem(pos, pos.tp2_price, ts_ms, "TP2", True)
                            if closed_trade is None and pos.tp1_hit and runner_trail_atr_mult > 0 and bar.atr14 > 0:
                                pos.stop_loss = max(pos.stop_loss, bar.high - runner_trail_atr_mult * bar.atr14)
                    else:
                        if bar.high >= pos.stop_loss:
                            closed_trade = _close_rem(pos, pos.stop_loss * (1.0 + slip), ts_ms, "BE_STOP" if pos.tp1_hit else "SL", False)
                        else:
                            if not pos.tp1_hit and bar.low <= pos.tp1_price:
                                qty = min(pos.qty_tp1, pos.qty_remaining)
                                pos.realized_gross += (pos.entry_price - pos.tp1_price) * qty
                                pos.fees_usd += qty * pos.tp1_price * maker_fee
                                pos.exit_weighted_sum += pos.tp1_price * qty
                                pos.exit_qty_sum += qty
                                pos.qty_remaining = max(0.0, pos.qty_remaining - qty)
                                pos.tp1_hit = True
                                pos.stop_loss = pos.entry_price * (1.0 - be_buf)
                                if pos.qty_remaining <= 1e-12:
                                    closed_trade = _finalize(pos, ts_ms, "TP1_FULL")
                            if closed_trade is None and pos.tp1_hit and bar.low <= pos.tp2_price:
                                closed_trade = _close_rem(pos, pos.tp2_price, ts_ms, "TP2", True)
                            if closed_trade is None and pos.tp1_hit and runner_trail_atr_mult > 0 and bar.atr14 > 0:
                                pos.stop_loss = min(pos.stop_loss, bar.low + runner_trail_atr_mult * bar.atr14)

                    if closed_trade is not None:
                        net = closed_trade["net_pnl"]
                        equity += net
                        daily_pnl += net
                        closed_trade["pnl_pct_equity"] = net / max(equity - net, 1.0)
                        trades.append(closed_trade)
                        if net <= 0:
                            consec_losses += 1
                            if consec_losses >= settings.max_consec_losses:
                                cooldown_until_ms = ts_ms + settings.cooldown_minutes * 60_000
                        else:
                            consec_losses = 0
                        pos = None

            if equity > peak_equity:
                peak_equity = equity
            dd = (peak_equity - equity) / peak_equity if peak_equity > 0 else 0.0
            if dd > max_dd_pct:
                max_dd_pct = dd
            equity_curve.append({"ts": cur_day, "equity": round(equity, 2)})

            if pos is not None or pending is not None:
                continue
            if equity <= settings.equity_floor_usd:
                break
            if daily_pnl <= -abs(day_start_equity * settings.daily_loss_limit_pct):
                continue
            if consec_losses >= settings.max_consec_losses and ts_ms < cooldown_until_ms:
                continue

            raw_cands = sig_map.get(ts_ms)
            if not raw_cands:
                continue
            decision_ms = ts_ms + HOUR_MS
            if session_guard != "G0_24x7" and is_tradfi_session_blocked(decision_ms, session_guard):
                cands = [s for s in raw_cands if s.symbol not in tf_set]
            else:
                cands = raw_cands
            if not cands:
                continue

            best = max(cands, key=lambda s: s.score)
            signals_generated += 1
            if best.entry_type == EntryType.MAKER_LIMIT:
                maker_signals += 1
                pending = _PendingMaker(signal=best, expires_at_ms=ts_ms + best.ttl_bars * HOUR_MS)
            else:
                pos = _open_pos(best, equity, step, ts_ms, is_maker=False)

        if pos is not None:
            sym_bars = self.bar_lookup[pos.symbol]
            last_ts = max(t for t in timeline if t in sym_bars)
            closed_trade = _close_rem(pos, sym_bars[last_ts].close, last_ts, "END_OF_TEST", False)
            equity += closed_trade["net_pnl"]
            trades.append(closed_trade)

        n = len(trades)
        wins = [t["net_pnl"] for t in trades if t["net_pnl"] > 0]
        losses = [t["net_pnl"] for t in trades if t["net_pnl"] <= 0]
        gw, gl = sum(wins), abs(sum(losses))
        pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
        return BacktestMetrics(
            label=label, window="FULL", venue=settings.exchange_venue,
            start_equity=round(settings.initial_capital, 2), end_equity=round(equity, 2),
            net_pnl_usd=round(equity - settings.initial_capital, 2),
            return_pct=round(100.0 * (equity - settings.initial_capital) / settings.initial_capital, 2),
            trades_count=n, wins=len(wins), losses=len(losses),
            win_rate_pct=round(100.0 * len(wins) / n, 1) if n > 0 else 0.0,
            profit_factor=round(pf, 2), max_drawdown_pct=round(100.0 * max_dd_pct, 2),
            total_fee_usd=round(sum(t["fee_usd"] for t in trades), 2),
            total_funding_usd=round(sum(t["funding_usd"] for t in trades), 3),
            avg_hold_minutes=round(sum(t["hold_minutes"] for t in trades) / n, 1) if n > 0 else 0.0,
            tp1_hit_rate_pct=round(100.0 * sum(1 for t in trades if t["tp1_hit"]) / n, 1) if n > 0 else 0.0,
            maker_fill_rate_pct=round(100.0 * maker_filled / maker_signals, 1) if maker_signals > 0 else 100.0,
            signals_generated=signals_generated, signals_skipped_unfilled=signals_skipped_unfilled,
            equity_curve=equity_curve, trades=trades,
        )


def monthly_pnl_map(trades: List[Dict[str, Any]], months: Sequence[str]) -> Dict[str, float]:
    buckets: Dict[str, float] = {m: 0.0 for m in months}
    for t in trades:
        mk = str(t["closed_at"])[:7]
        if mk in buckets:
            buckets[mk] += float(t["net_pnl"])
    return {m: round(buckets[m], 2) for m in months}


def pearson_corr(xs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    n = len(xs)
    if n < 3:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx == 0 or dy == 0:
        return None
    return round(num / (dx * dy), 3)


def main() -> None:
    t0 = time.time()
    console = Console(width=155)
    meta_map = fetch_binance_meta(include_tradfi=True)

    console.print("[bold cyan]EXP-012: Loading cached Crypto U8_NoADA + fetching 10 TradFi fapi Perpetuals...[/bold cyan]")
    crypto_ds = load_enriched_1h_datasets(CRYPTO_U8, source="fapi", days_1h=1850, days_4h=1950)
    common_end_ms = min(int(df["open_time_ms"].iloc[-1]) for df in crypto_ds.values())
    tradfi_ds = load_enriched_1h_datasets(
        TRADFI_10, source="fapi", days_1h=420, days_4h=480, end_ms=common_end_ms, allow_vision_fallback=False,
    )
    all_ds = {**crypto_ds, **tradfi_ds}

    sync_start_ms = int(datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    full26_start_ms = int(datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    sync_years = max(0.01, (common_end_ms - sync_start_ms) / (365.0 * 86_400_000))
    full26_years = max(0.01, (common_end_ms - full26_start_ms) / (365.0 * 86_400_000))
    console.print(
        f"Sync window: 2026-06-01 -> {datetime.fromtimestamp(common_end_ms/1000, tz=timezone.utc):%Y-%m-%d} UTC ({sync_years:.3f}Y) | "
        f"Full 2026: 2026-01-01 -> {datetime.fromtimestamp(common_end_ms/1000, tz=timezone.utc):%Y-%m-%d} UTC ({full26_years:.3f}Y)"
    )

    s_raw = make_research_settings(capital=100.0, risk_pct=0.01, floor_usd=0.0, max_notional_usd=250.0)
    s_m5a = s_raw.model_copy(update={"cooldown_minutes": 1440})
    raw_strats = [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]
    m5a_strats = [LabPullbackCtaStrategy(), LabDonchian48Strategy(min_adx_4h=22.0)]
    tight_strats = [FlexPullbackCta(min_sl_pct=0.005), FlexDonchian48(min_adx_4h=22.0, min_sl_pct=0.005)]

    # =========================================================================
    # PART A: Single-Symbol TradFi Diagnostics (10 contracts)
    # =========================================================================
    console.print("\n[bold cyan]=== PART A: Single-Symbol TradFi Diagnostics (Post-EMA50_1d Warmup) ===[/bold cyan]")
    part_a_meta: List[Dict[str, Any]] = []
    part_a_runs: List[Dict[str, Any]] = []

    for sym in TRADFI_10:
        df = tradfi_ds[sym]
        first_ms = int(df.iloc[0]["open_time_ms"])
        warm = df[df["trend_spread_1d"].notna() & df["adx14_1d"].notna() & df["ema50_slope5d_1d"].notna()]
        warm_ms = int(warm.iloc[0]["open_time_ms"]) if not warm.empty else first_ms
        valid_days = round((common_end_ms - warm_ms) / 86_400_000, 1)
        yrs = max(0.01, valid_days / 365.0)

        # Microstructure stats on valid window
        dts = pd.to_datetime(warm["open_time_ms"], unit="ms", utc=True)
        rng_pct = (warm["high"] - warm["low"]) / warm["close"] * 100.0
        wkd_rng = float(rng_pct[dts.dt.weekday < 5].mean()) if len(warm) else 0.0
        wke_rng = float(rng_pct[dts.dt.weekday >= 5].mean()) if len(warm) else 0.0
        tr_bars = warm[warm["trend_spread_1d"].abs() > 0.005]
        sl_pass_pct = float(((1.8 * tr_bars["atr14"] / tr_bars["close"]) >= 0.008).mean() * 100.0) if len(tr_bars) else 0.0

        part_a_meta.append({
            "symbol": sym,
            "first_1h_utc": datetime.fromtimestamp(first_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d"),
            "first_valid_1d_utc": datetime.fromtimestamp(warm_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d"),
            "valid_days": valid_days,
            "weekday_avg_1h_range_pct": round(wkd_rng, 3),
            "weekend_avg_1h_range_pct": round(wke_rng, 3),
            "trend_bars_pass_sl080_pct": round(sl_pass_pct, 1),
        })

        bt = TradFiFastBacktester({sym: df}, meta_map)
        sub_df = {sym: warm}
        sp = compute_walk_forward_split(sub_df, train_ratio=0.70) if len(warm) >= 200 else (warm_ms, warm_ms, common_end_ms)

        sig_raw = bt.precompute_signals(raw_strats, s_raw, warm_ms, common_end_ms)
        sig_m5a = bt.precompute_signals(m5a_strats, s_m5a, warm_ms, common_end_ms)

        run_defs = [
            ("Raw_24x7", sig_raw, s_raw, "G0_24x7", None),
            ("M5a_24x7", sig_m5a, s_m5a, "G0_24x7", None),
            ("M5a_NoSatSun", sig_m5a, s_m5a, "G1_NoSatSun", None),
            ("M5a_USSessionGuard", sig_m5a, s_m5a, "G2_USSessionGuard", None),
        ]
        if sym in TRADFI_LOWVOL:
            sig_tight = bt.precompute_signals(tight_strats, s_m5a, warm_ms, common_end_ms)
            run_defs.append(("M5a_TightSL050_G2", sig_tight, s_m5a, "G2_USSessionGuard", 0.005))

        for r_name, smap, st_use, guard, msl in run_defs:
            m_full = bt.run_tradfi(
                label=f"{sym}_{r_name}", sig_map=smap, settings=st_use,
                start_ms=warm_ms, end_ms=common_end_ms, session_guard=guard, min_sl_override=msl,
            )
            m_is = bt.run_tradfi(
                label=f"{sym}_{r_name}_IS", sig_map=smap, settings=st_use,
                start_ms=sp[0], end_ms=sp[1], session_guard=guard, min_sl_override=msl,
            )
            m_oos = bt.run_tradfi(
                label=f"{sym}_{r_name}_OOS", sig_map=smap, settings=st_use,
                start_ms=sp[1], end_ms=sp[2], session_guard=guard, min_sl_override=msl,
            )
            res = summarize_metrics(m_full, yrs, floor_usd=80.0, is_m=m_is, oos_m=m_oos)
            res["symbol"] = sym
            res["variant"] = r_name
            res["valid_days"] = valid_days
            part_a_runs.append(res)

    ta_meta = Table(title="EXP-012 Part A1: TradFi Microstructure & Warmup Stats (Real Binance fapi)")
    for col in ("Symbol", "First 1h", "Valid 1d", "Days", "WkdRng%", "WkeRng%", "SL>=0.80%"):
        ta_meta.add_column(col, justify="left" if col in ("Symbol", "First 1h", "Valid 1d") else "right")
    for m in part_a_meta:
        ta_meta.add_row(
            m["symbol"], m["first_1h_utc"], m["first_valid_1d_utc"], str(m["valid_days"]),
            f"{m['weekday_avg_1h_range_pct']:.2f}%", f"{m['weekend_avg_1h_range_pct']:.2f}%", f"{m['trend_bars_pass_sl080_pct']:.1f}%",
        )
    console.print(ta_meta)

    ta = Table(title="EXP-012 Part A2: Single-Symbol TradFi Performance ($100, Risk 1.0%, Unhalted)")
    for col in ("Symbol", "Variant", "Days", "Tr", "Win%", "Net($)", "PF", "DD%", "LStr", "Fee+Fund", "IS/OOS PF"):
        ta.add_column(col, justify="left" if col in ("Symbol", "Variant") else "right")
    for r in part_a_runs:
        ta.add_row(
            r["symbol"], r["variant"], str(r["valid_days"]), str(r["trades"]), f"{r['win_rate_pct']:.1f}%",
            f"{r['net_pnl_usd']:+.2f}", f"{r['profit_factor']:.2f}", f"{r['max_dd_pct']:.1f}%",
            str(r["losing_streak"]), f"{r['fee_usd']+r['funding_usd']:.2f}", f"{r['is_pf']:.2f}/{r['oos_pf']:.2f}",
        )
    console.print(ta)

    # =========================================================================
    # PART B: Pure TradFi Top-K Baskets vs Crypto (Sync 2026-06-01 -> 2027-01-01)
    # =========================================================================
    console.print("\n[bold cyan]=== PART B: Pure TradFi Top-K Baskets vs Crypto (Sync 2026-06-01 -> 2027-01-01) ===[/bold cyan]")

    def _gate(base: Sequence[BaseStrategy], masks: Dict[str, pd.Series]) -> List[BaseStrategy]:
        return [GatedStrategyWrapper(st, allowed_masks=masks, require_1d_slope=True) for st in base]

    ds_u3 = {s: crypto_ds[s] for s in CRYPTO_U3}
    ds_u8 = {s: crypto_ds[s] for s in CRYPTO_U8}
    ds_tf6 = {s: tradfi_ds[s] for s in TRADFI_CORE6}
    ds_tf9 = {s: tradfi_ds[s] for s in TRADFI_9_WARM}

    m_u8_k2 = build_topk_and_macro_masks(ds_u8, top_k=2, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    m_u8_k3 = build_topk_and_macro_masks(ds_u8, top_k=3, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    m_tf6_std = build_topk_and_macro_masks(ds_tf6, top_k=2, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    m_tf6_sc = build_topk_and_macro_masks(ds_tf6, top_k=2, min_adx_1d=18.0, min_abs_spread_1d=0.006, require_1d_slope=True)
    m_tf9_std = build_topk_and_macro_masks(ds_tf9, top_k=2, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    m_tf9_sc = build_topk_and_macro_masks(ds_tf9, top_k=2, min_adx_1d=18.0, min_abs_spread_1d=0.006, require_1d_slope=True)

    months_sync = ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11", "2026-12"]

    def _run_basket(name: str, ds: Dict[str, pd.DataFrame], strats: Sequence[BaseStrategy], st: Settings, guard: str, s_ms: int, yrs: float) -> Tuple[Dict[str, Any], BacktestMetrics]:
        bt = TradFiFastBacktester(ds, meta_map)
        smap = bt.precompute_signals(strats, st, s_ms, common_end_ms)
        m = bt.run_tradfi(label=name, sig_map=smap, settings=st, start_ms=s_ms, end_ms=common_end_ms, session_guard=guard)
        return summarize_metrics(m, yrs, floor_usd=80.0), m

    part_b_defs = [
        ("Crypto_V0_Base3", ds_u3, raw_strats, s_raw, "G0_24x7"),
        ("Crypto_U8_NoADA_K2_M5a", ds_u8, _gate(m5a_strats, m_u8_k2), s_m5a, "G0_24x7"),
        ("TradFi_Core6_Naive_M5a_G0", ds_tf6, m5a_strats, s_m5a, "G0_24x7"),
        ("TradFi_Core6_K2_Std_G0", ds_tf6, _gate(m5a_strats, m_tf6_std), s_m5a, "G0_24x7"),
        ("TradFi_Core6_K2_Std_G1", ds_tf6, _gate(m5a_strats, m_tf6_std), s_m5a, "G1_NoSatSun"),
        ("TradFi_Core6_K2_Std_G2", ds_tf6, _gate(m5a_strats, m_tf6_std), s_m5a, "G2_USSessionGuard"),
        ("TradFi_Core6_K2_Scl_G0", ds_tf6, _gate(m5a_strats, m_tf6_sc), s_m5a, "G0_24x7"),
        ("TradFi_Core6_K2_Scl_G1", ds_tf6, _gate(m5a_strats, m_tf6_sc), s_m5a, "G1_NoSatSun"),
        ("TradFi_Core6_K2_Scl_G2", ds_tf6, _gate(m5a_strats, m_tf6_sc), s_m5a, "G2_USSessionGuard"),
        ("TradFi_All9_K2_Std_G2", ds_tf9, _gate(m5a_strats, m_tf9_std), s_m5a, "G2_USSessionGuard"),
        ("TradFi_All9_K2_Scl_G2", ds_tf9, _gate(m5a_strats, m_tf9_sc), s_m5a, "G2_USSessionGuard"),
    ]
    part_b_rows: List[Dict[str, Any]] = []
    part_b_metrics: Dict[str, BacktestMetrics] = {}
    for name, ds, sts, st_cfg, grd in part_b_defs:
        res, m = _run_basket(name, ds, sts, st_cfg, grd, sync_start_ms, sync_years)
        res["monthly_pnl"] = monthly_pnl_map(m.trades, months_sync)
        part_b_rows.append(res)
        part_b_metrics[name] = m

    tb = Table(title="EXP-012 Part B: Pure TradFi Top-K vs Crypto (Sync 2026-06-01 -> 2027-01-01, 0.59Y)")
    for col in ("Basket", "Tr", "Win%", "Net($)", "PF", "DD%", "LStr", "Fee+Fund", "Surv$80?"):
        tb.add_column(col, justify="left" if col == "Basket" else "right")
    for r in part_b_rows:
        tb.add_row(
            r["label"], str(r["trades"]), f"{r['win_rate_pct']:.1f}%", f"{r['net_pnl_usd']:+.2f}",
            f"{r['profit_factor']:.2f}", f"{r['max_dd_pct']:.1f}%", str(r["losing_streak"]),
            f"{r['fee_usd']+r['funding_usd']:.2f}", "NO" if r["floor_hit"] else "YES",
        )
    console.print(tb)

    # Pick best TradFi guard transparently among Core6_K2_Std_G0/G1/G2 (by Net/DD)
    guard_candidates = [
        (r["net_pnl_usd"] / max(r["max_dd_pct"], 1.0), r["label"].split("_")[-1])
        for r in part_b_rows if r["label"].startswith("TradFi_Core6_K2_Std_G")
    ]
    guard_candidates.sort(reverse=True)
    best_g_code = guard_candidates[0][1]
    best_guard = {"G0": "G0_24x7", "G1": "G1_NoSatSun", "G2": "G2_USSessionGuard"}[best_g_code]
    console.print(f"[bold yellow]Selected best TradFi session guard (Core6_K2_Std Net/DD): {best_guard}[/bold yellow]")

    # =========================================================================
    # PART C: Hybrid Crypto + TradFi Diversification (Sync 7mo & Full 2026)
    # =========================================================================
    console.print("\n[bold cyan]=== PART C: Hybrid Crypto + TradFi Portfolios (Sync 2026-06+ & Full 2026) ===[/bold cyan]")
    ds_u8_tf6 = {**ds_u8, **ds_tf6}
    ds_u3_tf6 = {**ds_u3, **ds_tf6}
    ds_comm3 = {s: tradfi_ds[s] for s in TRADFI_COMMOD3}
    ds_u8_comm3 = {**ds_u8, **ds_comm3}

    m_comb_k2 = build_topk_and_macro_masks(ds_u8_tf6, top_k=2, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    m_comb_k3 = build_topk_and_macro_masks(ds_u8_tf6, top_k=3, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    m_tf6_k1_std = build_topk_and_macro_masks(ds_tf6, top_k=1, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    m_u8_c3_k2 = build_topk_and_macro_masks(ds_u8_comm3, top_k=2, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    m_comm3_k1 = build_topk_and_macro_masks(ds_comm3, top_k=1, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    m_u3_all = {s: pd.Series(True, index=df.index) for s, df in ds_u3.items()}

    m_dual_u8_tf6 = {**m_u8_k2, **m_tf6_k1_std}
    m_dual_u3_tf6 = {**m_u3_all, **m_tf6_k1_std}
    m_dual_u8_comm3 = {**m_u8_k2, **m_comm3_k1}

    hybrid_defs = [
        ("Crypto_V0_Base3", ds_u3, raw_strats, s_raw, "G0_24x7"),
        ("Crypto_U8_NoADA_K2_M5a", ds_u8, _gate(m5a_strats, m_u8_k2), s_m5a, "G0_24x7"),
        ("Crypto_U8_NoADA_K3_M5a", ds_u8, _gate(m5a_strats, m_u8_k3), s_m5a, "G0_24x7"),
        ("H1_Combined_K2_G0", ds_u8_tf6, _gate(m5a_strats, m_comb_k2), s_m5a, "G0_24x7"),
        (f"H1_Combined_K2_{best_g_code}", ds_u8_tf6, _gate(m5a_strats, m_comb_k2), s_m5a, best_guard),
        (f"H2_Combined_K3_{best_g_code}", ds_u8_tf6, _gate(m5a_strats, m_comb_k3), s_m5a, best_guard),
        ("H3_Dual_K2C_K1TF_G0", ds_u8_tf6, _gate(m5a_strats, m_dual_u8_tf6), s_m5a, "G0_24x7"),
        (f"H3_Dual_K2C_K1TF_{best_g_code}", ds_u8_tf6, _gate(m5a_strats, m_dual_u8_tf6), s_m5a, best_guard),
        (f"H4_Base3_K1TF_{best_g_code}", ds_u3_tf6, _gate(m5a_strats, m_dual_u3_tf6), s_m5a, best_guard),
        (f"H5_U8+Comm3_PoolK2_{best_g_code}", ds_u8_comm3, _gate(m5a_strats, m_u8_c3_k2), s_m5a, best_guard),
        (f"H5b_Dual_K2C_K1Comm_{best_g_code}", ds_u8_comm3, _gate(m5a_strats, m_dual_u8_comm3), s_m5a, best_guard),
    ]
    # Deduplicate if best_g_code == "G0"
    seen_h = set()
    uniq_hybrids = []
    for h in hybrid_defs:
        if h[0] not in seen_h:
            seen_h.add(h[0])
            uniq_hybrids.append(h)

    part_c_sync: List[Dict[str, Any]] = []
    part_c_full26: List[Dict[str, Any]] = []
    h3_sync_m: Optional[BacktestMetrics] = None
    for name, ds, sts, st_cfg, grd in uniq_hybrids:
        r_s, m_s = _run_basket(name, ds, sts, st_cfg, grd, sync_start_ms, sync_years)
        r_s["monthly_pnl"] = monthly_pnl_map(m_s.trades, months_sync)
        part_c_sync.append(r_s)
        if name == f"H3_Dual_K2C_K1TF_{best_g_code}":
            h3_sync_m = m_s

        r_f, _ = _run_basket(f"{name}_2026", ds, sts, st_cfg, grd, full26_start_ms, full26_years)
        part_c_full26.append(r_f)

    tc = Table(title="EXP-012 Part C: Hybrid Crypto + TradFi (Sync 2026-06+ vs Full 2026 Staggered)")
    for col in ("Portfolio", "Sync Tr", "Sync($)", "PF", "DD%", "TradFi($)", "2026 Tr", "2026($)", "26 PF", "26 DD%"):
        tc.add_column(col, justify="left" if col == "Portfolio" else "right")
    for rs, rf in zip(part_c_sync, part_c_full26):
        tf_pnl = sum(v["net_pnl_usd"] for k, v in rs["per_symbol"].items() if k in TRADFI_SET)
        tc.add_row(
            rs["label"], str(rs["trades"]), f"{rs['net_pnl_usd']:+.2f}", f"{rs['profit_factor']:.2f}",
            f"{rs['max_dd_pct']:.1f}%", f"{tf_pnl:+.2f}",
            str(rf["trades"]), f"{rf['net_pnl_usd']:+.2f}", f"{rf['profit_factor']:.2f}", f"{rf['max_dd_pct']:.1f}%",
        )
    console.print(tc)

    # Monthly PnL comparison & Pearson correlation (2026-06..2026-12)
    c_u8_mo = monthly_pnl_map(part_b_metrics["Crypto_U8_NoADA_K2_M5a"].trades, months_sync)
    tf_key = f"TradFi_Core6_K2_Std_{best_g_code}"
    tf_mo = monthly_pnl_map(part_b_metrics[tf_key].trades, months_sync)
    h3_mo = monthly_pnl_map(h3_sync_m.trades, months_sync) if h3_sync_m is not None else {m: 0.0 for m in months_sync}
    corr_c_tf = pearson_corr([c_u8_mo[m] for m in months_sync], [tf_mo[m] for m in months_sync])

    tm = Table(title=f"EXP-012 Monthly PnL 2026-06..2026-12 (Crypto vs {tf_key} corr={corr_c_tf})")
    for col in ("Series", *months_sync, "Total"):
        tm.add_column(col, justify="left" if col == "Series" else "right")
    for lbl, mmap in [("Crypto_U8_K2_M5a", c_u8_mo), (tf_key, tf_mo), (f"H3_Dual_{best_g_code}", h3_mo)]:
        tm.add_row(lbl, *[f"{mmap[m]:+.2f}" for m in months_sync], f"{sum(mmap.values()):+.2f}")
    console.print(tm)

    payload: Dict[str, Any] = {
        "experiment": "EXP-012",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_sec": round(time.time() - t0, 1),
        "funding_assumption_note": "Used conservative crypto 0.01%/8h funding across all symbols; live TradFi 200-period avg_abs is lower (XAU/XAG/CL 4h 0.0020%-0.0045%, stocks 8h 0.0009%-0.0137%).",
        "sync_window_utc": {"start": "2026-06-01", "end": datetime.fromtimestamp(common_end_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d"), "years": round(sync_years, 3)},
        "full26_window_utc": {"start": "2026-01-01", "end": datetime.fromtimestamp(common_end_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d"), "years": round(full26_years, 3)},
        "selected_best_tradfi_guard": best_guard,
        "part_a_microstructure": part_a_meta,
        "part_a_single_symbols": part_a_runs,
        "part_b_pure_tradfi_vs_crypto": part_b_rows,
        "part_c_hybrid_sync_7m": part_c_sync,
        "part_c_hybrid_full_2026": part_c_full26,
        "monthly_comparison_2026_06_12": {
            "months": months_sync,
            "crypto_u8_k2_m5a": c_u8_mo,
            "tradfi_core6_best_guard": tf_mo,
            "h3_dual_best_guard": h3_mo,
            "pearson_corr_crypto_vs_tradfi": corr_c_tf,
        },
    }

    raw_out = REPO_ROOT / "lab" / "output" / "exp012_tradfi_study.json"
    raw_out.parent.mkdir(parents=True, exist_ok=True)
    raw_out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    git_out = REPO_ROOT / "lab" / "results" / "exp012_tradfi_summary.json"
    git_out.parent.mkdir(parents=True, exist_ok=True)
    git_out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    console.print(f"\n[bold green]Saved raw:[/bold green] {raw_out}")
    console.print(f"[bold green]Saved Git summary:[/bold green] {git_out} (elapsed {time.time() - t0:.1f}s)")


if __name__ == "__main__":
    main()
