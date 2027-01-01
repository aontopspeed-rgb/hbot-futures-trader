from __future__ import annotations

from typing import Optional

import pandas as pd

from hbot.config import Settings
from hbot.models import EntryType, Regime, Side, Signal
from hbot.strategies.base import BaseStrategy


class VwapEmaPullbackStrategy(BaseStrategy):
    """Trend-following pullback to VWAP/EMA zone on 5m with 15m trend alignment (Maker Limit)."""

    name = "vwap_pullback"
    allowed_regimes = (Regime.TRENDING_UP, Regime.TRENDING_DOWN)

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
        prev = df.iloc[idx - 1]
        if pd.isna(row["ema21_15m"]) or pd.isna(row["atr14"]) or row["atr14"] <= 0:
            return None

        close = float(row["close"])
        open_ = float(row["open"])
        high = float(row["high"])
        low = float(row["low"])
        atr_val = float(row["atr14"])
        atr_pct = atr_val / close
        ema9 = float(row["ema9"])
        ema21 = float(row["ema21"])
        vwap = float(row["vwap"])
        rsi14 = float(row["rsi14"])
        adx15 = float(row["adx14_15m"])
        vol_ratio = float(row["vol_ratio"]) if not pd.isna(row["vol_ratio"]) else 1.0

        if adx15 < 16.0:
            return None

        min_sl = settings.min_sl_pct_for(symbol)
        trend_up = regime == Regime.TRENDING_UP and float(row["ema21_15m"]) > float(row["ema50_15m"])
        trend_down = regime == Regime.TRENDING_DOWN and float(row["ema21_15m"]) < float(row["ema50_15m"])

        if trend_up and ema9 >= ema21 and close > vwap * 0.9985:
            touched_zone = (low <= ema21 * 1.0012 or low <= vwap * 1.0015 or float(prev["low"]) <= float(prev["ema21"]) * 1.001)
            bullish_reject = close > open_ and close >= ema9 and (float(row["lower_wick_ratio"]) >= 0.25 or float(row["body_ratio"]) >= 0.45)
            if touched_zone and bullish_reject and 42.0 <= rsi14 <= 66.0:
                entry = close - 0.15 * atr_val
                sl_pct = max(min_sl, 1.35 * atr_pct)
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
                    tp2_price=entry + 2.10 * sl_dist,
                    score=min(100.0, 50.0 + adx15 * 0.8 + vol_ratio * 8.0),
                    reason="15m uptrend pullback to EMA/VWAP with bullish bounce",
                    timestamp_ms=int(row["close_time_ms"]),
                    ttl_bars=2,
                    context={
                        "rsi14": round(rsi14, 1),
                        "adx15m": round(adx15, 1),
                        "atr_pct": round(atr_pct * 100, 3),
                        "vol_ratio": round(vol_ratio, 2),
                        "dist_vwap_pct": round((close - vwap) / vwap * 100, 3),
                    },
                )

        if trend_down and ema9 <= ema21 and close < vwap * 1.0015:
            touched_zone = (high >= ema21 * 0.9988 or high >= vwap * 0.9985 or float(prev["high"]) >= float(prev["ema21"]) * 0.999)
            bearish_reject = close < open_ and close <= ema9 and (float(row["upper_wick_ratio"]) >= 0.25 or float(row["body_ratio"]) >= 0.45)
            if touched_zone and bearish_reject and 34.0 <= rsi14 <= 58.0:
                entry = close + 0.15 * atr_val
                sl_pct = max(min_sl, 1.35 * atr_pct)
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
                    tp2_price=entry - 2.10 * sl_dist,
                    score=min(100.0, 50.0 + adx15 * 0.8 + vol_ratio * 8.0),
                    reason="15m downtrend rally into EMA/VWAP with bearish rejection",
                    timestamp_ms=int(row["close_time_ms"]),
                    ttl_bars=2,
                    context={
                        "rsi14": round(rsi14, 1),
                        "adx15m": round(adx15, 1),
                        "atr_pct": round(atr_pct * 100, 3),
                        "vol_ratio": round(vol_ratio, 2),
                        "dist_vwap_pct": round((close - vwap) / vwap * 100, 3),
                    },
                )

        return None
