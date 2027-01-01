from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Dict, Optional

from hbot.models import AssetMeta, Position, PositionSizePlan, Side, Signal


class ExchangeAdapter(ABC):
    """Unified interface enabling seamless switching between Paper, Hyperliquid, and future venues."""

    @abstractmethod
    def get_meta(self) -> Dict[str, AssetMeta]:
        ...

    @abstractmethod
    def get_equity(self) -> float:
        ...

    @abstractmethod
    def set_isolated_leverage(self, symbol: str, leverage: int) -> None:
        ...

    @abstractmethod
    def open_position(
        self,
        signal: Signal,
        plan: PositionSizePlan,
        ai_mode: str,
        current_market_price: float,
    ) -> Optional[Position]:
        ...

    @abstractmethod
    def place_protective_orders(self, position: Position, asset_meta: AssetMeta) -> None:
        ...

    @abstractmethod
    def move_stop_loss(self, position: Position, new_sl: float, asset_meta: AssetMeta) -> None:
        ...

    @abstractmethod
    def close_position_market(self, position: Position, price: float, reason: str) -> float:
        """Closes remaining position size and returns net realized price."""
        ...

    @abstractmethod
    def cancel_all_orders(self, symbol: str) -> None:
        ...
