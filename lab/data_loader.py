from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
BOT_SRC = REPO_ROOT / "bot" / "src"
if str(BOT_SRC) not in sys.path:
    sys.path.insert(0, str(BOT_SRC))

from hbot.data.binance_data import BinanceFuturesPublicData, _klines_to_df
from hbot.data.historical_data import BINANCE_VISION_URL, INTERVAL_MS, klines_to_df
from hbot.indicators import (
    adx,
    align_htf_to_1h,
    enrich_1h_entry,
    enrich_4h_context,
    resample_4h_to_1d,
)
from hbot.models import AssetMeta

DEFAULT_CACHE_DIR = REPO_ROOT / "bot" / "data" / "cache"

_FALLBACK_16_META: Dict[str, AssetMeta] = {
    "BTC": AssetMeta("BTC", sz_decimals=3, max_leverage=20, min_notional=50.0, price_decimals=1, tick_size=0.1, min_qty=0.001),
    "ETH": AssetMeta("ETH", sz_decimals=3, max_leverage=20, min_notional=20.0, price_decimals=2, tick_size=0.01, min_qty=0.001),
    "SOL": AssetMeta("SOL", sz_decimals=2, max_leverage=20, min_notional=5.0, price_decimals=2, tick_size=0.01, min_qty=0.01),
    "BNB": AssetMeta("BNB", sz_decimals=2, max_leverage=20, min_notional=5.0, price_decimals=2, tick_size=0.01, min_qty=0.01),
    "AVAX": AssetMeta("AVAX", sz_decimals=0, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=1.0),
    "ADA": AssetMeta("ADA", sz_decimals=0, max_leverage=20, min_notional=5.0, price_decimals=4, tick_size=0.0001, min_qty=1.0),
    "XRP": AssetMeta("XRP", sz_decimals=1, max_leverage=20, min_notional=5.0, price_decimals=4, tick_size=0.0001, min_qty=0.1),
    "DOGE": AssetMeta("DOGE", sz_decimals=0, max_leverage=20, min_notional=5.0, price_decimals=5, tick_size=0.00001, min_qty=1.0),
    "LINK": AssetMeta("LINK", sz_decimals=2, max_leverage=20, min_notional=20.0, price_decimals=3, tick_size=0.001, min_qty=0.01),
    "LTC": AssetMeta("LTC", sz_decimals=3, max_leverage=20, min_notional=20.0, price_decimals=2, tick_size=0.01, min_qty=0.001),
    "DOT": AssetMeta("DOT", sz_decimals=1, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=0.1),
    "TRX": AssetMeta("TRX", sz_decimals=0, max_leverage=20, min_notional=5.0, price_decimals=5, tick_size=0.00001, min_qty=1.0),
    "ATOM": AssetMeta("ATOM", sz_decimals=2, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=0.01),
    "NEAR": AssetMeta("NEAR", sz_decimals=0, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=1.0),
    "ETC": AssetMeta("ETC", sz_decimals=2, max_leverage=20, min_notional=20.0, price_decimals=3, tick_size=0.001, min_qty=0.01),
    "UNI": AssetMeta("UNI", sz_decimals=0, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=1.0),
    "FIL": AssetMeta("FIL", sz_decimals=1, max_leverage=20, min_notional=5.0, price_decimals=4, tick_size=0.0001, min_qty=0.1),
    "PAXG": AssetMeta("PAXG", sz_decimals=3, max_leverage=20, min_notional=5.0, price_decimals=2, tick_size=0.01, min_qty=0.001),
}


def fetch_binance_meta(cache_dir: Path = DEFAULT_CACHE_DIR) -> Dict[str, AssetMeta]:
    """Fetch live USD-M Perp metadata from Binance fapi, falling back to static 16-coin specs on HTTP 451."""
    pub = BinanceFuturesPublicData(testnet=False, cache_dir=cache_dir)
    try:
        live = pub.fetch_meta()
        merged = dict(_FALLBACK_16_META)
        merged.update(live)
        return merged
    except Exception:
        return dict(_FALLBACK_16_META)


def get_server_time_ms(source: str = "fapi", cache_dir: Path = DEFAULT_CACHE_DIR) -> int:
    if source == "fapi":
        return BinanceFuturesPublicData(testnet=False, cache_dir=cache_dir).get_server_time_ms()
    try:
        with httpx.Client(timeout=10.0) as client:
            r = client.get("https://data-api.binance.vision/api/v3/time")
            r.raise_for_status()
            return int(r.json()["serverTime"])
    except Exception:
        return int(time.time() * 1000)


def fetch_klines_cached(
    source: str,
    symbol: str,
    interval: str,
    lookback_days: int,
    end_ms: int,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    cache_ttl_sec: int = 86400,
) -> pd.DataFrame:
    """
    Fetch multi-year OHLCV klines and cache them in bot/data/cache/ (reuses EXP-008 cache naming).
    Automatically falls back from fapi to Binance Vision if running from a geo-blocked (HTTP 451) IP.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    pair = f"{symbol.upper()}USDT"
    prefix = "fapi" if source == "fapi" else "bv"
    cache_path = cache_dir / f"{prefix}_{pair}_{interval}_{lookback_days}d_my.json"

    if cache_path.exists() and (time.time() - cache_path.stat().st_mtime) < cache_ttl_sec:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        return _klines_to_df(raw) if source == "fapi" else klines_to_df(raw)

    active_source = source
    url = "https://fapi.binance.com/fapi/v1/klines" if source == "fapi" else BINANCE_VISION_URL
    limit = 1500 if source == "fapi" else 1000
    step_ms = INTERVAL_MS[interval]
    start_ms = end_ms - lookback_days * 86_400_000
    cursor = start_ms
    all_rows: Dict[int, List[Any]] = {}

    with httpx.Client(timeout=20.0) as client:
        while cursor <= end_ms:
            resp = client.get(
                url,
                params={
                    "symbol": pair,
                    "interval": interval,
                    "startTime": cursor,
                    "endTime": end_ms,
                    "limit": limit,
                },
            )
            if resp.status_code == 451 and active_source == "fapi":
                print(
                    f"[WARN] HTTP 451 on fapi for {pair}; falling back to Binance Vision Spot.",
                    flush=True,
                )
                active_source = "vision"
                url = BINANCE_VISION_URL
                limit = 1000
                all_rows.clear()
                cursor = start_ms
                continue
            if resp.status_code in (429, 418):
                wait_sec = 3.0 if resp.status_code == 429 else 15.0
                print(f"[RATE] HTTP {resp.status_code} on {pair} {interval}; sleeping {wait_sec}s...", flush=True)
                time.sleep(wait_sec)
                continue
            resp.raise_for_status()
            batch = resp.json()
            if not batch:
                break
            for row in batch:
                all_rows[int(row[0])] = row
            last_open = int(batch[-1][0])
            if last_open < cursor or len(batch) < limit:
                break
            cursor = last_open + step_ms
            time.sleep(0.06)

    ordered = [all_rows[k] for k in sorted(all_rows.keys())]
    if ordered:
        cache_path.write_text(json.dumps(ordered), encoding="utf-8")
    return _klines_to_df(ordered) if active_source == "fapi" else klines_to_df(ordered)


def load_enriched_1h_datasets(
    symbols: List[str],
    source: str = "fapi",
    days_1h: int = 1850,
    days_4h: int = 1950,
    end_ms: Optional[int] = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    verbose: bool = True,
) -> Dict[str, pd.DataFrame]:
    """
    Load 1h/4h/1d-aligned datasets using production hbot.indicators plus strictly causal
    daily macro features (adx14_1d, ema50_slope5d_1d, trend_strength_1d).
    """
    ref_end_ms = end_ms if end_ms is not None else get_server_time_ms(source=source, cache_dir=cache_dir)
    datasets: Dict[str, pd.DataFrame] = {}

    for sym in symbols:
        s = sym.upper()
        if verbose:
            print(f"Loading {source} {s} ({days_1h}d 1h / {days_4h}d 4h)...", flush=True)
        df1h = enrich_1h_entry(
            fetch_klines_cached(source, s, "1h", days_1h, ref_end_ms, cache_dir=cache_dir)
        )
        df4h_raw = fetch_klines_cached(source, s, "4h", days_4h, ref_end_ms, cache_dir=cache_dir)
        df4h = enrich_4h_context(df4h_raw)
        df1d = resample_4h_to_1d(df4h_raw)

        # Strictly causal daily macro features computed BEFORE backward merge_asof on close_time_ms.
        df1d["adx14_1d"] = adx(df1d, 14)
        df1d["adx14_1d_delta"] = df1d["adx14_1d"] - df1d["adx14_1d"].shift(1)
        df1d["adx14_1d_rising"] = df1d["adx14_1d_delta"] > 0.0
        ema50_prev5 = df1d["ema50_1d"].shift(5).replace(0.0, np.nan)
        df1d["ema50_slope5d_1d"] = (df1d["ema50_1d"] - ema50_prev5) / ema50_prev5
        df1d["trend_strength_1d"] = df1d["trend_spread_1d"].abs() * df1d["adx14_1d"]

        merged = align_htf_to_1h(df1h, df4h, df1d)
        extra_cols = [
            "close_time_ms",
            "adx14_1d",
            "adx14_1d_delta",
            "adx14_1d_rising",
            "ema50_slope5d_1d",
            "trend_strength_1d",
        ]
        merged = pd.merge_asof(
            merged.sort_values("close_time_ms").reset_index(drop=True),
            df1d[extra_cols].sort_values("close_time_ms").reset_index(drop=True),
            on="close_time_ms",
            direction="backward",
        ).reset_index(drop=True)

        datasets[s] = merged
        if verbose and not merged.empty:
            t0 = datetime.fromtimestamp(int(merged.iloc[0]["open_time_ms"]) / 1000.0, tz=timezone.utc)
            t1 = datetime.fromtimestamp(int(merged.iloc[-1]["open_time_ms"]) / 1000.0, tz=timezone.utc)
            print(f"  {source} {s:5s}: {len(merged):5d} bars | {t0:%Y-%m-%d} -> {t1:%Y-%m-%d} UTC", flush=True)

    return datasets
