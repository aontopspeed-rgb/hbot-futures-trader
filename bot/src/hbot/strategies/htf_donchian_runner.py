from __future__ import annotations

from typing import Optional

import pandas as pd

from hbot.config import Settings
from hbot.models import EntryType, Regime, Side, Signal
from hbot.strategies.base import BaseStrategy


class HtfDonchianRunnerStrategy(BaseStrategy):
    """
    Round 2 Momentum Breakout: 1h + 4h strong trend with 15m 16-bar Donchian breakout + volume surge.
    Honest Taker entry paired with larger 1.6R / 3.5R targets + ATR runner trail.
    """

    name = "htf_donchian_runner"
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
            or pd.isna(row.get("prev_high_16"))
            or pd.isna(row.get("atr14"))
            or float(row["atr14"]) <= 0
        ):
            return None

        close = float(row["close"])
        open_ = float(row["open"])
        atr_val = float(row["atr14"])
        atr_pct = atr_val / close
        sp1h = float(row["trend_spread_1h"])
        sp4h = float(row["trend_spread_4h"])
        adx1h = float(row["adx14_1h"])
        vol_ratio = float(row["vol_ratio"]) if not pd.isna(row.get("vol_ratio")) else 0.0

        if adx1h < 24.0 or vol_ratio < 1.50:
            return None

        sl_pct = max(0.0070, min(0.0160, 1.60 * atr_pct))
        if sl_pct > settings.max_sl_pct:
            return None

        if (
            regime == Regime.TRENDING_UP
            and sp1h > 0.0030
            and sp4h > 0.0020
            and close > float(row["prev_high_16"])
            and close > open_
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
                tp1_price=entry + 1.60 * sl_dist,
                tp2_price=entry + 3.50 * sl_dist,
                score=min(100.0, 52.0 + adx1h * 0.6 + vol_ratio * 10.0),
                reason="1h+4h uptrend; 15m 16-bar breakout with volume surge",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=1,
                context={
                    "adx1h": round(adx1h, 1),
                    "vol_ratio": round(vol_ratio, 2),
                    "spread_1h_pct": round(sp1h * 100, 3),
                    "spread_4h_pct": round(sp4h * 100, 3),
                    "atr_pct": round(atr_pct * 100, 3),
                },
            )

        if (
            regime == Regime.TRENDING_DOWN
            and sp1h < -0.0030
            and sp4h < -0.0020
            and close < float(row["prev_low_16"])
            and close < open_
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
                tp1_price=entry - 1.60 * sl_dist,
                tp2_price=entry - 3.50 * sl_dist,
                score=min(100.0, 52.0 + adx1h * 0.6 + vol_ratio * 10.0),
                reason="1h+4h downtrend; 15m 16-bar breakdown with volume surge",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=1,
                context={
                    "adx1h": round(adx1h, 1),
                    "vol_ratio": round(vol_ratio, 2),
                    "spread_1h_pct": round(sp1h * 100, 3),
                    "spread_4h_pct": round(sp4h * 100, 3),
                    "atr_pct": round(atr_pct * 100, 3),
                },
            )

        return None
