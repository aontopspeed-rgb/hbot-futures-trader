from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List

import pandas as pd

from hbot.config import Settings
from hbot.models import ShadowEval, Side, Signal


@dataclass
class PendingShadow:
    ai_decision_id: int | None
    signal: Signal
    notional_usd: float
    qty: float


class ShadowTracker:
    """Evaluates AI-rejected signals against real subsequent 5m candles (60m window) to audit AI value."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.pending: List[PendingShadow] = []

    def enqueue(self, ai_decision_id: int | None, signal: Signal, notional_usd: float = 200.0) -> None:
        qty = notional_usd / signal.entry_price
        self.pending.append(
            PendingShadow(
                ai_decision_id=ai_decision_id,
                signal=signal,
                notional_usd=notional_usd,
                qty=qty,
            )
        )

    def evaluate_due(self, candles_by_symbol: Dict[str, pd.DataFrame]) -> List[ShadowEval]:
        """Resolves pending shadow trades once at least 12 bars (60m) have elapsed after signal."""
        completed: List[ShadowEval] = []
        still_pending: List[PendingShadow] = []

        for item in self.pending:
            df = candles_by_symbol.get(item.signal.symbol)
            if df is None or df.empty:
                still_pending.append(item)
                continue

            future = df[df["open_time_ms"] > item.signal.timestamp_ms].sort_values("open_time_ms")
            if len(future) < 12:
                still_pending.append(item)
                continue

            window = future.iloc[:12]
            exit_px, reason, net_pnl = self._simulate_shadow(item, window)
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
                )
            )

        self.pending = still_pending
        return completed

    def _simulate_shadow(self, item: PendingShadow, window: pd.DataFrame):
        sig = item.signal
        qty_rem = item.qty
        qty_tp1 = item.qty * self.settings.tp1_close_ratio
        sl = sig.stop_loss
        tp1_hit = False
        gross = 0.0
        fees = item.qty * sig.entry_price * self.settings.maker_fee_rate
        last_close = float(window.iloc[-1]["close"])

        for _, bar in window.iterrows():
            high = float(bar["high"])
            low = float(bar["low"])
            last_close = float(bar["close"])
            if sig.side == Side.LONG:
                if low <= sl:
                    gross += (sl - sig.entry_price) * qty_rem
                    fees += qty_rem * sl * self.settings.taker_fee_rate
                    return sl, ("BE_STOP" if tp1_hit else "SL"), gross - fees
                if not tp1_hit and high >= sig.tp1_price:
                    gross += (sig.tp1_price - sig.entry_price) * qty_tp1
                    fees += qty_tp1 * sig.tp1_price * self.settings.maker_fee_rate
                    qty_rem -= qty_tp1
                    tp1_hit = True
                    sl = sig.entry_price * (1.0 + self.settings.be_fee_buffer_pct)
                if tp1_hit and high >= sig.tp2_price:
                    gross += (sig.tp2_price - sig.entry_price) * qty_rem
                    fees += qty_rem * sig.tp2_price * self.settings.maker_fee_rate
                    return sig.tp2_price, "TP2", gross - fees
            else:
                if high >= sl:
                    gross += (sig.entry_price - sl) * qty_rem
                    fees += qty_rem * sl * self.settings.taker_fee_rate
                    return sl, ("BE_STOP" if tp1_hit else "SL"), gross - fees
                if not tp1_hit and low <= sig.tp1_price:
                    gross += (sig.entry_price - sig.tp1_price) * qty_tp1
                    fees += qty_tp1 * sig.tp1_price * self.settings.maker_fee_rate
                    qty_rem -= qty_tp1
                    tp1_hit = True
                    sl = sig.entry_price * (1.0 - self.settings.be_fee_buffer_pct)
                if tp1_hit and low <= sig.tp2_price:
                    gross += (sig.entry_price - sig.tp2_price) * qty_rem
                    fees += qty_rem * sig.tp2_price * self.settings.maker_fee_rate
                    return sig.tp2_price, "TP2", gross - fees

        if sig.side == Side.LONG:
            gross += (last_close - sig.entry_price) * qty_rem
        else:
            gross += (sig.entry_price - last_close) * qty_rem
        fees += qty_rem * last_close * self.settings.taker_fee_rate
        return last_close, "TIME_STOP", gross - fees
