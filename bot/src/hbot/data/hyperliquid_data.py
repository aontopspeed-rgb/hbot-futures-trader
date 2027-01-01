from __future__ import annotations

import json
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pandas as pd

from hbot.models import AssetMeta

MAINNET_INFO_URL = "https://api.hyperliquid.xyz/info"
TESTNET_INFO_URL = "https://api.hyperliquid-testnet.xyz/info"

INTERVAL_MS: Dict[str, int] = {
    "1m": 60_000,
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
}


class HyperliquidPublicData:
    """Fetches live market metadata, mids, funding/OI contexts, and OHLCV candles."""

    def __init__(self, testnet: bool = False, cache_dir: Optional[Path] = None, timeout: float = 15.0):
        self.url = TESTNET_INFO_URL if testnet else MAINNET_INFO_URL
        self.cache_dir = cache_dir
        self.timeout = timeout
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _post(self, payload: Dict[str, Any]) -> Any:
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(self.url, json=payload)
            resp.raise_for_status()
            return resp.json()

    def get_server_time_ms(self) -> int:
        with httpx.Client(timeout=self.timeout) as client:
            resp = client.post(self.url, json={"type": "allMids"})
            resp.raise_for_status()
            date_header = resp.headers.get("Date")
            if date_header:
                return int(parsedate_to_datetime(date_header).timestamp() * 1000)
        return int(time.time() * 1000)

    def fetch_meta(self) -> Dict[str, AssetMeta]:
        data = self._post({"type": "meta"})
        out: Dict[str, AssetMeta] = {}
        for item in data.get("universe", []):
            if item.get("isDelisted"):
                continue
            sym = str(item["name"]).upper()
            out[sym] = AssetMeta(
                symbol=sym,
                sz_decimals=int(item["szDecimals"]),
                max_leverage=int(item.get("maxLeverage", 10)),
            )
        return out

    def fetch_all_mids(self) -> Dict[str, float]:
        raw = self._post({"type": "allMids"})
        return {str(k).upper(): float(v) for k, v in raw.items() if not str(k).startswith("@")}

    def fetch_asset_contexts(self) -> Dict[str, Dict[str, float]]:
        """Returns funding rate, open interest, mark price, and 24h volume per symbol."""
        data = self._post({"type": "metaAndAssetCtxs"})
        if not isinstance(data, list) or len(data) != 2:
            return {}
        universe = data[0].get("universe", [])
        ctxs = data[1]
        out: Dict[str, Dict[str, float]] = {}
        for meta, ctx in zip(universe, ctxs):
            sym = str(meta["name"]).upper()
            out[sym] = {
                "funding": float(ctx.get("funding", 0.0) or 0.0),
                "open_interest": float(ctx.get("openInterest", 0.0) or 0.0),
                "mark_px": float(ctx.get("markPx", 0.0) or 0.0),
                "mid_px": float(ctx.get("midPx", 0.0) or 0.0),
                "day_ntl_vlm": float(ctx.get("dayNtlVlm", 0.0) or 0.0),
            }
        return out

    def fetch_candles(
        self,
        symbol: str,
        interval: str,
        lookback_days: float,
        use_cache: bool = False,
        cache_ttl_sec: int = 900,
    ) -> pd.DataFrame:
        sym = symbol.upper()
        if interval not in INTERVAL_MS:
            raise ValueError(f"Unsupported interval: {interval}")

        cache_path: Optional[Path] = None
        if use_cache and self.cache_dir is not None:
            cache_path = self.cache_dir / f"{sym}_{interval}_{int(lookback_days)}d.json"
            if cache_path.exists() and (time.time() - cache_path.stat().st_mtime) < cache_ttl_sec:
                rows = json.loads(cache_path.read_text(encoding="utf-8"))
                return _candles_to_df(rows)

        end_ms = self.get_server_time_ms()
        start_ms = end_ms - int(lookback_days * 86_400 * 1000)
        step_ms = INTERVAL_MS[interval]
        # Fetch in chunks <= 4,500 bars so Hyperliquid never silently truncates.
        chunk_span_ms = step_ms * 4_500

        all_rows: Dict[int, Dict[str, Any]] = {}
        cursor = start_ms
        while cursor < end_ms:
            chunk_end = min(cursor + chunk_span_ms, end_ms)
            payload = {
                "type": "candleSnapshot",
                "req": {
                    "coin": sym,
                    "interval": interval,
                    "startTime": cursor,
                    "endTime": chunk_end,
                },
            }
            rows = self._post(payload)
            if isinstance(rows, list):
                for row in rows:
                    all_rows[int(row["t"])] = row
            cursor = chunk_end + step_ms

        ordered = [all_rows[k] for k in sorted(all_rows.keys())]
        if cache_path is not None and ordered:
            cache_path.write_text(json.dumps(ordered), encoding="utf-8")
        return _candles_to_df(ordered)


def _candles_to_df(rows: List[Dict[str, Any]]) -> pd.DataFrame:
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
                "open_time_ms": int(r["t"]),
                "close_time_ms": int(r["T"]),
                "open": float(r["o"]),
                "high": float(r["h"]),
                "low": float(r["l"]),
                "close": float(r["c"]),
                "volume": float(r["v"]),
                "trades": int(r.get("n", 0)),
            }
            for r in rows
        ]
    )
    return df.sort_values("open_time_ms").drop_duplicates("open_time_ms").reset_index(drop=True)
