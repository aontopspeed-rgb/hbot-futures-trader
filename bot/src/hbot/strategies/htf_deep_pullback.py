from __future__ import annotations

from typing import Optional

import pandas as pd

from hbot.config import Settings
from hbot.models import EntryType, Regime, Side, Signal
from hbot.strategies.base import BaseStrategy


class HtfDeepPullbackStrategy(BaseStrategy):
    """
    Round 2 Flagship: Strict 1h + 4h aligned trend with deep 15m pullback to EMA50 zone.
    Uses Maker Limit entry to cut fees and Post-TP1 ATR trailing stop to capture runners.
    """

    name = "htf_deep_pullback"
    allowed_regimes = (Regime.TRENDING_UP, Regime.TRENDING_DOWN)

    def generate_signal(
        self,
        df: pd.DataFrame,
        idx: int,
        symbol: str,
        regime: Regime,
        settings: Settings,
    ) -> Optional[Signal]:
        if idx < 80 or regime not in self.allowed_regimes:
            return None

        row = df.iloc[idx]
        if (
            pd.isna(row.get("trend_spread_1h"))
            or pd.isna(row.get("trend_spread_4h"))
            or pd.isna(row.get("atr14"))
            or float(row["atr14"]) <= 0
        ):
            return None

        close = float(row["close"])
        open_ = float(row["open"])
        high = float(row["high"])
        low = float(row["low"])
        atr_val = float(row["atr14"])
        atr_pct = atr_val / close
        ema21 = float(row["ema21"])
        ema50 = float(row["ema50"])
        rsi14 = float(row["rsi14"])
        sp1h = float(row["trend_spread_1h"])
        sp4h = float(row["trend_spread_4h"])
        adx1h = float(row["adx14_1h"])

        if adx1h < 22.0:
            return None

        sl_pct = max(0.0070, min(0.0160, 1.60 * atr_pct))
        if sl_pct > settings.max_sl_pct:
            return None

        if (
            regime == Regime.TRENDING_UP
            and sp1h > 0.0025
            and sp4h > 0.0020
            and low <= ema50 * 1.002
            and close > ema21
            and close > open_
            and 38.0 <= rsi14 <= 56.0
        ):
            entry = close - 0.08 * atr_val
            sl_dist = entry * sl_pct
            return Signal(
                symbol=symbol,
                side=Side.LONG,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.MAKER_LIMIT,
                entry_price=entry,
                stop_loss=entry - sl_dist,
                tp1_price=entry + 1.50 * sl_dist,
                tp2_price=entry + 3.20 * sl_dist,
                score=min(100.0, 55.0 + adx1h * 0.7 + abs(sp4h) * 1500.0),
                reason="1h+4h uptrend aligned; 15m deep pullback into EMA50 with bounce",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=2,
                context={
                    "rsi14": round(rsi14, 1),
                    "adx1h": round(adx1h, 1),
                    "spread_1h_pct": round(sp1h * 100, 3),
                    "spread_4h_pct": round(sp4h * 100, 3),
                    "atr_pct": round(atr_pct * 100, 3),
                },
            )

        if (
            regime == Regime.TRENDING_DOWN
            and sp1h < -0.0025
            and sp4h < -0.0020
            and high >= ema50 * 0.998
            and close < ema21
            and close < open_
            and 44.0 <= rsi14 <= 62.0
        ):
            entry = close + 0.08 * atr_val
            sl_dist = entry * sl_pct
            return Signal(
                symbol=symbol,
                side=Side.SHORT,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.MAKER_LIMIT,
                entry_price=entry,
                stop_loss=entry + sl_dist,
                tp1_price=entry - 1.50 * sl_dist,
                tp2_price=entry - 3.20 * sl_dist,
                score=min(100.0, 55.0 + adx1h * 0.7 + abs(sp4h) * 1500.0),
                reason="1h+4h downtrend aligned; 15m relief bounce into EMA50 rejected",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=2,
                context={
                    "rsi14": round(rsi14, 1),
                    "adx1h": round(adx1h, 1),
                    "spread_1h_pct": round(sp1h * 100, 3),
                    "spread_4h_pct": round(sp4h * 100, 3),
                    "atr_pct": round(atr_pct * 100, 3),
                },
            )

        return None
