from __future__ import annotations

import numpy as np
import pandas as pd


def ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    out = 100.0 - (100.0 / (1.0 + rs))
    return out.fillna(50.0)


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df["high"]
    low = df["low"]
    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()


def adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df["high"]
    low = df["low"]
    up_move = high.diff()
    down_move = -low.diff()

    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

    tr_atr = atr(df, period).replace(0.0, np.nan)
    plus_di = 100.0 * pd.Series(plus_dm, index=df.index).ewm(
        alpha=1.0 / period, min_periods=period, adjust=False
    ).mean() / tr_atr
    minus_di = 100.0 * pd.Series(minus_dm, index=df.index).ewm(
        alpha=1.0 / period, min_periods=period, adjust=False
    ).mean() / tr_atr

    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    return dx.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean().fillna(0.0)


def rolling_vwap(df: pd.DataFrame, window: int = 72) -> pd.Series:
    """Rolling VWAP over `window` bars (72 * 5m = 6h intraday anchor)."""
    typical_price = (df["high"] + df["low"] + df["close"]) / 3.0
    pv = typical_price * df["volume"]
    sum_pv = pv.rolling(window=window, min_periods=12).sum()
    sum_v = df["volume"].rolling(window=window, min_periods=12).sum().replace(0.0, np.nan)
    return (sum_pv / sum_v).fillna(typical_price)


def bollinger_bands(series: pd.Series, period: int = 20, std_mult: float = 2.0):
    mid = series.rolling(window=period, min_periods=period).mean()
    std = series.rolling(window=period, min_periods=period).std(ddof=0)
    upper = mid + std_mult * std
    lower = mid - std_mult * std
    width_pct = (upper - lower) / mid.replace(0.0, np.nan)
    return mid, upper, lower, width_pct


def enrich_5m(df: pd.DataFrame) -> pd.DataFrame:
    """Compute all intraday 5m indicators required by our 3 strategies."""
    out = df.sort_values("open_time_ms").reset_index(drop=True).copy()
    out["ema9"] = ema(out["close"], 9)
    out["ema21"] = ema(out["close"], 21)
    out["ema50"] = ema(out["close"], 50)
    out["rsi14"] = rsi(out["close"], 14)
    out["atr14"] = atr(out, 14)
    out["atr_pct"] = out["atr14"] / out["close"].replace(0.0, np.nan)
    out["vwap"] = rolling_vwap(out, window=72)

    bb_mid, bb_upper, bb_lower, bb_width = bollinger_bands(out["close"], 20, 2.0)
    out["bb_mid"] = bb_mid
    out["bb_upper"] = bb_upper
    out["bb_lower"] = bb_lower
    out["bb_width_pct"] = bb_width
    out["bb_width_rank"] = bb_width.rolling(window=60, min_periods=20).rank(pct=True)

    out["vol_sma20"] = out["volume"].rolling(window=20, min_periods=10).mean()
    out["vol_ratio"] = out["volume"] / out["vol_sma20"].replace(0.0, np.nan)

    # Shifted prior swing levels prevent look-ahead inside the current bar
    out["prev_high_12"] = out["high"].shift(1).rolling(window=12, min_periods=12).max()
    out["prev_low_12"] = out["low"].shift(1).rolling(window=12, min_periods=12).min()
    out["prev_high_20"] = out["high"].shift(1).rolling(window=20, min_periods=20).max()
    out["prev_low_20"] = out["low"].shift(1).rolling(window=20, min_periods=20).min()

    candle_range = (out["high"] - out["low"]).replace(0.0, np.nan)
    out["upper_wick_ratio"] = (out["high"] - out[["open", "close"]].max(axis=1)) / candle_range
    out["lower_wick_ratio"] = (out[["open", "close"]].min(axis=1) - out["low"]) / candle_range
    out["body_ratio"] = (out["close"] - out["open"]).abs() / candle_range
    return out


def enrich_15m(df: pd.DataFrame) -> pd.DataFrame:
    """Compute 15m higher-timeframe trend & regime context indicators."""
    out = df.sort_values("open_time_ms").reset_index(drop=True).copy()
    out["ema21_15m"] = ema(out["close"], 21)
    out["ema50_15m"] = ema(out["close"], 50)
    out["adx14_15m"] = adx(out, 14)
    out["atr14_15m"] = atr(out, 14)
    out["atr_pct_15m"] = out["atr14_15m"] / out["close"].replace(0.0, np.nan)
    out["atr_pct_rank_15m"] = out["atr_pct_15m"].rolling(window=96, min_periods=24).rank(pct=True)
    out["rsi14_15m"] = rsi(out["close"], 14)
    out["trend_spread_15m"] = (out["ema21_15m"] - out["ema50_15m"]) / out["ema50_15m"].replace(0.0, np.nan)
    return out


def align_15m_to_5m(df_5m: pd.DataFrame, df_15m: pd.DataFrame) -> pd.DataFrame:
    """Strictly align ONLY already-closed 15m candles onto 5m candles (zero look-ahead)."""
    cols = [
        "close_time_ms",
        "ema21_15m",
        "ema50_15m",
        "adx14_15m",
        "atr_pct_15m",
        "atr_pct_rank_15m",
        "rsi14_15m",
        "trend_spread_15m",
    ]
    left = df_5m.sort_values("close_time_ms").reset_index(drop=True)
    right = df_15m[cols].sort_values("close_time_ms").reset_index(drop=True)
    merged = pd.merge_asof(
        left,
        right,
        on="close_time_ms",
        direction="backward",
    )
    return merged


def enrich_15m_entry(df: pd.DataFrame) -> pd.DataFrame:
    """Compute 15m entry-timeframe indicators for Round 2 intraday strategies."""
    out = df.sort_values("open_time_ms").reset_index(drop=True).copy()
    out["ema9"] = ema(out["close"], 9)
    out["ema21"] = ema(out["close"], 21)
    out["ema50"] = ema(out["close"], 50)
    out["rsi14"] = rsi(out["close"], 14)
    out["atr14"] = atr(out, 14)
    out["atr_pct"] = out["atr14"] / out["close"].replace(0.0, np.nan)
    out["vwap"] = rolling_vwap(out, window=96)  # 96 * 15m = 24h anchor
    out["vol_sma20"] = out["volume"].rolling(window=20, min_periods=10).mean()
    out["vol_ratio"] = out["volume"] / out["vol_sma20"].replace(0.0, np.nan)
    out["prev_high_16"] = out["high"].shift(1).rolling(window=16, min_periods=16).max()
    out["prev_low_16"] = out["low"].shift(1).rolling(window=16, min_periods=16).min()
    out["prev_high_20"] = out["high"].shift(1).rolling(window=20, min_periods=20).max()
    out["prev_low_20"] = out["low"].shift(1).rolling(window=20, min_periods=20).min()
    candle_range = (out["high"] - out["low"]).replace(0.0, np.nan)
    out["upper_wick_ratio"] = (out["high"] - out[["open", "close"]].max(axis=1)) / candle_range
    out["lower_wick_ratio"] = (out[["open", "close"]].min(axis=1) - out["low"]) / candle_range
    out["body_ratio"] = (out["close"] - out["open"]).abs() / candle_range
    return out


def enrich_1h(df: pd.DataFrame) -> pd.DataFrame:
    """Compute 1h trend & regime context indicators."""
    out = df.sort_values("open_time_ms").reset_index(drop=True).copy()
    out["ema21_1h"] = ema(out["close"], 21)
    out["ema50_1h"] = ema(out["close"], 50)
    out["adx14_1h"] = adx(out, 14)
    out["atr14_1h"] = atr(out, 14)
    out["atr_pct_1h"] = out["atr14_1h"] / out["close"].replace(0.0, np.nan)
    out["atr_pct_rank_1h"] = out["atr_pct_1h"].rolling(window=120, min_periods=24).rank(pct=True)
    out["trend_spread_1h"] = (out["ema21_1h"] - out["ema50_1h"]) / out["ema50_1h"].replace(0.0, np.nan)
    return out


def enrich_4h(df: pd.DataFrame) -> pd.DataFrame:
    """Compute 4h macro bias indicators."""
    out = df.sort_values("open_time_ms").reset_index(drop=True).copy()
    out["ema21_4h"] = ema(out["close"], 21)
    out["ema50_4h"] = ema(out["close"], 50)
    out["trend_spread_4h"] = (out["ema21_4h"] - out["ema50_4h"]) / out["ema50_4h"].replace(0.0, np.nan)
    return out


def align_htf_to_15m(df_15m: pd.DataFrame, df_1h: pd.DataFrame, df_4h: pd.DataFrame) -> pd.DataFrame:
    """Strictly align ONLY already-closed 1h & 4h candles onto 15m candles (zero look-ahead)."""
    cols_1h = [
        "close_time_ms",
        "ema21_1h",
        "ema50_1h",
        "adx14_1h",
        "atr_pct_1h",
        "atr_pct_rank_1h",
        "trend_spread_1h",
    ]
    cols_4h = [
        "close_time_ms",
        "ema21_4h",
        "ema50_4h",
        "trend_spread_4h",
    ]
    left = df_15m.sort_values("close_time_ms").reset_index(drop=True)
    right_1h = df_1h[cols_1h].sort_values("close_time_ms").reset_index(drop=True)
    right_4h = df_4h[cols_4h].sort_values("close_time_ms").reset_index(drop=True)
    merged = pd.merge_asof(left, right_1h, on="close_time_ms", direction="backward")
    merged = pd.merge_asof(
        merged.sort_values("close_time_ms"),
        right_4h,
        on="close_time_ms",
        direction="backward",
    ).reset_index(drop=True)
    return merged


def resample_4h_to_1d(df_4h: pd.DataFrame) -> pd.DataFrame:
    """Resample 4h OHLCV candles into UTC daily bars and compute macro 1d trend indicators."""
    if df_4h.empty:
        return pd.DataFrame(
            columns=[
                "open_time_ms",
                "close_time_ms",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "ema20_1d",
                "ema50_1d",
                "trend_spread_1d",
                "adx14_1d",
                "ema50_slope5d_1d",
                "trend_strength_1d",
            ]
        )
    tmp = df_4h.copy()
    tmp["day"] = pd.to_datetime(tmp["open_time_ms"], unit="ms", utc=True).dt.floor("D")
    daily = (
        tmp.groupby("day", as_index=False)
        .agg(
            open_time_ms=("open_time_ms", "first"),
            close_time_ms=("close_time_ms", "last"),
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
        )
        .sort_values("open_time_ms")
        .reset_index(drop=True)
    )
    day_end_ms = daily["day"].map(lambda d: int(d.timestamp() * 1000) + 86_400_000 - 1)
    daily["close_time_ms"] = np.maximum(
        daily["close_time_ms"].astype("int64"),
        day_end_ms.astype("int64"),
    )
    daily["ema20_1d"] = ema(daily["close"], 20)
    daily["ema50_1d"] = ema(daily["close"], 50)
    daily["trend_spread_1d"] = (daily["ema20_1d"] - daily["ema50_1d"]) / daily["ema50_1d"].replace(0.0, np.nan)
    daily["adx14_1d"] = adx(daily, 14)
    ema50_prev5 = daily["ema50_1d"].shift(5).replace(0.0, np.nan)
    daily["ema50_slope5d_1d"] = (daily["ema50_1d"] - ema50_prev5) / ema50_prev5
    daily["trend_strength_1d"] = daily["trend_spread_1d"].abs() * daily["adx14_1d"]
    return daily


def enrich_1h_entry(df: pd.DataFrame) -> pd.DataFrame:
    """Compute 1h entry-timeframe indicators for Round 3 CTA trend strategies."""
    out = df.sort_values("open_time_ms").reset_index(drop=True).copy()
    out["ema21"] = ema(out["close"], 21)
    out["ema50"] = ema(out["close"], 50)
    out["rsi14"] = rsi(out["close"], 14)
    out["atr14"] = atr(out, 14)
    out["atr_pct"] = out["atr14"] / out["close"].replace(0.0, np.nan)
    out["vol_sma24"] = out["volume"].rolling(window=24, min_periods=12).mean()
    out["vol_ratio"] = out["volume"] / out["vol_sma24"].replace(0.0, np.nan)
    out["prev_high_48"] = out["high"].shift(1).rolling(window=48, min_periods=48).max()
    out["prev_low_48"] = out["low"].shift(1).rolling(window=48, min_periods=48).min()
    return out


def enrich_4h_context(df: pd.DataFrame) -> pd.DataFrame:
    """Compute 4h trend & volatility context indicators."""
    out = df.sort_values("open_time_ms").reset_index(drop=True).copy()
    out["ema21_4h"] = ema(out["close"], 21)
    out["ema50_4h"] = ema(out["close"], 50)
    out["adx14_4h"] = adx(out, 14)
    out["atr14_4h"] = atr(out, 14)
    out["atr_pct_4h"] = out["atr14_4h"] / out["close"].replace(0.0, np.nan)
    out["atr_pct_rank_4h"] = out["atr_pct_4h"].rolling(window=120, min_periods=24).rank(pct=True)
    out["trend_spread_4h"] = (out["ema21_4h"] - out["ema50_4h"]) / out["ema50_4h"].replace(0.0, np.nan)
    return out


def align_htf_to_1h(df_1h: pd.DataFrame, df_4h: pd.DataFrame, df_1d: pd.DataFrame) -> pd.DataFrame:
    """Strictly align ONLY already-closed 4h & 1d candles onto 1h candles (zero look-ahead)."""
    cols_4h = [
        "close_time_ms",
        "ema21_4h",
        "ema50_4h",
        "adx14_4h",
        "atr_pct_4h",
        "atr_pct_rank_4h",
        "trend_spread_4h",
    ]
    cols_1d = [
        "close_time_ms",
        "ema20_1d",
        "ema50_1d",
        "trend_spread_1d",
        "adx14_1d",
        "ema50_slope5d_1d",
        "trend_strength_1d",
    ]
    cols_1d = [c for c in cols_1d if c in df_1d.columns]
    left = df_1h.sort_values("close_time_ms").reset_index(drop=True)
    right_4h = df_4h[cols_4h].sort_values("close_time_ms").reset_index(drop=True)
    right_1d = df_1d[cols_1d].sort_values("close_time_ms").reset_index(drop=True)
    merged = pd.merge_asof(left, right_4h, on="close_time_ms", direction="backward")
    merged = pd.merge_asof(
        merged.sort_values("close_time_ms"),
        right_1d,
        on="close_time_ms",
        direction="backward",
    ).reset_index(drop=True)
    return merged
