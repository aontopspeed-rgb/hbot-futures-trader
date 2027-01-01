from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

import pandas as pd

from hbot.config import Settings
from hbot.models import EntryType, ShadowEval, Side, Signal


@dataclass
class PendingShadow:
    ai_decision_id: int | None
    signal: Signal
    notional_usd: float
    qty: float
    source: str = "AI_REJECT"


class ShadowTracker:
    """Evaluates rejected/demoted signals against subsequent bars using realistic fills, fees, slippage, and ATR trail."""

    def __init__(self, settings: Settings, horizon_bars: Optional[int] = None):
        self.settings = settings
        self.horizon_bars = (
            horizon_bars
            if horizon_bars is not None
            else (24 if settings.timeframe == "1h" else 12)
        )
        self.pending: List[PendingShadow] = []

    def enqueue(
        self,
        ai_decision_id: int | None,
        signal: Signal,
        notional_usd: Optional[float] = None,
        source: str = "AI_REJECT",
    ) -> None:
        key = (source, signal.strategy, signal.symbol, signal.timestamp_ms)
        if any(
            (p.source, p.signal.strategy, p.signal.symbol, p.signal.timestamp_ms) == key
            for p in self.pending
        ):
            return
        if notional_usd is None:
            sl_pct = max(signal.sl_distance_pct, 1e-4)
            raw_ntl = (self.settings.initial_capital * self.settings.risk_per_trade_pct) / sl_pct
            notional_usd = min(
                raw_ntl,
                self.settings.max_notional_usd,
                self.settings.initial_capital * self.settings.leverage * 0.65,
            )
        qty = notional_usd / signal.entry_price
        self.pending.append(
            PendingShadow(
                ai_decision_id=ai_decision_id,
                signal=signal,
                notional_usd=notional_usd,
                qty=qty,
                source=source,
            )
        )

    def evaluate_due(self, candles_by_symbol: Dict[str, pd.DataFrame]) -> List[ShadowEval]:
        """Resolves pending shadow trades once `horizon_bars` have elapsed after the signal bar."""
        completed: List[ShadowEval] = []
        still_pending: List[PendingShadow] = []

        for item in self.pending:
            df = candles_by_symbol.get(item.signal.symbol)
            if df is None or df.empty:
                still_pending.append(item)
                continue

            future = df[df["open_time_ms"] > item.signal.timestamp_ms].sort_values("open_time_ms")
            if len(future) < self.horizon_bars:
                still_pending.append(item)
                continue

            window = future.iloc[: self.horizon_bars]
            exit_px, reason, net_pnl = self._simulate_shadow(item, window)
            if reason == "UNFILLED":
                continue
            completed.append(
                ShadowEval(
                    ai_decision_id=item.ai_decision_id,
                    symbol=item.signal.symbol,
                    side=item.signal.side,
                    strategy=item.signal.strategy,
                    entry_price=item.signal.entry_price,
                    stop_loss=item.signal.stop_loss,
                    tp1_price=item.signal.tp1_price,
                    tp2_price=item.signal.tp2_price,
                    hypothetical_exit_price=exit_px,
                    hypothetical_exit_reason=reason,
                    hypothetical_net_pnl=net_pnl,
                    ai_was_right=net_pnl < 0,
                    source=item.source,
                )
            )

        self.pending = still_pending
        return completed

    def _simulate_shadow(self, item: PendingShadow, window: pd.DataFrame):
        sig = item.signal
        maker_fee, taker_fee, slip_bps = self.settings.effective_fee_profile()
        slip = slip_bps / 10_000.0

        if sig.entry_type == EntryType.MAKER_LIMIT:
            fill_pos: Optional[int] = None
            ttl = max(1, sig.ttl_bars)
            for idx_pos in range(min(ttl, len(window))):
                bar = window.iloc[idx_pos]
                high = float(bar["high"])
                low = float(bar["low"])
                touched = (
                    (sig.side == Side.LONG and low <= sig.entry_price)
                    or (sig.side == Side.SHORT and high >= sig.entry_price)
                )
                if touched:
                    fill_pos = idx_pos
                    break
            if fill_pos is None:
                return sig.entry_price, "UNFILLED", 0.0
            entry_px = sig.entry_price
            fees = item.qty * entry_px * maker_fee
            sim_window = window.iloc[fill_pos:]
        else:
            entry_px = (
                sig.entry_price * (1.0 + slip)
                if sig.side == Side.LONG
                else sig.entry_price * (1.0 - slip)
            )
            fees = item.qty * entry_px * taker_fee
            sim_window = window

        qty_rem = item.qty
        qty_tp1 = item.qty * self.settings.tp1_close_ratio
        sl = sig.stop_loss
        tp1_hit = False
        gross = 0.0
        trail_mult = self.settings.runner_trail_atr_mult
        last_close = float(sim_window.iloc[-1]["close"])

        for _, bar in sim_window.iterrows():
            high = float(bar["high"])
            low = float(bar["low"])
            last_close = float(bar["close"])
            atr_val = float(bar["atr14"]) if "atr14" in bar.index and not pd.isna(bar["atr14"]) else 0.0
            if sig.side == Side.LONG:
                if low <= sl:
                    exit_px = sl * (1.0 - slip)
                    gross += (exit_px - entry_px) * qty_rem
                    fees += qty_rem * exit_px * taker_fee
                    return exit_px, ("BE_STOP" if tp1_hit else "SL"), gross - fees
                if not tp1_hit and high >= sig.tp1_price:
                    fill_tp1 = min(qty_tp1, qty_rem)
                    gross += (sig.tp1_price - entry_px) * fill_tp1
                    fees += fill_tp1 * sig.tp1_price * maker_fee
                    qty_rem = max(0.0, qty_rem - fill_tp1)
                    tp1_hit = True
                    sl = entry_px * (1.0 + self.settings.be_fee_buffer_pct)
                    if qty_rem <= 1e-12:
                        return sig.tp1_price, "TP1_FULL", gross - fees
                if tp1_hit and high >= sig.tp2_price:
                    gross += (sig.tp2_price - entry_px) * qty_rem
                    fees += qty_rem * sig.tp2_price * maker_fee
                    return sig.tp2_price, "TP2", gross - fees
                if tp1_hit and trail_mult > 0 and atr_val > 0:
                    sl = max(sl, high - trail_mult * atr_val)
            else:
                if high >= sl:
                    exit_px = sl * (1.0 + slip)
                    gross += (entry_px - exit_px) * qty_rem
                    fees += qty_rem * exit_px * taker_fee
                    return exit_px, ("BE_STOP" if tp1_hit else "SL"), gross - fees
                if not tp1_hit and low <= sig.tp1_price:
                    fill_tp1 = min(qty_tp1, qty_rem)
                    gross += (entry_px - sig.tp1_price) * fill_tp1
                    fees += fill_tp1 * sig.tp1_price * maker_fee
                    qty_rem = max(0.0, qty_rem - fill_tp1)
                    tp1_hit = True
                    sl = entry_px * (1.0 - self.settings.be_fee_buffer_pct)
                    if qty_rem <= 1e-12:
                        return sig.tp1_price, "TP1_FULL", gross - fees
                if tp1_hit and low <= sig.tp2_price:
                    gross += (entry_px - sig.tp2_price) * qty_rem
                    fees += qty_rem * sig.tp2_price * maker_fee
                    return sig.tp2_price, "TP2", gross - fees
                if tp1_hit and trail_mult > 0 and atr_val > 0:
                    sl = min(sl, low + trail_mult * atr_val)

        if sig.side == Side.LONG:
            exit_px = last_close * (1.0 - slip)
            gross += (exit_px - entry_px) * qty_rem
        else:
            exit_px = last_close * (1.0 + slip)
            gross += (entry_px - exit_px) * qty_rem
        fees += qty_rem * exit_px * taker_fee
        return exit_px, "TIME_STOP", gross - fees
