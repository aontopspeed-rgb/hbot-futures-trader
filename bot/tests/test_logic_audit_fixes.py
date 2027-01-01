from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

import hbot.runner as runner_mod
from hbot.adapters.paper import PaperAdapter
from hbot.adaptive.tactical_ai import TacticalPlan
from hbot.ai.shadow_tracker import ShadowTracker
from hbot.backtest.engine import WalkForwardBacktester
from hbot.config import Settings
from hbot.indicators import (
    align_htf_to_1h,
    enrich_1h_entry,
    enrich_4h_context,
    resample_4h_to_1d,
)
from hbot.integrations.telegram_notify import TelegramNotifier
from hbot.models import AssetMeta, EntryType, Regime, Side, Signal
from hbot.strategies.base import BaseStrategy


class _FakePublicData:
    def __init__(self, mids: Optional[Dict[str, float]] = None, df: Optional[pd.DataFrame] = None):
        self.mids = mids or {"BTC": 100.0}
        self.df = df

    def fetch_meta(self) -> Dict[str, AssetMeta]:
        return {"BTC": AssetMeta("BTC", 5, 40)}

    def fetch_all_mids(self) -> Dict[str, float]:
        return dict(self.mids)

    def fetch_asset_contexts(self) -> Dict[str, Dict[str, float]]:
        return {"BTC": {"funding": 0.0001}}

    def fetch_candles(self, symbol: str, interval: str, lookback_days: float) -> pd.DataFrame:
        return self.df.copy()


class _FakeStore:
    def __init__(
        self,
        *,
        enabled: bool = False,
        heartbeat: Optional[Dict[str, Any]] = None,
        open_position: Optional[Dict[str, Any]] = None,
        recent_trades: Optional[List[Dict[str, Any]]] = None,
        peak_equity: Optional[float] = None,
    ):
        self.enabled = enabled
        self._heartbeat = heartbeat
        self._open_position = open_position
        self._recent_trades = recent_trades or []
        self._peak_equity = peak_equity
        self.updated_positions: List[tuple[Any, str]] = []
        self.inserted_positions: List[Any] = []
        self.shadow_evals: List[Any] = []
        self.ai_decisions: List[tuple[Any, bool]] = []

    def fetch_config(self) -> Optional[Dict[str, Any]]:
        return None

    def update_config(self, patch: Dict[str, Any]) -> None:
        return None

    def fetch_pending_commands(self) -> List[Dict[str, Any]]:
        return []

    def resolve_command(self, cmd_id: int, status: str, result_text: str) -> None:
        return None

    def upsert_heartbeat(self, **kwargs: Any) -> None:
        return None

    def record_regime(self, snap: Any) -> None:
        return None

    def record_equity(self, *args: Any, **kwargs: Any) -> None:
        return None

    def insert_position(self, pos: Any) -> int:
        pos.db_id = len(self.inserted_positions) + 1
        self.inserted_positions.append(pos)
        return pos.db_id

    def update_position(self, pos: Any, status: str = "OPEN") -> None:
        self.updated_positions.append((pos.stop_loss, status))

    def insert_trade(self, trade: Any) -> int:
        return 1

    def insert_ai_decision(self, decision: Any, executed: bool, trade_id: Optional[int] = None) -> int:
        self.ai_decisions.append((decision, executed))
        return len(self.ai_decisions)

    def insert_shadow_eval(self, ev: Any) -> None:
        self.shadow_evals.append(ev)

    def fetch_heartbeat(self) -> Optional[Dict[str, Any]]:
        return self._heartbeat

    def fetch_open_position(self) -> Optional[Dict[str, Any]]:
        return self._open_position

    def fetch_recent_trades(self, limit: int = 50) -> List[Dict[str, Any]]:
        return list(self._recent_trades[-limit:])

    def fetch_peak_equity(self) -> Optional[float]:
        return self._peak_equity


class _FakeTelegram:
    def __init__(self, settings: Settings):
        self.sent: List[str] = []

    def send(self, text: str) -> bool:
        self.sent.append(text)
        return True


class _FakeBrain:
    def __init__(self, settings: Settings):
        self.enabled = False

    def detect_regime(self, symbol: str, metrics: Dict[str, Any], fallback: Regime) -> Any:
        return SimpleNamespace(
            symbol=symbol,
            regime=Regime.TRENDING_UP,
            confidence=0.8,
            source="RULE_PROXY",
            summary_th="ok",
            metrics=metrics,
        )


def _make_1h_df(count: int = 72, base_ms: int = 1_704_067_200_000, atr_rank_4h: float = 0.5) -> pd.DataFrame:
    rows = []
    px = 100.0
    for i in range(count):
        t0 = base_ms + i * 3_600_000
        rows.append(
            {
                "open_time_ms": t0,
                "close_time_ms": t0 + 3_599_999,
                "open": px,
                "high": px + 0.5,
                "low": px - 0.5,
                "close": px,
                "volume": 100.0,
                "trades": 10,
                "ema21": px - 0.1,
                "ema50": px - 0.5,
                "rsi14": 50.0,
                "atr14": 0.45,
                "atr_pct_4h": 0.01,
                "atr_pct_rank_4h": atr_rank_4h,
                "adx14_4h": 25.0,
                "trend_spread_4h": 0.005,
                "trend_spread_1d": 0.01,
            }
        )
    return pd.DataFrame(rows)


def _build_runner(
    monkeypatch,
    settings: Settings,
    df: pd.DataFrame,
    mids: Dict[str, float],
    store: Optional[_FakeStore] = None,
):
    fake_store = store or _FakeStore(enabled=False)
    fake_pub = _FakePublicData(mids=mids, df=df)
    monkeypatch.setattr(runner_mod, "HyperliquidPublicData", lambda testnet=False: fake_pub)
    monkeypatch.setattr(runner_mod, "SupabaseStore", lambda s: fake_store)
    monkeypatch.setattr(runner_mod, "TelegramNotifier", _FakeTelegram)
    monkeypatch.setattr(runner_mod, "GeminiBrain", _FakeBrain)
    monkeypatch.setattr(runner_mod.TradingBotRunner, "_fetch_datasets", lambda self: {"BTC": fake_pub.df.copy()})
    runner = runner_mod.TradingBotRunner(settings)
    return runner, fake_pub, fake_store


def test_resample_4h_to_1d_incomplete_final_day_does_not_leak():
    assert resample_4h_to_1d(pd.DataFrame()).columns.tolist() == [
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

    day1_ms = int(datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    # 2 full days (12 x 4h bars) + 2 bars of day 3 (incomplete UTC day)
    rows_4h = []
    px = 100.0
    for i in range(14):
        t0 = day1_ms + i * 14_400_000
        close_px = 500.0 if i >= 12 else px + i
        rows_4h.append(
            {
                "open_time_ms": t0,
                "close_time_ms": t0 + 14_399_999,
                "open": px,
                "high": close_px + 1.0,
                "low": px - 1.0,
                "close": close_px,
                "volume": 100.0,
                "trades": 10,
            }
        )
    df4h = pd.DataFrame(rows_4h)
    daily = resample_4h_to_1d(df4h)
    day3_start = day1_ms + 2 * 86_400_000
    day3_end = day3_start + 86_400_000 - 1
    assert int(daily.iloc[-1]["close_time_ms"]) == day3_end

    # Spike day 3 indicator and confirm midday 1h bar on day 3 cannot see it
    daily.loc[daily.index[-1], "trend_spread_1d"] = 999.0
    rows_1h = [
        {
            "open_time_ms": day1_ms + h * 3_600_000,
            "close_time_ms": day1_ms + (h + 1) * 3_600_000 - 1,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": 50.0,
            "trades": 5,
        }
        for h in range(60)  # ends at day 3 12:00 UTC
    ]
    merged = align_htf_to_1h(enrich_1h_entry(pd.DataFrame(rows_1h)), enrich_4h_context(df4h), daily)
    assert not (merged["trend_spread_1d"] == 999.0).any()


def test_paper_pending_maker_limit_waits_for_pullback_and_expires(monkeypatch):
    df = _make_1h_df(70)
    df.loc[df.index[-1], ["open", "high", "low", "close"]] = [100.8, 101.2, 100.4, 101.0]
    settings = Settings(
        _env_file=None,
        exchange_mode="paper",
        timeframe="1h",
        ai_mode="RULE_ONLY",
        adaptive_mode="STATIC",
        symbols_raw="BTC",
        active_strategies_raw="h1_pullback_cta",
    )
    runner, pub, _ = _build_runner(monkeypatch, settings, df, mids={"BTC": 101.0})

    class _MakerStrat(BaseStrategy):
        name = "h1_pullback_cta"
        allowed_regimes = (Regime.TRENDING_UP,)

        def generate_signal(self, df_in, idx, symbol, regime, st):
            return Signal(
                symbol="BTC",
                side=Side.LONG,
                strategy=self.name,
                regime=Regime.TRENDING_UP,
                entry_type=EntryType.MAKER_LIMIT,
                entry_price=100.0,
                stop_loss=99.0,
                tp1_price=101.8,
                tp2_price=108.0,
                score=80.0,
                reason="test",
                timestamp_ms=int(df_in.iloc[idx]["close_time_ms"]),
                ttl_bars=2,
            )

    monkeypatch.setattr(runner_mod, "select_strategies_for_regime", lambda r, names: [_MakerStrat()])

    # Cycle 1: market above entry -> queued, NOT filled immediately
    runner.run_cycle()
    assert runner.active_position is None
    assert runner.pending_order is not None
    assert runner.pending_order.signal.entry_price == 100.0

    # Cycle 2: price still above limit -> remains pending
    pub.mids["BTC"] = 100.5
    runner.run_cycle()
    assert runner.active_position is None
    assert runner.pending_order is not None

    # Cycle 3: price dips to 99.9 -> fills at Maker entry_price 100.0
    pub.mids["BTC"] = 99.9
    runner.run_cycle()
    assert runner.pending_order is None
    assert runner.active_position is not None
    assert runner.active_position.entry_price == 100.0

    # Expiration test on a fresh runner
    runner2, pub2, _ = _build_runner(monkeypatch, settings, df, mids={"BTC": 101.0})
    runner2.run_cycle()
    assert runner2.pending_order is not None
    runner2.pending_order.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    pub2.mids["BTC"] = 102.0
    runner2.run_cycle()
    assert runner2.pending_order is None
    assert runner2.active_position is None


def test_bandit_demoted_strategy_recovers_via_shadow_tracker_in_runner(monkeypatch):
    base_df = _make_1h_df(70)
    settings = Settings(
        _env_file=None,
        exchange_mode="paper",
        timeframe="1h",
        ai_mode="RULE_ONLY",
        adaptive_mode="APPROVAL_REQUIRED",
        symbols_raw="BTC",
        active_strategies_raw="h1_pullback_cta",
    )
    runner, pub, store = _build_runner(monkeypatch, settings, base_df, mids={"BTC": 100.0})
    for _ in range(6):
        runner.bandit.record_live("h1_pullback_cta", -1.0)
    assert runner.bandit.is_shadow_only("h1_pullback_cta") is True

    # Emit 4 distinct winning signals and let 24h bars resolve them via ShadowTracker
    def _sig_for(ts_ms: int) -> Signal:
        return Signal(
            symbol="BTC",
            side=Side.LONG,
            strategy="h1_pullback_cta",
            regime=Regime.TRENDING_UP,
            entry_type=EntryType.MAKER_LIMIT,
            entry_price=100.0,
            stop_loss=99.0,
            tp1_price=101.8,
            tp2_price=105.0,
            score=80.0,
            reason="recovery",
            timestamp_ms=ts_ms,
            ttl_bars=2,
        )

    class _SeqStrat(BaseStrategy):
        name = "h1_pullback_cta"
        allowed_regimes = (Regime.TRENDING_UP,)

        def generate_signal(self, df_in, idx, symbol, regime, st):
            return _sig_for(int(df_in.iloc[idx]["close_time_ms"]))

    monkeypatch.setattr(runner_mod, "select_strategies_for_regime", lambda r, names: [_SeqStrat()])
    runner.run_cycle()
    assert runner.active_position is None
    assert len(runner.shadow.pending) == 1
    assert runner.shadow.pending[0].source == "BANDIT_DEMOTED"

    # Enqueue 3 more unique winning shadow signals and append 25 bullish 1h bars
    base_ts = int(base_df.iloc[-2]["close_time_ms"])
    for k in range(1, 4):
        runner.shadow.enqueue(None, _sig_for(base_ts - k * 3_600_000), source="BANDIT_DEMOTED")
    assert len(runner.shadow.pending) == 4

    last_open = int(base_df.iloc[-1]["open_time_ms"])
    future_rows = []
    for i in range(1, 27):
        t0 = last_open + i * 3_600_000
        future_rows.append(
            {
                "open_time_ms": t0,
                "close_time_ms": t0 + 3_599_999,
                "open": 100.0,
                "high": 106.0,
                "low": 99.8,
                "close": 105.5,
                "volume": 100.0,
                "trades": 10,
                "ema21": 100.0,
                "ema50": 99.0,
                "rsi14": 55.0,
                "atr14": 0.4,
                "atr_pct_4h": 0.01,
                "atr_pct_rank_4h": 0.5,
                "adx14_4h": 25.0,
                "trend_spread_4h": 0.005,
                "trend_spread_1d": 0.01,
            }
        )
    pub.df = pd.concat([base_df, pd.DataFrame(future_rows)], ignore_index=True)
    runner.run_cycle()
    assert runner.bandit.is_shadow_only("h1_pullback_cta") is False
    assert store.shadow_evals == []

    # Verify ShadowTracker ignores unfilled MAKER_LIMIT orders
    sh = ShadowTracker(settings, horizon_bars=4)
    unfilled_sig = _sig_for(base_ts)
    sh.enqueue(99, unfilled_sig, source="AI_REJECT")
    unfilled_df = pd.DataFrame(
        [
            {
                "open_time_ms": base_ts + i * 3_600_000,
                "high": 104.0,
                "low": 101.0,
                "close": 103.0,
                "atr14": 0.4,
            }
            for i in range(1, 6)
        ]
    )
    assert sh.evaluate_due({"BTC": unfilled_df}) == []


def test_adaptive_scaler_preserves_rr_and_clamps_sl_floor(monkeypatch):
    df = _make_1h_df(70, atr_rank_4h=0.10)  # LOW_VOL -> sl_mult_adj = 0.92
    settings = Settings(
        _env_file=None,
        exchange_mode="paper",
        timeframe="1h",
        ai_mode="RULE_ONLY",
        adaptive_mode="APPROVAL_REQUIRED",
        symbols_raw="BTC",
        active_strategies_raw="h1_donchian_48",
    )
    runner, _, _ = _build_runner(monkeypatch, settings, df, mids={"BTC": 100.0})
    assert runner._strategy_defaults("h1_donchian_48") == (2.2, 1.8, 2.5)
    assert runner._strategy_defaults("h1_pullback_cta") == (1.8, 1.8, 2.2)

    class _TightEdgeStrat(BaseStrategy):
        name = "h1_donchian_48"
        allowed_regimes = (Regime.TRENDING_UP,)

        def generate_signal(self, df_in, idx, symbol, regime, st):
            return Signal(
                symbol="BTC",
                side=Side.LONG,
                strategy=self.name,
                regime=Regime.TRENDING_UP,
                entry_type=EntryType.MAKER_LIMIT,
                entry_price=100.0,
                stop_loss=99.19,  # 0.81%: * 0.92 would be 0.745% < 0.80% floor without clamp!
                tp1_price=100.0 + 0.81 * 1.8,
                tp2_price=106.0,
                score=90.0,
                reason="edge",
                timestamp_ms=int(df_in.iloc[idx]["close_time_ms"]),
                ttl_bars=2,
            )

    monkeypatch.setattr(runner_mod, "select_strategies_for_regime", lambda r, names: [_TightEdgeStrat()])
    runner.run_cycle()
    pos = runner.active_position
    assert pos is not None
    sl_dist = pos.entry_price - pos.stop_loss
    assert abs(sl_dist - 0.80) < 1e-6
    rr = (pos.tp1_price - pos.entry_price) / sl_dist
    assert abs(rr - 1.8) < 1e-6


def test_paper_trailing_stop_updates_once_per_closed_bar_and_syncs_store(monkeypatch):
    df = _make_1h_df(70)
    settings = Settings(
        _env_file=None,
        exchange_mode="paper",
        timeframe="1h",
        ai_mode="RULE_ONLY",
        adaptive_mode="APPROVAL_REQUIRED",
        symbols_raw="BTC",
    )
    runner, _, store = _build_runner(monkeypatch, settings, df, mids={"BTC": 105.5})
    now = datetime.now(timezone.utc)
    opened_ms = int((now - timedelta(hours=3)).timestamp() * 1000)
    bar1_close = opened_ms + 3_600_000
    bar2_close = opened_ms + 7_200_000

    runner.active_position = runner_mod.Position(
        symbol="BTC",
        side=Side.LONG,
        strategy="h1_pullback_cta",
        ai_mode=runner_mod.AIMode.RULE_ONLY,
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.MAKER_LIMIT,
        entry_price=100.0,
        qty_initial=0.1,
        qty_remaining=0.055,
        notional_usd=10.0,
        margin_usd=2.0,
        leverage=5,
        stop_loss=100.10,
        tp1_price=102.0,
        tp2_price=120.0,
        opened_at=datetime.fromtimestamp(opened_ms / 1000.0, tz=timezone.utc),
        time_stop_at=now + timedelta(hours=10),
        tp1_filled=True,
        be_moved=True,
    )
    runner.active_trail_mult = 2.0
    runner.last_trail_bar_ms = opened_ms

    t1_now = datetime.fromtimestamp((bar1_close + 1_800_000) / 1000.0, tz=timezone.utc)
    t2_now = datetime.fromtimestamp((bar2_close + 1_800_000) / 1000.0, tz=timezone.utc)

    df_t1 = pd.DataFrame(
        [
            {"close_time_ms": bar1_close, "high": 106.0, "low": 102.0, "atr14": 1.0},
            {"close_time_ms": bar1_close + 3_600_000, "high": 106.5, "low": 104.5, "atr14": 1.0},
        ]
    )
    runner._manage_paper_position(105.5, df_t1, t1_now)
    assert runner.active_position.stop_loss == 104.0
    assert len(store.updated_positions) == 1

    # Same closed bar timestamp with higher wick MUST NOT re-advance trailing stop
    df_t1_changed = df_t1.copy()
    df_t1_changed.loc[0, "high"] = 108.0
    runner._manage_paper_position(107.0, df_t1_changed, t1_now)
    assert runner.active_position.stop_loss == 104.0
    assert len(store.updated_positions) == 1

    # Next closed bar DOES advance trailing stop and syncs to Supabase
    df_t2 = pd.DataFrame(
        [
            {"close_time_ms": bar2_close, "high": 108.0, "low": 105.0, "atr14": 1.0},
            {"close_time_ms": bar2_close + 3_600_000, "high": 108.5, "low": 106.0, "atr14": 1.0},
        ]
    )
    runner._manage_paper_position(107.0, df_t2, t2_now)
    assert runner.active_position.stop_loss == 106.0
    assert len(store.updated_positions) == 2


def test_runner_restores_paper_equity_open_position_and_bandit_from_store(monkeypatch):
    now = datetime.now(timezone.utc)
    recent_trades = [
        {
            "strategy": "h1_donchian_48",
            "net_pnl": -1.0,
            "closed_at": (now - timedelta(minutes=60 - i * 10)).isoformat(),
        }
        for i in range(6)
    ]
    open_row = {
        "id": 77,
        "symbol": "BTC",
        "side": "LONG",
        "strategy": "h1_pullback_cta",
        "ai_mode": "AI_HYBRID",
        "entry_price": 50000.0,
        "current_price": 52000.0,
        "qty_initial": 0.004,
        "qty_remaining": 0.0022,
        "notional_usd": 200.0,
        "margin_usd": 40.0,
        "leverage": 5,
        "stop_loss": 50050.0,
        "tp1_price": 51800.0,
        "tp2_price": 58000.0,
        "tp1_filled": True,
        "be_moved": True,
        "opened_at": (now - timedelta(hours=2)).isoformat(),
        "time_stop_at": (now - timedelta(hours=2)).isoformat(),
    }
    store = _FakeStore(
        enabled=True,
        heartbeat={"exchange_mode": "paper", "current_equity": 112.40},
        open_position=open_row,
        recent_trades=recent_trades,
        peak_equity=120.00,
    )
    settings = Settings(_env_file=None, exchange_mode="paper", timeframe="1h", symbols_raw="BTC")
    runner, _, _ = _build_runner(monkeypatch, settings, _make_1h_df(70), mids={"BTC": 52000.0}, store=store)

    assert isinstance(runner.adapter, PaperAdapter)
    assert runner.adapter.get_equity() == 112.40
    assert runner.peak_equity == 120.00
    assert runner.consec_losses == 6
    assert runner.cooldown_until is not None
    assert runner.daily_pnl == -6.0
    assert runner.bandit.is_shadow_only("h1_donchian_48") is True
    assert runner.active_position is not None
    assert runner.active_position.db_id == 77
    assert runner.active_position.tp1_filled is True
    assert runner.active_position.realized_gross_pnl > 0.0
    assert runner.active_position.fees_paid_usd > 0.0


def test_telegram_escapes_html_and_falls_back_on_400(monkeypatch):
    calls: List[Dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, code: int):
            self.status_code = code

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class _FakeClient:
        def __init__(self, timeout: float = 8.0):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url: str, json: Dict[str, Any]) -> _FakeResp:
            calls.append(json)
            return _FakeResp(400 if len(calls) == 1 else 200)

    monkeypatch.setattr("hbot.integrations.telegram_notify.httpx.Client", _FakeClient)
    notifier = TelegramNotifier(
        Settings(_env_file=None, telegram_bot_token="tok", telegram_chat_id="123")
    )
    ok = notifier.send("<b>Alert</b> RSI < 40 & > 20")
    assert ok is True
    assert len(calls) == 2
    assert calls[0]["parse_mode"] == "HTML"
    assert "parse_mode" not in calls[1]
    assert calls[1]["text"] == "Alert RSI < 40 & > 20"

    # Verify runner escapes AI thesis HTML characters
    df = _make_1h_df(70)
    settings = Settings(
        _env_file=None,
        exchange_mode="paper",
        timeframe="1h",
        ai_mode="AI_HYBRID",
        adaptive_mode="APPROVAL_REQUIRED",
        symbols_raw="BTC",
        active_strategies_raw="h1_pullback_cta",
    )
    runner, _, _ = _build_runner(monkeypatch, settings, df, mids={"BTC": 100.0})

    class _SigStrat(BaseStrategy):
        name = "h1_pullback_cta"
        allowed_regimes = (Regime.TRENDING_UP,)

        def generate_signal(self, df_in, idx, symbol, regime, st):
            return Signal(
                symbol="BTC",
                side=Side.LONG,
                strategy=self.name,
                regime=Regime.TRENDING_UP,
                entry_type=EntryType.MAKER_LIMIT,
                entry_price=100.0,
                stop_loss=99.0,
                tp1_price=101.8,
                tp2_price=108.0,
                score=80.0,
                reason="test",
                timestamp_ms=int(df_in.iloc[idx]["close_time_ms"]),
            )

    monkeypatch.setattr(runner_mod, "select_strategies_for_regime", lambda r, names: [_SigStrat()])
    monkeypatch.setattr(
        runner.tactical,
        "evaluate",
        lambda *a, **kw: TacticalPlan(
            action="SKIP",
            confidence=0.8,
            risk_multiplier=1.0,
            sl_atr_mult=1.8,
            tp1_rr=1.8,
            trail_atr_mult=2.2,
            thesis_th="RSI < 38 & Volume > avg",
            latency_ms=10,
            model_name="gemini-3.5-flash-lite",
        ),
    )
    runner.run_cycle()
    assert runner.tg.sent
    assert html.escape("RSI < 38 & Volume > avg") in runner.tg.sent[-1]


def test_backtest_bandit_shadow_has_no_future_lookahead():
    base_ms = 1_704_067_200_000
    rows = []
    px = 100.0
    for i in range(60):
        t0 = base_ms + i * 3_600_000
        # Alternating bars so losses trigger Bandit demotion quickly
        drop = 2.0 if i % 2 == 1 else 0.0
        rows.append(
            {
                "open_time_ms": t0,
                "close_time_ms": t0 + 3_599_999,
                "open": px,
                "high": px + 0.5,
                "low": px - drop - 0.1,
                "close": px - (0.05 if i % 2 == 0 else 0.1),
                "volume": 100.0,
                "atr14": 0.5,
                "ema21_15m": 100.0,
                "ema50_15m": 99.0,
                "adx14_15m": 25.0,
                "atr_pct_15m": 0.002,
                "atr_pct_rank_15m": 0.5,
                "trend_spread_15m": 0.005,
                "atr_pct_rank_4h": 0.5,
            }
        )
    df_full = pd.DataFrame(rows)
    cut_idx = 30
    cut_ms = int(df_full.iloc[cut_idx]["open_time_ms"])
    df_trunc = df_full.iloc[: cut_idx + 1].copy()
    # Huge future spike AFTER cut_ms MUST NOT affect any shadow resolution up to cut_ms
    df_spiked = df_full.copy()
    df_spiked.loc[cut_idx + 1 :, ["high", "low", "close"]] = 5000.0

    class _AlwaysFire(BaseStrategy):
        name = "always_fire"
        allowed_regimes = (Regime.TRENDING_UP, Regime.RANGING)

        def generate_signal(self, df_in, idx, symbol, regime, st):
            c = float(df_in.loc[idx, "close"])
            return Signal(
                symbol=symbol,
                side=Side.LONG,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.TAKER_MARKET,
                entry_price=c,
                stop_loss=c * 0.99,
                tp1_price=c * 1.018,
                tp2_price=c * 1.05,
                score=80.0,
                reason="test",
                timestamp_ms=int(df_in.loc[idx, "close_time_ms"]),
            )

    settings = Settings(_env_file=None, timeframe="1h", time_stop_minutes=0)
    meta = {"BTC": AssetMeta("BTC", 5, 40)}
    r_trunc = WalkForwardBacktester(settings, meta).run(
        label="trunc",
        datasets={"BTC": df_trunc},
        strategies=[_AlwaysFire()],
        end_ms=cut_ms,
        bar_minutes=60,
        adaptive=True,
    )
    r_spiked = WalkForwardBacktester(settings, meta).run(
        label="spiked",
        datasets={"BTC": df_spiked},
        strategies=[_AlwaysFire()],
        end_ms=cut_ms,
        bar_minutes=60,
        adaptive=True,
    )
    assert r_trunc.trades == r_spiked.trades
    assert r_trunc.end_equity == r_spiked.end_equity
    assert r_trunc.signals_generated == r_spiked.signals_generated
