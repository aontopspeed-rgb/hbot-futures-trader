from __future__ import annotations

from typing import Optional

import pandas as pd

from hbot.config import Settings
from hbot.models import EntryType, Regime, Side, Signal
from hbot.strategies.base import BaseStrategy


class H1Donchian48Strategy(BaseStrategy):
    """
    Round 3 Momentum CTA: 1d + 4h aligned macro trend, 1h 48-bar (2-day) Donchian breakout.
    Honest Taker entry + 40% TP1 at 1.8R + 2.5x ATR Chandelier trailing stop for runners.
    """

    name = "h1_donchian_48"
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
            or pd.isna(row.get("prev_high_48"))
            or pd.isna(row.get("atr14"))
            or float(row["atr14"]) <= 0
        ):
            return None

        close = float(row["close"])
        open_ = float(row["open"])
        atr_val = float(row["atr14"])
        sp1d = float(row["trend_spread_1d"])
        sp4h = float(row["trend_spread_4h"])
        vol_ratio = float(row["vol_ratio"]) if not pd.isna(row.get("vol_ratio")) else 0.0

        if vol_ratio < 1.20:
            return None

        pb = getattr(settings, "playbook", None)
        donch_cfg = float(getattr(settings, "donchian_min_adx_4h", 22.0) or 0.0)
        adx_min = float(pb.adx_min_4h) if (pb is not None and donch_cfg > 0.0) else donch_cfg
        if adx_min > 0.0:
            adx4h_raw = row.get("adx14_4h")
            if pd.isna(adx4h_raw) or float(adx4h_raw) < adx_min:
                return None

        sl_atr_mult = float(pb.donchian_sl_atr_mult) if pb is not None else 2.2
        tp1_rr = float(pb.donchian_tp1_rr) if pb is not None else 1.80

        sl_dist = sl_atr_mult * atr_val
        sl_pct = sl_dist / close
        if sl_pct < 0.008 or sl_pct > 0.060:
            return None

        if (
            regime == Regime.TRENDING_UP
            and sp1d > 0.005
            and sp4h > 0.003
            and close > float(row["prev_high_48"])
            and close > open_
        ):
            return Signal(
                symbol=symbol,
                side=Side.LONG,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.TAKER_MARKET,
                entry_price=close,
                stop_loss=close - sl_dist,
                tp1_price=close + tp1_rr * sl_dist,
                tp2_price=close + 8.00 * sl_dist,
                score=min(100.0, 52.0 + vol_ratio * 12.0 + abs(sp1d) * 400.0),
                reason="1d+4h macro uptrend; 48h Donchian breakout with volume",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=1,
                context={
                    "vol_ratio": round(vol_ratio, 2),
                    "spread_4h_pct": round(sp4h * 100, 3),
                    "spread_1d_pct": round(sp1d * 100, 3),
                },
            )

        if (
            regime == Regime.TRENDING_DOWN
            and sp1d < -0.005
            and sp4h < -0.003
            and close < float(row["prev_low_48"])
            and close < open_
        ):
            return Signal(
                symbol=symbol,
                side=Side.SHORT,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.TAKER_MARKET,
                entry_price=close,
                stop_loss=close + sl_dist,
                tp1_price=close - tp1_rr * sl_dist,
                tp2_price=close - 8.00 * sl_dist,
                score=min(100.0, 52.0 + vol_ratio * 12.0 + abs(sp1d) * 400.0),
                reason="1d+4h macro downtrend; 48h Donchian breakdown with volume",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=1,
                context={
                    "vol_ratio": round(vol_ratio, 2),
                    "spread_4h_pct": round(sp4h * 100, 3),
                    "spread_1d_pct": round(sp1d * 100, 3),
                },
            )

        return None
