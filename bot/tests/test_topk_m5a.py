from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List

import numpy as np
import pandas as pd

from hbot.config import Settings
from hbot.indicators import (
    align_htf_to_1h,
    enrich_1h_entry,
    enrich_4h_context,
    resample_4h_to_1d,
)
from hbot.models import Regime
from hbot.runner import TradingBotRunner
from hbot.strategies.registry import ALL_STRATEGIES, filter_eligible_symbols_at_rows


def _make_bars(start_ms: int, step_ms: int, count: int, base: float = 100.0) -> pd.DataFrame:
    rows: List[Dict[str, Any]] = []
    px = base
    for i in range(count):
        t0 = start_ms + i * step_ms
        t1 = t0 + step_ms - 1
        delta = np.sin(i / 4.0) * 0.6 + 0.15
        o = px
        c = px + delta
        rows.append(
            {
                "open_time_ms": t0,
                "close_time_ms": t1,
                "open": o,
                "high": max(o, c) + 0.35,
                "low": min(o, c) - 0.35,
                "close": c,
                "volume": 100.0 + (i % 7) * 15.0,
                "trades": 50,
            }
        )
        px = c
    return pd.DataFrame(rows)


def test_1d_macro_features_and_zero_lookahead() -> None:
    base_ms = 1_700_000_000_000
    df4h_raw = _make_bars(base_ms, 14_400_000, 420)
    df1h = enrich_1h_entry(_make_bars(base_ms, 3_600_000, 1680))
    df4h = enrich_4h_context(df4h_raw)
    df1d = resample_4h_to_1d(df4h_raw)

    for col in ("adx14_1d", "ema50_slope5d_1d", "trend_strength_1d"):
        assert col in df1d.columns

    last_1d_close = int(df1d.iloc[-1]["close_time_ms"])
    df1d_mod = df1d.copy()
    df1d_mod.loc[df1d_mod.index[-1], "trend_strength_1d"] = 9999.0
    df1d_mod.loc[df1d_mod.index[-1], "adx14_1d"] = 99.0
    df1d_mod.loc[df1d_mod.index[-1], "ema50_slope5d_1d"] = 0.88

    merged = align_htf_to_1h(df1h, df4h, df1d_mod)
    earlier = merged[merged["close_time_ms"] < last_1d_close]
    assert not (earlier["trend_strength_1d"] == 9999.0).any()
    assert not (earlier["adx14_1d"] == 99.0).any()
    assert not (earlier["ema50_slope5d_1d"] == 0.88).any()


def test_h1_donchian_48_enforces_adx_22_by_default() -> None:
    strat = ALL_STRATEGIES["h1_donchian_48"]
    base_ms = 1_700_000_000_000
    rows = []
    for i in range(65):
        rows.append(
            {
                "open_time_ms": base_ms + i * 3_600_000,
                "close_time_ms": base_ms + (i + 1) * 3_600_000 - 1,
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 102.0 if i == 64 else 100.0,
                "atr14": 1.0,
                "trend_spread_1d": 0.02,
                "trend_spread_4h": 0.01,
                "adx14_4h": 19.5,
                "prev_high_48": 101.0,
                "prev_low_48": 99.0,
                "vol_ratio": 1.8,
            }
        )
    df = pd.DataFrame(rows)
    s_default = Settings(_env_file=None, timeframe="1h")
    assert s_default.donchian_min_adx_4h == 22.0
    assert strat.generate_signal(df, 64, "ETH", Regime.TRENDING_UP, s_default) is None

    s_disabled = Settings(_env_file=None, timeframe="1h", donchian_min_adx_4h=0.0)
    sig_off = strat.generate_signal(df, 64, "ETH", Regime.TRENDING_UP, s_disabled)
    assert sig_off is not None and sig_off.strategy == "h1_donchian_48"

    df.loc[64, "adx14_4h"] = 23.0
    sig_pass = strat.generate_signal(df, 64, "ETH", Regime.TRENDING_UP, s_default)
    assert sig_pass is not None and sig_pass.strategy == "h1_donchian_48"


def test_filter_eligible_symbols_topk_macro_and_tiebreak() -> None:
    rows = {
        "LOW_ADX": pd.Series({"adx14_1d": 18.0, "trend_spread_1d": 0.03, "ema50_slope5d_1d": 0.01, "trend_strength_1d": 0.54}),
        "LOW_SP": pd.Series({"adx14_1d": 30.0, "trend_spread_1d": 0.008, "ema50_slope5d_1d": 0.01, "trend_strength_1d": 0.24}),
        "BAD_SLOPE": pd.Series({"adx14_1d": 35.0, "trend_spread_1d": 0.03, "ema50_slope5d_1d": -0.01, "trend_strength_1d": 1.05}),
        "ETH": pd.Series({"adx14_1d": 25.0, "trend_spread_1d": 0.02, "ema50_slope5d_1d": 0.02, "trend_strength_1d": 0.50}),
        "SOL": pd.Series({"adx14_1d": 30.0, "trend_spread_1d": -0.02, "ema50_slope5d_1d": -0.01, "trend_strength_1d": 0.60}),
        "BNB": pd.Series({"adx14_1d": 25.0, "trend_spread_1d": 0.02, "ema50_slope5d_1d": 0.01, "trend_strength_1d": 0.50}),
    }
    regimes = {
        "LOW_ADX": Regime.TRENDING_UP,
        "LOW_SP": Regime.TRENDING_UP,
        "BAD_SLOPE": Regime.TRENDING_UP,
        "ETH": Regime.TRENDING_UP,
        "SOL": Regime.TRENDING_DOWN,
        "BNB": Regime.TRENDING_UP,
    }
    s = Settings(
        _env_file=None,
        top_k_symbols=2,
        macro_min_adx_1d=20.0,
        macro_min_spread_1d=0.010,
        macro_require_1d_slope=True,
    )
    # SOL (0.60) wins #1; ETH & BNB tie at 0.50 -> ETH wins #2 via insertion order
    assert filter_eligible_symbols_at_rows(rows, regimes, s) == ["SOL", "ETH"]

    # Counter-regime mismatch (AI_HYBRID override) drops symbol cleanly
    regimes_mismatch = {**regimes, "ETH": Regime.TRENDING_DOWN}
    assert filter_eligible_symbols_at_rows(rows, regimes_mismatch, s) == ["SOL"]

    # Disabled defaults return all symbols unchanged
    s_off = Settings(_env_file=None)
    assert filter_eligible_symbols_at_rows(rows, regimes, s_off) == list(rows.keys())


def test_find_synchronized_closed_indices_waits_for_lagging_symbol() -> None:
    base_ms = 1_700_000_000_000
    full = _make_bars(base_ms, 3_600_000, 70)
    lagging = full.iloc[:-1].copy()

    runner = TradingBotRunner.__new__(TradingBotRunner)
    runner.settings = Settings(_env_file=None, symbols_raw="ETH,SOL")

    now_ms = int(full.iloc[-1]["close_time_ms"]) + 1000
    assert runner._find_synchronized_closed_indices({"ETH": full, "SOL": lagging}, now_ms) is None

    synced = runner._find_synchronized_closed_indices({"ETH": full, "SOL": full}, now_ms)
    assert synced is not None
    closed_ms, idx_map = synced
    assert closed_ms == int(full.iloc[-1]["close_time_ms"])
    assert idx_map == {"ETH": 69, "SOL": 69}


def test_rule_only_regime_never_calls_gemini() -> None:
    class _ForbiddenAI:
        def detect_regime(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Gemini detect_regime MUST NOT be called in RULE_ONLY mode")

    class _NoopStore:
        enabled = False
        recorded: List[Any] = []

        def fetch_config(self) -> Dict[str, Any]:
            return {}

        def fetch_pending_commands(self) -> List[Any]:
            return []

        def upsert_heartbeat(self, **kwargs: Any) -> None:
            pass

        def record_equity(self, *args: Any, **kwargs: Any) -> None:
            pass

        def record_regime(self, snap: Any) -> None:
            self.recorded.append(snap)

    class _NoopPublic:
        def fetch_all_mids(self) -> Dict[str, float]:
            return {"ETH": 2500.0}

        def fetch_asset_contexts(self) -> Dict[str, Dict[str, float]]:
            return {"ETH": {"funding": 0.0001}}

    class _NoopAdapter:
        def get_equity(self) -> float:
            return 100.0

    class _NoopShadow:
        def evaluate_due(self, datasets: Any) -> List[Any]:
            return []

    base_ms = int(datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    df = _make_bars(base_ms, 3_600_000, 10)
    df["trend_spread_1d"] = 0.02
    df["trend_spread_4h"] = 0.01
    df["atr_pct_rank_4h"] = 0.5
    df["atr_pct_4h"] = 0.01

    runner = TradingBotRunner.__new__(TradingBotRunner)
    runner.settings = Settings(_env_file=None, symbols_raw="ETH", ai_mode="RULE_ONLY", adaptive_mode="STATIC")
    runner.public = _NoopPublic()  # type: ignore[assignment]
    runner.adapter = _NoopAdapter()  # type: ignore[assignment]
    runner.ai = _ForbiddenAI()  # type: ignore[assignment]
    runner.store = _NoopStore()  # type: ignore[assignment]
    runner.shadow = _NoopShadow()  # type: ignore[assignment]
    runner.ai_mode = "RULE_ONLY"
    runner.adaptive_mode = "STATIC"
    runner.is_paused = False
    runner.kill_switch = False
    runner.day_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    runner.day_start_equity = 100.0
    runner.daily_pnl = 0.0
    runner.peak_equity = 100.0
    runner.cumulative_net_pnl = 0.0
    runner.active_position = None
    runner.pending_order = None
    runner.consec_losses = 0
    runner.cooldown_until = None
    runner.last_regime_refresh_ts = 0.0
    runner.regime_map = {"ETH": Regime.RANGING}
    runner.last_processed_bar_ms = 0
    runner._fetch_datasets = lambda: {"ETH": df}  # type: ignore[method-assign]

    runner.run_cycle()
    assert runner.regime_map["ETH"] == Regime.TRENDING_UP
    assert len(runner.store.recorded) == 1
    assert runner.store.recorded[0].source == "RULE_PROXY"
