from __future__ import annotations

import numpy as np
import pandas as pd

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


def _make_bars(start_ms: int, step_ms: int, count: int, base: float = 100.0) -> pd.DataFrame:
    rows = []
    px = base
    for i in range(count):
        t0 = start_ms + i * step_ms
        t1 = t0 + step_ms - 1
        delta = np.sin(i / 5.0) * 0.4 + 0.05
        o = px
        c = px + delta
        rows.append(
            {
                "open_time_ms": t0,
                "close_time_ms": t1,
                "open": o,
                "high": max(o, c) + 0.25,
                "low": min(o, c) - 0.25,
                "close": c,
                "volume": 100.0 + (i % 7) * 10.0,
                "trades": 50,
            }
        )
        px = c
    return pd.DataFrame(rows)


def test_enrich_and_no_lookahead_alignment():
    base_ms = 1_700_000_000_000
    df5 = enrich_5m(_make_bars(base_ms, 300_000, 120))
    df15 = enrich_15m(_make_bars(base_ms, 900_000, 40))

    # Deliberately spike the LAST 15m bar's close_time / indicator so we can verify earlier 5m bars never see it
    df15_mod = df15.copy()
    last_close_ms = int(df15_mod.iloc[-1]["close_time_ms"])
    df15_mod.loc[df15_mod.index[-1], "ema21_15m"] = 999_999.0

    merged = align_15m_to_5m(df5, df15_mod)
    earlier = merged[merged["close_time_ms"] < last_close_ms]
    assert not (earlier["ema21_15m"] == 999_999.0).any(), "Look-ahead bias detected in 15m->5m alignment!"
    assert "vwap" in merged.columns and "bb_width_rank" in merged.columns and "atr_pct" in merged.columns


def test_align_htf_to_15m_no_lookahead():
    base_ms = 1_700_000_000_000
    df15 = enrich_15m_entry(_make_bars(base_ms, 900_000, 160))
    df1h = enrich_1h(_make_bars(base_ms, 3_600_000, 40))
    df4h = enrich_4h(_make_bars(base_ms, 14_400_000, 10))

    last_1h_close = int(df1h.iloc[-1]["close_time_ms"])
    last_4h_close = int(df4h.iloc[-1]["close_time_ms"])
    df1h.loc[df1h.index[-1], "trend_spread_1h"] = 777.0
    df4h.loc[df4h.index[-1], "trend_spread_4h"] = 888.0

    merged = align_htf_to_15m(df15, df1h, df4h)
    assert not (merged[merged["close_time_ms"] < last_1h_close]["trend_spread_1h"] == 777.0).any()
    assert not (merged[merged["close_time_ms"] < last_4h_close]["trend_spread_4h"] == 888.0).any()


def test_align_htf_to_1h_no_lookahead():
    base_ms = 1_700_000_000_000
    df1h = enrich_1h_entry(_make_bars(base_ms, 3_600_000, 144))
    df4h = enrich_4h_context(_make_bars(base_ms, 14_400_000, 60))
    df1d = resample_4h_to_1d(_make_bars(base_ms, 14_400_000, 180))

    last_4h_close = int(df4h.iloc[-1]["close_time_ms"])
    last_1d_close = int(df1d.iloc[-1]["close_time_ms"])
    df4h.loc[df4h.index[-1], "trend_spread_4h"] = 555.0
    df1d.loc[df1d.index[-1], "trend_spread_1d"] = 666.0

    merged = align_htf_to_1h(df1h, df4h, df1d)
    assert not (merged[merged["close_time_ms"] < last_4h_close]["trend_spread_4h"] == 555.0).any()
    assert not (merged[merged["close_time_ms"] < last_1d_close]["trend_spread_1d"] == 666.0).any()
