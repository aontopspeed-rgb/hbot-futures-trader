from __future__ import annotations

from typing import Optional

import pandas as pd

from hbot.backtest.engine import WalkForwardBacktester
from hbot.config import Settings
from hbot.models import AssetMeta, EntryType, Regime, Side, Signal
from hbot.strategies.base import BaseStrategy


class _SingleShotStrategy(BaseStrategy):
    name = "single_shot"
    allowed_regimes = (Regime.TRENDING_UP, Regime.RANGING)

    def __init__(self, entry_type: EntryType = EntryType.MAKER_LIMIT, sl_pct: float = 0.005):
        self.fired = False
        self.entry_type = entry_type
        self.sl_pct = sl_pct

    def generate_signal(
        self, df: pd.DataFrame, idx: int, symbol: str, regime: Regime, settings: Settings
    ) -> Optional[Signal]:
        if self.fired or idx != 0:
            return None
        self.fired = True
        close = float(df.iloc[idx]["close"])
        sl_dist = close * self.sl_pct
        return Signal(
            symbol=symbol,
            side=Side.LONG,
            strategy=self.name,
            regime=regime,
            entry_type=self.entry_type,
            entry_price=close,
            stop_loss=close - sl_dist,
            tp1_price=close + sl_dist * 1.2,
            tp2_price=close + sl_dist * 2.2,
            score=80.0,
            reason="synthetic",
            timestamp_ms=int(df.iloc[idx]["close_time_ms"]),
            ttl_bars=2,
        )


def _df_from_ohlc(rows):
    base_ms = 1_700_000_000_000
    data = []
    for i, (o, h, l, c) in enumerate(rows):
        t0 = base_ms + i * 300_000
        data.append(
            {
                "open_time_ms": t0,
                "close_time_ms": t0 + 299_999,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 100.0,
                "ema21_15m": 100.0,
                "ema50_15m": 99.0,
                "adx14_15m": 25.0,
                "atr_pct_15m": 0.002,
                "atr_pct_rank_15m": 0.5,
                "trend_spread_15m": 0.005,
            }
        )
    return pd.DataFrame(data)


def test_partial_tp1_then_be_stop():
    # Bar 0: signal at 100.0 (SL=99.5, TP1=100.6, TP2=101.1)
    # Bar 1: maker limit fills at 100.0
    # Bar 2: hits TP1 (100.65) -> closes 60%, moves SL to 100.08
    # Bar 3: drops to 100.0 -> exits remaining 40% at BE_STOP (~100.08)
    df = _df_from_ohlc([
        (100.0, 100.1, 99.9, 100.0),
        (100.0, 100.1, 99.95, 100.05),
        (100.1, 100.65, 100.05, 100.55),
        (100.5, 100.55, 99.99, 100.1),
    ])
    bt = WalkForwardBacktester(Settings(timeframe="5m"), {"BTC": AssetMeta("BTC", 5, 40)})
    res = bt.run(label="tp1_be", datasets={"BTC": df}, strategies=[_SingleShotStrategy()])
    assert res.trades_count == 1
    tr = res.trades[0]
    assert tr["tp1_hit"] is True
    assert tr["exit_reason"] == "BE_STOP"
    assert tr["net_pnl"] > 0.50


def test_conservative_sl_checked_before_tp1_same_bar():
    # Bar 2 sweeps both SL (99.4) and TP1 (100.8): conservative engine MUST hit SL first.
    df = _df_from_ohlc([
        (100.0, 100.1, 99.9, 100.0),
        (100.0, 100.05, 99.95, 100.0),
        (100.0, 100.85, 99.35, 100.5),
    ])
    bt = WalkForwardBacktester(Settings(timeframe="5m"), {"BTC": AssetMeta("BTC", 5, 40)})
    res = bt.run(label="sl_first", datasets={"BTC": df}, strategies=[_SingleShotStrategy()])
    assert res.trades_count == 1
    assert res.trades[0]["exit_reason"] == "SL"
    assert res.trades[0]["net_pnl"] < -0.95


def test_time_stop_exits_after_60_minutes():
    rows = [(100.0, 100.1, 99.9, 100.0)] * 16
    df = _df_from_ohlc(rows)
    s = Settings(timeframe="5m", time_stop_minutes=60)
    bt = WalkForwardBacktester(s, {"BTC": AssetMeta("BTC", 5, 40)})
    res = bt.run(label="time_stop", datasets={"BTC": df}, strategies=[_SingleShotStrategy()], bar_minutes=5)
    assert res.trades_count == 1
    assert res.trades[0]["exit_reason"] == "TIME_STOP"
    assert res.trades[0]["hold_minutes"] >= 55.0


def test_lighter_zero_fee_profile_and_trailing_stop():
    # Bar 0: signal at 100.0 (SL=99.2, TP1=100.96, TP2=101.76) with 0.8% SL (above 15m 0.6% floor)
    # Bar 1: maker fill at 100.0
    # Bar 2: hits TP1 (101.10), end-of-bar trail raises SL to high - 1.5*atr (101.10 - 0.15 = 100.95)
    # Bar 3: pulls back to 100.80 -> exits runner at ~100.95 with ZERO fees on Lighter
    df = _df_from_ohlc([
        (100.0, 100.1, 99.9, 100.0),
        (100.0, 100.05, 99.95, 100.0),
        (100.1, 101.10, 100.05, 101.00),
        (100.9, 100.95, 100.80, 100.85),
    ])
    df["atr14"] = 0.10
    s = Settings(timeframe="15m", exchange_venue="lighter", time_stop_minutes=480, runner_trail_atr_mult=1.5)
    bt = WalkForwardBacktester(s, {"BTC": AssetMeta("BTC", 5, 40)})
    res = bt.run(
        label="lighter_trail",
        datasets={"BTC": df},
        strategies=[_SingleShotStrategy(sl_pct=0.008)],
        bar_minutes=15,
        runner_trail_atr_mult=1.5,
    )
    assert res.trades_count == 1
    assert res.venue == "lighter"
    assert res.total_fee_usd == 0.0
    assert res.trades[0]["tp1_hit"] is True
    assert res.trades[0]["net_pnl"] > 0.90


def test_end_of_test_uses_last_bar_in_window_not_future_df_tail():
    # Window ends at bar 2 (close=100.0). Bar 3 spikes to 200.0 (outside end_ms).
    # END_OF_TEST MUST close at bar 2 (~100.0), NOT leak bar 3's 200.0!
    df = _df_from_ohlc([
        (100.0, 100.1, 99.9, 100.0),
        (100.0, 100.1, 99.95, 100.0),
        (100.0, 100.1, 99.9, 100.0),
        (100.0, 200.0, 100.0, 200.0),
    ])
    end_ms = int(df.iloc[2]["open_time_ms"])
    bt = WalkForwardBacktester(Settings(timeframe="5m"), {"BTC": AssetMeta("BTC", 5, 40)})
    res = bt.run(
        label="window_bound",
        datasets={"BTC": df},
        strategies=[_SingleShotStrategy()],
        end_ms=end_ms,
    )
    assert res.trades_count == 1
    assert res.trades[0]["exit_reason"] == "END_OF_TEST"
    assert res.trades[0]["avg_exit_price"] == 100.0
