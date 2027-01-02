from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pandas as pd

from hbot.data.hyperliquid_data import INTERVAL_MS
from hbot.models import AssetMeta

logger = logging.getLogger(__name__)

MAINNET_FAPI_URL = "https://fapi.binance.com"
TESTNET_FAPI_URL = "https://demo-fapi.binance.com"
VISION_FALLBACK_URL = "https://data-api.binance.vision"

_FALLBACK_META: Dict[str, AssetMeta] = {
    "BTC": AssetMeta(
        symbol="BTC",
        sz_decimals=3,
        max_leverage=20,
        min_notional=50.0,
        price_decimals=1,
        tick_size=0.1,
        min_qty=0.001,
    ),
    "ETH": AssetMeta(
        symbol="ETH",
        sz_decimals=3,
        max_leverage=20,
        min_notional=20.0,
        price_decimals=2,
        tick_size=0.01,
        min_qty=0.001,
    ),
    "SOL": AssetMeta(
        symbol="SOL",
        sz_decimals=2,
        max_leverage=20,
        min_notional=5.0,
        price_decimals=2,
        tick_size=0.01,
        min_qty=0.01,
    ),
    "BNB": AssetMeta(
        symbol="BNB",
        sz_decimals=2,
        max_leverage=20,
        min_notional=5.0,
        price_decimals=2,
        tick_size=0.01,
        min_qty=0.01,
    ),
    "AVAX": AssetMeta(
        symbol="AVAX",
        sz_decimals=0,
        max_leverage=20,
        min_notional=5.0,
        price_decimals=3,
        tick_size=0.001,
        min_qty=1.0,
    ),
    "LINK": AssetMeta(
        symbol="LINK",
        sz_decimals=2,
        max_leverage=20,
        min_notional=20.0,
        price_decimals=3,
        tick_size=0.001,
        min_qty=0.01,
    ),
    "DOGE": AssetMeta(
        symbol="DOGE",
        sz_decimals=0,
        max_leverage=20,
        min_notional=5.0,
        price_decimals=5,
        tick_size=0.00001,
        min_qty=1.0,
    ),
    "XRP": AssetMeta(
        symbol="XRP",
        sz_decimals=1,
        max_leverage=20,
        min_notional=5.0,
        price_decimals=4,
        tick_size=0.0001,
        min_qty=0.1,
    ),
    "DOT": AssetMeta(
        symbol="DOT",
        sz_decimals=1,
        max_leverage=20,
        min_notional=5.0,
        price_decimals=3,
        tick_size=0.001,
        min_qty=0.1,
    ),
}

_FALLBACK_META_USDC: Dict[str, AssetMeta] = {
    **{k: v for k, v in _FALLBACK_META.items() if k != "DOT"},
    "AVAX": AssetMeta(
        symbol="AVAX",
        sz_decimals=2,
        max_leverage=20,
        min_notional=5.0,
        price_decimals=3,
        tick_size=0.001,
        min_qty=0.01,
    ),
    "LINK": AssetMeta(
        symbol="LINK",
        sz_decimals=2,
        max_leverage=20,
        min_notional=5.0,
        price_decimals=3,
        tick_size=0.001,
        min_qty=0.01,
    ),
}


def decimals_from_step(step_str: str) -> int:
    """Convert Binance filter step strings like '0.001000' or '0.10' into decimal count."""
    s = str(step_str).strip()
    if "." not in s:
        return 0
    frac = s.split(".", 1)[1].rstrip("0")
    return len(frac)


class BinanceFuturesPublicData:
    """Fetches public USD-M Futures metadata, mark prices, funding rates, and OHLCV klines."""

    def __init__(
        self,
        testnet: bool = False,
        quote_asset: str = "USDT",
        cache_dir: Optional[Path] = None,
        timeout: float = 15.0,
        base_url: Optional[str] = None,
    ):
        self.testnet = testnet
        self.quote_asset = quote_asset.upper()
        self.base_url = (base_url or (TESTNET_FAPI_URL if testnet else MAINNET_FAPI_URL)).rstrip("/")
        self.cache_dir = cache_dir
        self.timeout = timeout
        self._client = httpx.Client(timeout=self.timeout)
        self._server_offset_ms: int = 0
        self._server_offset_mono: float = 0.0
        if self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    def to_pair(self, symbol: str) -> str:
        sym = symbol.upper()
        if sym.endswith(self.quote_asset) and len(sym) > len(self.quote_asset):
            return sym
        return f"{sym}{self.quote_asset}"

    def from_pair(self, pair: str) -> Optional[str]:
        p = pair.upper()
        if p.endswith(self.quote_asset) and len(p) > len(self.quote_asset):
            return p[: -len(self.quote_asset)]
        return None

    def _get_json(self, url: str, params: Optional[Dict[str, Any]] = None) -> Any:
        try:
            resp = self._client.get(url, params=params)
        except httpx.TransportError:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = httpx.Client(timeout=self.timeout)
            resp = self._client.get(url, params=params)
        resp.raise_for_status()
        return resp.json()

    def _is_geo_blocked(self, exc: httpx.HTTPStatusError) -> bool:
        return not self.testnet and exc.response.status_code == 451

    def get_server_time_ms(self) -> int:
        now_mono = time.monotonic()
        if self._server_offset_mono > 0.0 and (now_mono - self._server_offset_mono) < 60.0:
            return int(time.time() * 1000) + self._server_offset_ms

        server_ms: Optional[int] = None
        try:
            data = self._get_json(f"{self.base_url}/fapi/v1/time")
            server_ms = int(data["serverTime"])
        except httpx.HTTPStatusError as exc:
            if self._is_geo_blocked(exc):
                try:
                    data = self._get_json(f"{VISION_FALLBACK_URL}/api/v3/time")
                    server_ms = int(data["serverTime"])
                except Exception:
                    pass
        except Exception:
            pass

        local_ms = int(time.time() * 1000)
        if server_ms is not None:
            self._server_offset_ms = server_ms - local_ms
            self._server_offset_mono = now_mono
            return server_ms
        return local_ms + self._server_offset_ms

    def fetch_meta(self) -> Dict[str, AssetMeta]:
        try:
            data = self._get_json(f"{self.base_url}/fapi/v1/exchangeInfo")
        except httpx.HTTPStatusError as exc:
            if self._is_geo_blocked(exc):
                logger.warning(
                    "Binance fapi returned HTTP 451 (geo-blocked host); using static fallback meta for %s.",
                    self.quote_asset,
                )
                return dict(_FALLBACK_META_USDC if self.quote_asset == "USDC" else _FALLBACK_META)
            raise

        out: Dict[str, AssetMeta] = {}
        for item in data.get("symbols", []):
            if str(item.get("contractType", "")).upper() != "PERPETUAL":
                continue
            if str(item.get("status", "")).upper() != "TRADING":
                continue
            if str(item.get("quoteAsset", "")).upper() != self.quote_asset:
                continue
            base = str(item.get("baseAsset", "")).upper()
            if not base:
                continue

            sz_decimals = 3
            min_qty = 0.0
            price_decimals = 2
            tick_size = 0.01
            min_notional = 5.0
            for f in item.get("filters", []):
                ftype = str(f.get("filterType", "")).upper()
                if ftype == "LOT_SIZE":
                    sz_decimals = decimals_from_step(str(f.get("stepSize", "0.001")))
                    min_qty = float(f.get("minQty", 0.0) or 0.0)
                elif ftype == "PRICE_FILTER":
                    tick_str = str(f.get("tickSize", "0.01"))
                    price_decimals = decimals_from_step(tick_str)
                    tick_size = float(tick_str or 0.01)
                elif ftype == "MIN_NOTIONAL":
                    min_notional = float(f.get("notional") or f.get("minNotional") or 5.0)

            out[base] = AssetMeta(
                symbol=base,
                sz_decimals=sz_decimals,
                max_leverage=20,
                min_notional=min_notional,
                price_decimals=price_decimals,
                tick_size=tick_size,
                min_qty=min_qty,
            )
        return out

    def fetch_all_mids(self) -> Dict[str, float]:
        try:
            rows = self._get_json(f"{self.base_url}/fapi/v1/premiumIndex")
            out: Dict[str, float] = {}
            if isinstance(rows, list):
                for item in rows:
                    base = self.from_pair(str(item.get("symbol", "")))
                    if base:
                        out[base] = float(item.get("markPrice", 0.0) or 0.0)
            return out
        except httpx.HTTPStatusError as exc:
            if not self._is_geo_blocked(exc):
                raise
            logger.warning("Binance fapi returned HTTP 451; falling back to data-api.binance.vision ticker prices.")
            rows = self._get_json(f"{VISION_FALLBACK_URL}/api/v3/ticker/price")
            out = {}
            if isinstance(rows, list):
                for item in rows:
                    base = self.from_pair(str(item.get("symbol", "")))
                    if base:
                        out[base] = float(item.get("price", 0.0) or 0.0)
            return out

    def fetch_asset_contexts(self) -> Dict[str, Dict[str, float]]:
        try:
            rows = self._get_json(f"{self.base_url}/fapi/v1/premiumIndex")
        except httpx.HTTPStatusError as exc:
            if self._is_geo_blocked(exc):
                return {}
            raise
        out: Dict[str, Dict[str, float]] = {}
        if isinstance(rows, list):
            for item in rows:
                base = self.from_pair(str(item.get("symbol", "")))
                if not base:
                    continue
                mark_px = float(item.get("markPrice", 0.0) or 0.0)
                out[base] = {
                    "funding": float(item.get("lastFundingRate", 0.0) or 0.0),
                    "open_interest": 0.0,
                    "mark_px": mark_px,
                    "mid_px": mark_px,
                    "day_ntl_vlm": 0.0,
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
        pair = self.to_pair(symbol)
        if interval not in INTERVAL_MS:
            raise ValueError(f"Unsupported interval: {interval}")

        cache_path: Optional[Path] = None
        if use_cache and self.cache_dir is not None:
            cache_path = self.cache_dir / f"binance_{pair}_{interval}_{int(lookback_days)}d.json"
            if cache_path.exists() and (time.time() - cache_path.stat().st_mtime) < cache_ttl_sec:
                rows = json.loads(cache_path.read_text(encoding="utf-8"))
                return _klines_to_df(rows)

        end_ms = self.get_server_time_ms()
        start_ms = end_ms - int(lookback_days * 86_400 * 1000)
        step_ms = INTERVAL_MS[interval]

        use_vision = False
        url = f"{self.base_url}/fapi/v1/klines"
        limit = 1500
        all_rows: Dict[int, List[Any]] = {}
        cursor = start_ms

        while cursor <= end_ms:
            params = {
                "symbol": pair,
                "interval": interval,
                "startTime": cursor,
                "endTime": end_ms,
                "limit": limit,
            }
            try:
                rows = self._get_json(url, params=params)
            except httpx.HTTPStatusError as exc:
                if not use_vision and self._is_geo_blocked(exc):
                    logger.warning("Binance fapi returned HTTP 451; switching klines to data-api.binance.vision.")
                    use_vision = True
                    url = f"{VISION_FALLBACK_URL}/api/v3/klines"
                    limit = 1000
                    continue
                raise

            if not isinstance(rows, list) or not rows:
                break
            for row in rows:
                all_rows[int(row[0])] = row
            last_open = int(rows[-1][0])
            if last_open < cursor or len(rows) < limit:
                break
            cursor = last_open + step_ms

        ordered = [all_rows[k] for k in sorted(all_rows.keys())]
        if cache_path is not None and ordered:
            cache_path.write_text(json.dumps(ordered), encoding="utf-8")
        return _klines_to_df(ordered)


def _klines_to_df(rows: List[List[Any]]) -> pd.DataFrame:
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
                "close_time_ms": int(r[6]),
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "volume": float(r[5]),
                "trades": int(r[8]) if len(r) > 8 else 0,
            }
            for r in rows
        ]
    )
    return df.sort_values("open_time_ms").drop_duplicates("open_time_ms").reset_index(drop=True)
