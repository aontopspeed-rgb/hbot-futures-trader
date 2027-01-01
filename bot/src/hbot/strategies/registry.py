from __future__ import annotations

from typing import Dict, List, Sequence

import pandas as pd

from hbot.models import Regime
from hbot.strategies.base import BaseStrategy
from hbot.strategies.h1_donchian_48 import H1Donchian48Strategy
from hbot.strategies.h1_pullback_cta import H1PullbackCtaStrategy
from hbot.strategies.htf_deep_pullback import HtfDeepPullbackStrategy
from hbot.strategies.htf_donchian_runner import HtfDonchianRunnerStrategy
from hbot.strategies.liquidity_sweep import LiquiditySweepStrategy
from hbot.strategies.micro_breakout import MicroBreakoutStrategy
from hbot.strategies.vwap_pullback import VwapEmaPullbackStrategy

ALL_STRATEGIES: Dict[str, BaseStrategy] = {
    "vwap_pullback": VwapEmaPullbackStrategy(),
    "micro_breakout": MicroBreakoutStrategy(),
    "liquidity_sweep": LiquiditySweepStrategy(),
    "htf_deep_pullback": HtfDeepPullbackStrategy(),
    "htf_donchian_runner": HtfDonchianRunnerStrategy(),
    "h1_pullback_cta": H1PullbackCtaStrategy(),
    "h1_donchian_48": H1Donchian48Strategy(),
}


def detect_rule_regime_from_row(row: pd.Series) -> Regime:
    """Deterministic regime detector handling 1h+4h+1d (R3), 15m+1h+4h (R2), and 5m+15m (R1)."""
    # Round 3: 1d + 4h macro context
    if "trend_spread_1d" in row.index and not pd.isna(row.get("trend_spread_1d")):
        atr_rank = float(row.get("atr_pct_rank_4h", 0.5) or 0.5)
        atr_pct = float(row.get("atr_pct_4h", 0.0) or 0.0)
        sp1d = float(row.get("trend_spread_1d", 0.0) or 0.0)
        sp4h = float(row.get("trend_spread_4h", 0.0) or 0.0)
        if atr_rank >= 0.98 and atr_pct >= 0.035:
            return Regime.HIGH_RISK
        if sp1d >= 0.003 and sp4h >= 0.002:
            return Regime.TRENDING_UP
        if sp1d <= -0.003 and sp4h <= -0.002:
            return Regime.TRENDING_DOWN
        return Regime.RANGING

    # Round 2: 1h + 4h context
    if "trend_spread_1h" in row.index and not pd.isna(row.get("trend_spread_1h")):
        atr_rank = float(row.get("atr_pct_rank_1h", 0.5) or 0.5)
        atr_pct = float(row.get("atr_pct_1h", 0.0) or 0.0)
        adx_val = float(row.get("adx14_1h", 0.0) or 0.0)
        spread = float(row.get("trend_spread_1h", 0.0) or 0.0)
        if atr_rank >= 0.97 and atr_pct >= 0.015:
            return Regime.HIGH_RISK
        if adx_val >= 20.0 and abs(spread) >= 0.0020:
            return Regime.TRENDING_UP if spread > 0 else Regime.TRENDING_DOWN
        return Regime.RANGING

    # Legacy 5m + 15m context
    if pd.isna(row.get("ema21_15m")) or pd.isna(row.get("ema50_15m")):
        return Regime.RANGING

    atr_rank = float(row.get("atr_pct_rank_15m", 0.5) or 0.5)
    atr_pct = float(row.get("atr_pct_15m", 0.0) or 0.0)
    adx_val = float(row.get("adx14_15m", 0.0) or 0.0)
    spread = float(row.get("trend_spread_15m", 0.0) or 0.0)

    if atr_rank >= 0.96 and atr_pct >= 0.0085:
        return Regime.HIGH_RISK
    if adx_val >= 19.0 and abs(spread) >= 0.0012:
        return Regime.TRENDING_UP if spread > 0 else Regime.TRENDING_DOWN
    return Regime.RANGING


def select_strategies_for_regime(regime: Regime, enabled_names: Sequence[str]) -> List[BaseStrategy]:
    selected: List[BaseStrategy] = []
    for name in enabled_names:
        strat = ALL_STRATEGIES.get(name)
        if strat and regime in strat.allowed_regimes:
            selected.append(strat)
    return selected
