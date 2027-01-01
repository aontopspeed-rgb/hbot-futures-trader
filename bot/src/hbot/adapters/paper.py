from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

from hbot.adapters.base import ExchangeAdapter
from hbot.config import Settings
from hbot.data.hyperliquid_data import HyperliquidPublicData
from hbot.models import (
    AIMode,
    AssetMeta,
    EntryType,
    Position,
    PositionSizePlan,
    Side,
    Signal,
)


class PaperAdapter(ExchangeAdapter):
    """Local paper trading adapter backed by live Hyperliquid public prices & exact fee math."""

    def __init__(self, settings: Settings, public_data: HyperliquidPublicData):
        self.settings = settings
        self.public_data = public_data
        self.equity = settings.initial_capital
        self._meta_cache: Dict[str, AssetMeta] = {}

    def get_meta(self) -> Dict[str, AssetMeta]:
        if not self._meta_cache:
            self._meta_cache = self.public_data.fetch_meta()
        return self._meta_cache

    def get_equity(self) -> float:
        return self.equity

    def set_isolated_leverage(self, symbol: str, leverage: int) -> None:
        # Simulated in local state
        return None

    def open_position(
        self,
        signal: Signal,
        plan: PositionSizePlan,
        ai_mode: str,
        current_market_price: float,
    ) -> Optional[Position]:
        now = datetime.now(timezone.utc)
        maker_fee, taker_fee, slip_bps = self.settings.effective_fee_profile()
        slip = slip_bps / 10_000.0
        if signal.entry_type == EntryType.MAKER_LIMIT:
            fill_price = signal.entry_price
            fee_rate = maker_fee
        else:
            fill_price = (
                current_market_price * (1.0 + slip)
                if signal.side == Side.LONG
                else current_market_price * (1.0 - slip)
            )
            fee_rate = taker_fee

        entry_fee = plan.qty_total * fill_price * fee_rate
        return Position(
            symbol=signal.symbol,
            side=signal.side,
            strategy=signal.strategy,
            ai_mode=AIMode(ai_mode),
            regime=signal.regime,
            entry_type=signal.entry_type,
            entry_price=fill_price,
            qty_initial=plan.qty_total,
            qty_remaining=plan.qty_total,
            notional_usd=plan.qty_total * fill_price,
            margin_usd=(plan.qty_total * fill_price) / plan.leverage,
            leverage=plan.leverage,
            stop_loss=signal.stop_loss,
            tp1_price=signal.tp1_price,
            tp2_price=signal.tp2_price,
            opened_at=now,
            time_stop_at=now + timedelta(minutes=self.settings.time_stop_minutes),
            fees_paid_usd=entry_fee,
            current_price=current_market_price,
        )

    def place_protective_orders(self, position: Position, asset_meta: AssetMeta) -> None:
        return None

    def move_stop_loss(self, position: Position, new_sl: float, asset_meta: AssetMeta) -> None:
        position.stop_loss = new_sl
        position.be_moved = True

    def close_position_market(self, position: Position, price: float, reason: str) -> float:
        _maker_fee, taker_fee, slip_bps = self.settings.effective_fee_profile()
        slip = slip_bps / 10_000.0
        if position.side == Side.LONG:
            fill = price * (1.0 - slip)
            gross = (fill - position.entry_price) * position.qty_remaining
        else:
            fill = price * (1.0 + slip)
            gross = (position.entry_price - fill) * position.qty_remaining

        exit_fee = position.qty_remaining * fill * taker_fee
        position.realized_gross_pnl += gross
        position.fees_paid_usd += exit_fee
        position.exit_weighted_sum += fill * position.qty_remaining
        position.exit_qty_sum += position.qty_remaining
        position.qty_remaining = 0.0
        net = position.realized_gross_pnl - position.fees_paid_usd - position.funding_paid_usd
        self.equity += net
        return fill

    def apply_partial_tp1(self, position: Position, price: float, qty: float) -> None:
        qty = min(qty, position.qty_remaining)
        if position.side == Side.LONG:
            gross = (price - position.entry_price) * qty
        else:
            gross = (position.entry_price - price) * qty
        maker_fee, _taker_fee, _slip_bps = self.settings.effective_fee_profile()
        fee = qty * price * maker_fee
        position.realized_gross_pnl += gross
        position.fees_paid_usd += fee
        position.exit_weighted_sum += price * qty
        position.exit_qty_sum += qty
        position.qty_remaining -= qty
        position.tp1_filled = True

    def cancel_all_orders(self, symbol: str) -> None:
        return None
