from __future__ import annotations

from typing import Optional

import pandas as pd

from hbot.config import Settings
from hbot.models import EntryType, Regime, Side, Signal
from hbot.strategies.base import BaseStrategy


class MicroBreakoutStrategy(BaseStrategy):
    """Bollinger Squeeze + 12-bar breakout with volume expansion aligned with 15m trend."""

    name = "micro_breakout"
    allowed_regimes = (Regime.TRENDING_UP, Regime.TRENDING_DOWN)

    def generate_signal(
        self,
        df: pd.DataFrame,
        idx: int,
        symbol: str,
        regime: Regime,
        settings: Settings,
    ) -> Optional[Signal]:
        if idx < 65 or regime not in self.allowed_regimes:
            return None

        row = df.iloc[idx]
        prev = df.iloc[idx - 1]
        if pd.isna(row["ema21_15m"]) or pd.isna(row["prev_high_12"]) or pd.isna(row["bb_width_rank"]):
            return None

        close = float(row["close"])
        atr_val = float(row["atr14"])
        atr_pct = atr_val / close
        vol_ratio = float(row["vol_ratio"]) if not pd.isna(row["vol_ratio"]) else 0.0
        body_ratio = float(row["body_ratio"]) if not pd.isna(row["body_ratio"]) else 0.0
        # Recent compression on prior bar before expansion breakout
        was_squeezed = float(prev["bb_width_rank"]) <= 0.45 or float(row["bb_width_rank"]) <= 0.45
        if not was_squeezed or vol_ratio < 1.50 or body_ratio < 0.50:
            return None

        min_sl = settings.min_sl_pct_for(symbol)
        sl_pct = max(min_sl, 1.45 * atr_pct)
        if sl_pct > settings.max_sl_pct:
            return None

        if (
            regime == Regime.TRENDING_UP
            and float(row["ema21_15m"]) > float(row["ema50_15m"])
            and close > float(row["prev_high_12"])
            and close > float(row["bb_upper"])
            and close > float(row["open"])
        ):
            entry = close
            sl_dist = entry * sl_pct
            return Signal(
                symbol=symbol,
                side=Side.LONG,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.TAKER_MARKET,
                entry_price=entry,
                stop_loss=entry - sl_dist,
                tp1_price=entry + 1.25 * sl_dist,
                tp2_price=entry + 2.40 * sl_dist,
                score=min(100.0, 52.0 + vol_ratio * 12.0 + body_ratio * 15.0),
                reason="BB squeeze upward breakout with volume surge",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=1,
                context={
                    "bb_width_rank": round(float(prev["bb_width_rank"]), 2),
                    "vol_ratio": round(vol_ratio, 2),
                    "body_ratio": round(body_ratio, 2),
                    "atr_pct": round(atr_pct * 100, 3),
                },
            )

        if (
            regime == Regime.TRENDING_DOWN
            and float(row["ema21_15m"]) < float(row["ema50_15m"])
            and close < float(row["prev_low_12"])
            and close < float(row["bb_lower"])
            and close < float(row["open"])
        ):
            entry = close
            sl_dist = entry * sl_pct
            return Signal(
                symbol=symbol,
                side=Side.SHORT,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.TAKER_MARKET,
                entry_price=entry,
                stop_loss=entry + sl_dist,
                tp1_price=entry - 1.25 * sl_dist,
                tp2_price=entry - 2.40 * sl_dist,
                score=min(100.0, 52.0 + vol_ratio * 12.0 + body_ratio * 15.0),
                reason="BB squeeze downward breakdown with volume surge",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=1,
                context={
                    "bb_width_rank": round(float(prev["bb_width_rank"]), 2),
                    "vol_ratio": round(vol_ratio, 2),
                    "body_ratio": round(body_ratio, 2),
                    "atr_pct": round(atr_pct * 100, 3),
                },
            )

        return None
