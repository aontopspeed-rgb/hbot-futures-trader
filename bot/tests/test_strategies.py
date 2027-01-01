from __future__ import annotations

import numpy as np
import pandas as pd

from hbot.config import Settings
from hbot.indicators import (
    align_15m_to_5m,
    align_htf_to_15m,
    align_htf_to_1h,
    enrich_15m,
    enrich_15m_entry,
    enrich_1h,
    enrich_1h_entry,
    enrich_4h,
    enrich_4h_context,
    enrich_5m,
    resample_4h_to_1d,
)
from hbot.models import Regime
from hbot.strategies.registry import ALL_STRATEGIES, select_strategies_for_regime


def test_regime_router_selection():
    enabled = list(ALL_STRATEGIES.keys())
    trend_strats = [s.name for s in select_strategies_for_regime(Regime.TRENDING_UP, enabled)]
    range_strats = [s.name for s in select_strategies_for_regime(Regime.RANGING, enabled)]
    risk_strats = [s.name for s in select_strategies_for_regime(Regime.HIGH_RISK, enabled)]

    assert set(trend_strats) == {
        "vwap_pullback",
        "micro_breakout",
        "htf_deep_pullback",
        "htf_donchian_runner",
        "h1_pullback_cta",
        "h1_donchian_48",
    }
    assert set(range_strats) == {"liquidity_sweep"}
    assert risk_strats == []


def test_strategies_smoke_no_crash():
    base_ms = 1_700_000_000_000
    rows5 = []
    px = 50_000.0
    for i in range(100):
        px += np.sin(i / 4.0) * 80.0 + 10.0
        rows5.append(
            {
                "open_time_ms": base_ms + i * 300_000,
                "close_time_ms": base_ms + (i + 1) * 300_000 - 1,
                "open": px - 25.0,
                "high": px + 60.0,
                "low": px - 60.0,
                "close": px,
                "volume": 50.0 + (i % 5) * 15.0,
                "trades": 100,
            }
        )
    rows15 = rows5[::3]
    df5 = enrich_5m(pd.DataFrame(rows5))
    df15 = enrich_15m(pd.DataFrame(rows15))
    merged = align_15m_to_5m(df5, df15)
    settings = Settings()
    for name in ("vwap_pullback", "micro_breakout", "liquidity_sweep"):
        strat = ALL_STRATEGIES[name]
        for reg in strat.allowed_regimes:
            res = strat.generate_signal(merged, 80, "BTC", reg, settings)
            assert res is None or res.strategy == name

    # Round 2 15m/1h/4h strategies smoke test
    rows15_e = [{**r, "open_time_ms": base_ms + i * 900_000, "close_time_ms": base_ms + (i + 1) * 900_000 - 1} for i, r in enumerate(rows5)]
    rows1h = rows15_e[::4]
    rows4h = rows15_e[::16]
    merged_htf = align_htf_to_15m(
        enrich_15m_entry(pd.DataFrame(rows15_e)),
        enrich_1h(pd.DataFrame(rows1h)),
        enrich_4h(pd.DataFrame(rows4h)),
    )
    settings_15m = Settings(timeframe="15m")
    for name in ("htf_deep_pullback", "htf_donchian_runner"):
        strat = ALL_STRATEGIES[name]
        for reg in strat.allowed_regimes:
            res = strat.generate_signal(merged_htf, 85, "BTC", reg, settings_15m)
            assert res is None or res.strategy == name

    # Round 3 1h/4h/1d CTA strategies smoke test
    rows1h_e = [{**r, "open_time_ms": base_ms + i * 3_600_000, "close_time_ms": base_ms + (i + 1) * 3_600_000 - 1} for i, r in enumerate(rows5)]
    rows4h_e = rows1h_e[::4]
    df1d_e = resample_4h_to_1d(pd.DataFrame(rows4h_e))
    merged_1h = align_htf_to_1h(
        enrich_1h_entry(pd.DataFrame(rows1h_e)),
        enrich_4h_context(pd.DataFrame(rows4h_e)),
        df1d_e,
    )
    settings_1h = Settings(timeframe="1h")
    for name in ("h1_pullback_cta", "h1_donchian_48"):
        strat = ALL_STRATEGIES[name]
        for reg in strat.allowed_regimes:
            res = strat.generate_signal(merged_1h, 80, "BTC", reg, settings_1h)
            assert res is None or res.strategy == name
