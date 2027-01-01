from __future__ import annotations

from hbot.data.historical_data import klines_to_df
from hbot.indicators import enrich_15m_entry


def test_klines_to_df_parsing_dedup_and_enrich():
    # Out-of-order + duplicate row to verify sort and dedup
    base = 1_700_000_000_000
    rows = []
    for i in range(30):
        t0 = base + i * 900_000
        rows.append([
            t0, "100.0", "101.0", "99.5", str(100.0 + i * 0.2), "50.0",
            t0 + 899_999, "5000.0", 42, "25.0", "2500.0", "0",
        ])
    reversed_with_dup = list(reversed(rows)) + [rows[0]]
    df = klines_to_df(reversed_with_dup)
    assert len(df) == 30
    assert df["open_time_ms"].is_monotonic_increasing
    assert list(df.columns) == [
        "open_time_ms", "open", "high", "low", "close", "volume", "close_time_ms", "trades"
    ]
    enriched = enrich_15m_entry(df)
    assert "ema50" in enriched.columns and "prev_high_16" in enriched.columns
