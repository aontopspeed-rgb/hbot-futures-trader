from __future__ import annotations

from datetime import datetime, timedelta, timezone

from hbot.config import Settings
from hbot.models import AssetMeta, EntryType, Regime, Side, Signal
from hbot.risk import RiskManager, floor_to_decimals, round_price_sigfigs


def _sig(symbol: str = "BTC", entry: float = 50_000.0, sl_pct: float = 0.005) -> Signal:
    sl_dist = entry * sl_pct
    return Signal(
        symbol=symbol,
        side=Side.LONG,
        strategy="vwap_pullback",
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.MAKER_LIMIT,
        entry_price=entry,
        stop_loss=entry - sl_dist,
        tp1_price=entry + sl_dist * 1.15,
        tp2_price=entry + sl_dist * 2.10,
        score=70.0,
        reason="test",
        timestamp_ms=1_700_000_000_000,
    )


def test_100_usd_position_sizing_and_60_40_split():
    s = Settings(timeframe="5m", tp1_close_ratio=0.60)
    rm = RiskManager(s)
    meta = AssetMeta(symbol="BTC", sz_decimals=5, max_leverage=40)
    plan, status = rm.compute_position_size(_sig("BTC", 50_000.0, 0.005), equity=100.0, asset_meta=meta)
    assert status == "OK" and plan is not None
    assert 195.0 <= plan.notional_usd <= 205.0
    assert 39.0 <= plan.margin_usd <= 41.0
    assert abs((plan.qty_tp1 + plan.qty_tp2) - plan.qty_total) < 1e-8
    assert plan.qty_tp1 > plan.qty_tp2
    assert plan.risk_usd <= 1.05


def test_sl_floor_blocks_too_tight_stops():
    s = Settings()
    rm = RiskManager(s)
    btc_meta = AssetMeta(symbol="BTC", sz_decimals=5, max_leverage=40)
    sol_meta = AssetMeta(symbol="SOL", sz_decimals=2, max_leverage=20)
    plan_btc, status_btc = rm.compute_position_size(_sig("BTC", 50_000.0, 0.002), 100.0, btc_meta)
    plan_sol, status_sol = rm.compute_position_size(_sig("SOL", 60.0, 0.0045), 100.0, sol_meta)
    assert plan_btc is None and "SL_TOO_TIGHT" in status_btc
    assert plan_sol is None and "SL_TOO_TIGHT" in status_sol


def test_circuit_breakers():
    s = Settings()
    rm = RiskManager(s)
    now = datetime.now(timezone.utc)
    common = dict(
        equity=100.0,
        day_start_equity=100.0,
        daily_pnl=0.0,
        consec_losses=0,
        cooldown_until=None,
        now=now,
        open_positions_count=0,
        kill_switch=False,
        is_paused=False,
        regime=Regime.TRENDING_UP,
    )
    assert rm.check_can_open(**common)[0] is True
    assert rm.check_can_open(**{**common, "equity": 79.9})[0] is False
    assert rm.check_can_open(**{**common, "daily_pnl": -3.1})[0] is False
    assert rm.check_can_open(**{**common, "open_positions_count": 1})[0] is False
    assert rm.check_can_open(**{**common, "regime": Regime.HIGH_RISK})[0] is False
    assert rm.check_can_open(**{**common, "consec_losses": 3, "cooldown_until": now + timedelta(minutes=30)})[0] is False


def test_precision_helpers():
    assert floor_to_decimals(0.003999, 5) == 0.00399
    assert round_price_sigfigs(49212.345, 5) == 49212.0
    assert round_price_sigfigs(59.6816, 2) == 59.682


def test_env_aliases_bind_symbols_and_active_strategies(monkeypatch):
    monkeypatch.setenv("SYMBOLS", "BTC,ETH")
    monkeypatch.setenv("ACTIVE_STRATEGIES", "h1_pullback_cta")
    s_env = Settings(_env_file=None)
    assert s_env.symbols == ["BTC", "ETH"]
    assert s_env.active_strategies == ["h1_pullback_cta"]

    s_kw = Settings(_env_file=None, symbols_raw="SOL", active_strategies_raw="h1_donchian_48")
    assert s_kw.symbols == ["SOL"]
    assert s_kw.active_strategies == ["h1_donchian_48"]
