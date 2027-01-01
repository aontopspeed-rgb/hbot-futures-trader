from __future__ import annotations

from typing import Optional

import pandas as pd

from hbot.config import Settings
from hbot.models import EntryType, Regime, Side, Signal
from hbot.strategies.base import BaseStrategy


class LiquiditySweepStrategy(BaseStrategy):
    """Mean-reversion wick sweep of 20-bar range extremes in RANGING markets (Maker Limit)."""

    name = "liquidity_sweep"
    allowed_regimes = (Regime.RANGING,)

    def generate_signal(
        self,
        df: pd.DataFrame,
        idx: int,
        symbol: str,
        regime: Regime,
        settings: Settings,
    ) -> Optional[Signal]:
        if idx < 60 or regime not in self.allowed_regimes:
            return None

        row = df.iloc[idx]
        if pd.isna(row["prev_high_20"]) or pd.isna(row["prev_low_20"]) or pd.isna(row["atr14"]):
            return None

        close = float(row["close"])
        high = float(row["high"])
        low = float(row["low"])
        prev_high = float(row["prev_high_20"])
        prev_low = float(row["prev_low_20"])
        atr_val = float(row["atr14"])
        rsi14 = float(row["rsi14"])
        vol_ratio = float(row["vol_ratio"]) if not pd.isna(row["vol_ratio"]) else 1.0
        lower_wick = float(row["lower_wick_ratio"]) if not pd.isna(row["lower_wick_ratio"]) else 0.0
        upper_wick = float(row["upper_wick_ratio"]) if not pd.isna(row["upper_wick_ratio"]) else 0.0

        if vol_ratio < 1.20:
            return None

        min_sl = settings.min_sl_pct_for(symbol)

        # Bullish sweep: wick pierces below 20-bar low then closes back above it
        if low < prev_low and close > prev_low and lower_wick >= 0.42 and rsi14 <= 39.0:
            entry = close - 0.10 * atr_val
            raw_sl = low * (1.0 - 0.0005)
            sl_pct = max(min_sl, (entry - raw_sl) / entry)
            if sl_pct > settings.max_sl_pct:
                return None
            sl_dist = entry * sl_pct
            return Signal(
                symbol=symbol,
                side=Side.LONG,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.MAKER_LIMIT,
                entry_price=entry,
                stop_loss=entry - sl_dist,
                tp1_price=entry + 1.15 * sl_dist,
                tp2_price=entry + 2.00 * sl_dist,
                score=min(100.0, 50.0 + lower_wick * 35.0 + vol_ratio * 8.0),
                reason="Bullish liquidity sweep below 20-bar low with snap-back wick",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=2,
                context={
                    "rsi14": round(rsi14, 1),
                    "lower_wick": round(lower_wick, 2),
                    "vol_ratio": round(vol_ratio, 2),
                    "swept_level": round(prev_low, 4),
                },
            )

        # Bearish sweep: wick pierces above 20-bar high then closes back below it
        if high > prev_high and close < prev_high and upper_wick >= 0.42 and rsi14 >= 61.0:
            entry = close + 0.10 * atr_val
            raw_sl = high * (1.0 + 0.0005)
            sl_pct = max(min_sl, (raw_sl - entry) / entry)
            if sl_pct > settings.max_sl_pct:
                return None
            sl_dist = entry * sl_pct
            return Signal(
                symbol=symbol,
                side=Side.SHORT,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.MAKER_LIMIT,
                entry_price=entry,
                stop_loss=entry + sl_dist,
                tp1_price=entry - 1.15 * sl_dist,
                tp2_price=entry - 2.00 * sl_dist,
                score=min(100.0, 50.0 + upper_wick * 35.0 + vol_ratio * 8.0),
                reason="Bearish liquidity sweep above 20-bar high with snap-back wick",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=2,
                context={
                    "rsi14": round(rsi14, 1),
                    "upper_wick": round(upper_wick, 2),
                    "vol_ratio": round(vol_ratio, 2),
                    "swept_level": round(prev_high, 4),
                },
            )

        return None
