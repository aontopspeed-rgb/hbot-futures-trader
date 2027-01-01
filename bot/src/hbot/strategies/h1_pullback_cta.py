from __future__ import annotations

from typing import Optional

import pandas as pd

from hbot.config import Settings
from hbot.models import EntryType, Regime, Side, Signal
from hbot.strategies.base import BaseStrategy


class H1PullbackCtaStrategy(BaseStrategy):
    """
    Round 3 Flagship CTA: 1d + 4h aligned macro trend, 1h pullback to EMA50 zone with bounce.
    Uses Maker Limit entry + 50% TP1 at 1.8R + 2.2x ATR Chandelier trailing stop for runners.
    """

    name = "h1_pullback_cta"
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

        pb = getattr(settings, "playbook", None)
        adx_min = float(pb.adx_min_4h) if pb is not None else 22.0
        sl_atr_mult = float(pb.pullback_sl_atr_mult) if pb is not None else 1.8
        tp1_rr = float(pb.pullback_tp1_rr) if pb is not None else 1.80

        if adx4h < adx_min:
            return None

        sl_dist = sl_atr_mult * atr_val
        sl_pct = sl_dist / close
        if sl_pct < 0.008 or sl_pct > 0.060:
            return None

        if (
            regime == Regime.TRENDING_UP
            and sp1d > 0.005
            and sp4h > 0.003
            and low <= ema50 * 1.003
            and close > ema21
            and close > open_
            and 38.0 <= rsi14 <= 56.0
        ):
            entry = close - 0.08 * atr_val
            return Signal(
                symbol=symbol,
                side=Side.LONG,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.MAKER_LIMIT,
                entry_price=entry,
                stop_loss=entry - sl_dist,
                tp1_price=entry + tp1_rr * sl_dist,
                tp2_price=entry + 8.00 * sl_dist,
                score=min(100.0, 55.0 + adx4h * 0.7 + abs(sp1d) * 500.0),
                reason="1d+4h macro uptrend; 1h EMA50 pullback bounce (CTA)",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=2,
                context={
                    "rsi14": round(rsi14, 1),
                    "adx4h": round(adx4h, 1),
                    "spread_4h_pct": round(sp4h * 100, 3),
                    "spread_1d_pct": round(sp1d * 100, 3),
                },
            )

        if (
            regime == Regime.TRENDING_DOWN
            and sp1d < -0.005
            and sp4h < -0.003
            and high >= ema50 * 0.997
            and close < ema21
            and close < open_
            and 44.0 <= rsi14 <= 62.0
        ):
            entry = close + 0.08 * atr_val
            return Signal(
                symbol=symbol,
                side=Side.SHORT,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.MAKER_LIMIT,
                entry_price=entry,
                stop_loss=entry + sl_dist,
                tp1_price=entry - tp1_rr * sl_dist,
                tp2_price=entry - 8.00 * sl_dist,
                score=min(100.0, 55.0 + adx4h * 0.7 + abs(sp1d) * 500.0),
                reason="1d+4h macro downtrend; 1h EMA50 relief rally rejected (CTA)",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=2,
                context={
                    "rsi14": round(rsi14, 1),
                    "adx4h": round(adx4h, 1),
                    "spread_4h_pct": round(sp4h * 100, 3),
                    "spread_1d_pct": round(sp1d * 100, 3),
                },
            )

        return None
