from __future__ import annotations

import json
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, List, Optional

import httpx
import pandas as pd

BINANCE_VISION_URL = "https://data-api.binance.vision/api/v3/klines"

INTERVAL_MS = {
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
}


def klines_to_df(rows: List[List[Any]]) -> pd.DataFrame:
    """Convert Binance Vision kline arrays into the unified hbot candle DataFrame schema."""
    if not rows:
        return pd.DataFrame(
            columns=[
                "open_time_ms",
                "close_time_ms",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "trades",
            ]
        )
    df = pd.DataFrame(
        [
            {
                "open_time_ms": int(r[0]),
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "volume": float(r[5]),
                "close_time_ms": int(r[6]),
                "trades": int(r[8]),
            }
            for r in rows
        ]
    )
    return df.sort_values("open_time_ms").drop_duplicates("open_time_ms").reset_index(drop=True)


class BinanceVisionHistoricalData:
    """Fetches multi-month public read-only klines from Binance Vision for 180-day stress tests."""

    def __init__(self, cache_dir: Optional[Path] = None, timeout: float = 15.0):
        self.cache_dir = cache_dir
        self.timeout = timeout
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _get_server_time_ms(self, client: httpx.Client) -> int:
        resp = client.get(
            BINANCE_VISION_URL,
            params={"symbol": "BTCUSDT", "interval": "15m", "limit": 1},
        )
        resp.raise_for_status()
        date_hdr = resp.headers.get("Date")
        if date_hdr:
            return int(parsedate_to_datetime(date_hdr).timestamp() * 1000)
        return int(time.time() * 1000)

    def fetch_candles(
        self,
        symbol: str,
        interval: str,
        lookback_days: float,
        use_cache: bool = True,
        cache_ttl_sec: int = 3600,
    ) -> pd.DataFrame:
        sym = symbol.upper()
        pair = sym if sym.endswith("USDT") else f"{sym}USDT"
        if interval not in INTERVAL_MS:
            raise ValueError(f"Unsupported interval: {interval}")

        cache_path: Optional[Path] = None
        if use_cache and self.cache_dir is not None:
            cache_path = self.cache_dir / f"bv_{sym}_{interval}_{int(lookback_days)}d.json"
            if cache_path.exists() and (time.time() - cache_path.stat().st_mtime) < cache_ttl_sec:
                return klines_to_df(json.loads(cache_path.read_text(encoding="utf-8")))

        step_ms = INTERVAL_MS[interval]
        all_rows: dict[int, List[Any]] = {}

        with httpx.Client(timeout=self.timeout) as client:
            end_ms = self._get_server_time_ms(client)
            start_ms = end_ms - int(lookback_days * 86_400 * 1000)
            cursor = start_ms

            while cursor < end_ms:
                resp = client.get(
                    BINANCE_VISION_URL,
                    params={
                        "symbol": pair,
                        "interval": interval,
                        "startTime": cursor,
                        "endTime": end_ms,
                        "limit": 1000,
                    },
                )
                if resp.status_code == 429:
                    time.sleep(1.5)
                    continue
                resp.raise_for_status()
                batch = resp.json()
                if not batch:
                    break
                for row in batch:
                    all_rows[int(row[0])] = row
                last_open = int(batch[-1][0])
                if last_open < cursor:
                    break
                cursor = last_open + step_ms
                if len(batch) < 1000:
                    break
                time.sleep(0.05)

        ordered = [all_rows[k] for k in sorted(all_rows.keys())]
        if cache_path is not None and ordered:
            cache_path.write_text(json.dumps(ordered), encoding="utf-8")
        return klines_to_df(ordered)
