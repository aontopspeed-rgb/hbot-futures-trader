from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Optional, Sequence

import pandas as pd

from hbot.config import Settings
from hbot.models import Regime, Signal


class BaseStrategy(ABC):
    name: str
    allowed_regimes: Sequence[Regime]

    @abstractmethod
    def generate_signal(
        self,
        df: pd.DataFrame,
        idx: int,
        symbol: str,
        regime: Regime,
        settings: Settings,
    ) -> Optional[Signal]:
        """Inspect closed candle at `idx` (no future rows) and return a Signal or None."""
