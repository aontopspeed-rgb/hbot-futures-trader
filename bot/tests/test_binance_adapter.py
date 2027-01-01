from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Tuple
from urllib.parse import parse_qs, urlparse

import httpx
import pandas as pd
import pytest

from hbot.adapters.binance import BinanceFuturesAdapter
from hbot.config import Settings
from hbot.data.binance_data import BinanceFuturesPublicData, decimals_from_step
from hbot.models import (
    AssetMeta,
    EntryType,
    Position,
    PositionSizePlan,
    Regime,
    Side,
    Signal,
)
from hbot.risk import RiskManager, round_price_to_tick
from hbot.runner import PendingMakerOrder, TradingBotRunner


def _make_meta_map() -> Dict[str, AssetMeta]:
    return {
        "BTC": AssetMeta("BTC", sz_decimals=3, max_leverage=20, min_notional=50.0, price_decimals=1, tick_size=0.1, min_qty=0.001),
        "ETH": AssetMeta("ETH", sz_decimals=3, max_leverage=20, min_notional=20.0, price_decimals=2, tick_size=0.01, min_qty=0.001),
        "SOL": AssetMeta("SOL", sz_decimals=2, max_leverage=20, min_notional=5.0, price_decimals=2, tick_size=0.01, min_qty=0.01),
    }


def _make_settings(**overrides: Any) -> Settings:
    defaults: Dict[str, Any] = {
        "exchange_venue": "binance",
        "exchange_mode": "testnet",
        "timeframe": "1h",
        "ai_mode": "RULE_ONLY",
        "adaptive_mode": "STATIC",
        "symbols_raw": "ETH,SOL",
        "binance_api_key": "test_key_abc",
        "binance_api_secret": "test_secret_xyz",
        "binance_quote_asset": "USDT",
        "initial_capital": 100.0,
        "equity_floor_usd": 80.0,
        "leverage": 5,
        "risk_per_trade_pct": 0.01,
        "tp1_close_ratio": 0.45,
        "be_fee_buffer_pct": 0.0010,
        "time_stop_minutes": 0,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _dummy_df(last_high: float = 2580.0, last_low: float = 2510.0, atr14: float = 20.0, close_ms: int = 1_790_000_000_000) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"open_time_ms": close_ms - 7_200_000, "close_time_ms": close_ms - 3_600_001, "open": 2500.0, "high": 2540.0, "low": 2490.0, "close": 2520.0, "atr14": atr14},
            {"open_time_ms": close_ms - 3_600_000, "close_time_ms": close_ms, "open": 2520.0, "high": last_high, "low": last_low, "close": 2560.0, "atr14": atr14},
            {"open_time_ms": close_ms + 1, "close_time_ms": close_ms + 3_600_000, "open": 2560.0, "high": 2590.0, "low": 2550.0, "close": 2585.0, "atr14": atr14},
        ]
    )


class _DummyStore:
    enabled = False

    def __init__(self) -> None:
        self.updated_positions: List[Tuple[str, str, float, bool]] = []
        self.trades: List[Any] = []
        self.inserted_positions: List[Any] = []
        self.ai_decisions: List[Any] = []

    def update_position(self, pos: Position, status: str = "OPEN") -> None:
        self.updated_positions.append((pos.symbol, status, pos.stop_loss, pos.tp1_filled))

    def insert_trade(self, trade: Any) -> None:
        self.trades.append(trade)

    def insert_position(self, pos: Position) -> int:
        self.inserted_positions.append(pos)
        pos.db_id = 42
        return 42

    def insert_ai_decision(self, dec: Any, executed: bool = False) -> int:
        self.ai_decisions.append((dec, executed))
        return 7


class _DummyTG:
    def __init__(self) -> None:
        self.messages: List[str] = []

    def send(self, text: str) -> None:
        self.messages.append(text)


def test_no_circular_import_engine_before_adaptive() -> None:
    proc = subprocess.run(
        [sys.executable, "-c", "import hbot.backtest.engine; import hbot.adaptive"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"


def test_decimals_from_step_and_tick_rounding() -> None:
    assert decimals_from_step("0.001000") == 3
    assert decimals_from_step("0.01") == 2
    assert decimals_from_step("0.10") == 1
    assert decimals_from_step("1") == 0

    meta_map = _make_meta_map()
    assert round_price_to_tick(95123.46, meta_map["BTC"]) == 95123.5
    assert round_price_to_tick(2512.346, meta_map["ETH"]) == 2512.35
    assert round_price_to_tick(145.674, meta_map["SOL"]) == 145.67


def test_risk_manager_binance_min_notional_and_split_guards() -> None:
    settings = _make_settings(symbols_raw="BTC,ETH,SOL")
    rm = RiskManager(settings)
    meta_map = _make_meta_map()

    # $100 equity, BTC SL=2.5% -> raw notional $40 -> floored to 0.000 BTC (< $50 min_notional)
    btc_sig = Signal(
        symbol="BTC",
        side=Side.LONG,
        strategy="h1_pullback_cta",
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.MAKER_LIMIT,
        entry_price=95000.0,
        stop_loss=92625.0,
        tp1_price=99275.0,
        tp2_price=104000.0,
        score=1.0,
        reason="test",
        timestamp_ms=0,
    )
    plan_btc, reason_btc = rm.compute_position_size(btc_sig, 100.0, meta_map["BTC"])
    assert plan_btc is None
    assert "ROUNDED_NOTIONAL_BELOW_MIN" in reason_btc

    # $100 equity, ETH SL=1.5% -> raw notional $66.67 -> 0.026 ETH ($65), splits cleanly into TP1 & TP2 >= 0.001
    eth_sig = Signal(
        symbol="ETH",
        side=Side.LONG,
        strategy="h1_pullback_cta",
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.MAKER_LIMIT,
        entry_price=2500.0,
        stop_loss=2462.5,
        tp1_price=2567.5,
        tp2_price=2650.0,
        score=1.0,
        reason="test",
        timestamp_ms=0,
    )
    plan_eth, reason_eth = rm.compute_position_size(eth_sig, 100.0, meta_map["ETH"])
    assert plan_eth is not None and reason_eth == "OK"
    assert plan_eth.qty_total == 0.026
    assert plan_eth.qty_tp1 >= 0.001
    assert plan_eth.qty_tp2 >= 0.001


def test_binance_public_data_parsing_meta_mids_and_candles(monkeypatch: pytest.MonkeyPatch) -> None:
    pub = BinanceFuturesPublicData(testnet=True, quote_asset="USDT")

    def fake_get_json(url: str, params: Any = None) -> Any:
        if url.endswith("/fapi/v1/exchangeInfo"):
            return {
                "symbols": [
                    {
                        "symbol": "BTCUSDT",
                        "baseAsset": "BTC",
                        "quoteAsset": "USDT",
                        "contractType": "PERPETUAL",
                        "status": "TRADING",
                        "filters": [
                            {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                            {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                            {"filterType": "MIN_NOTIONAL", "notional": "50"},
                        ],
                    },
                    {
                        "symbol": "SOLUSDT",
                        "baseAsset": "SOL",
                        "quoteAsset": "USDT",
                        "contractType": "PERPETUAL",
                        "status": "TRADING",
                        "filters": [
                            {"filterType": "LOT_SIZE", "stepSize": "0.01", "minQty": "0.01"},
                            {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                            {"filterType": "MIN_NOTIONAL", "notional": "5"},
                        ],
                    },
                    {
                        "symbol": "BTCUSDC",
                        "baseAsset": "BTC",
                        "quoteAsset": "USDC",
                        "contractType": "PERPETUAL",
                        "status": "TRADING",
                        "filters": [],
                    },
                ]
            }
        if url.endswith("/fapi/v1/premiumIndex"):
            return [
                {"symbol": "BTCUSDT", "markPrice": "95100.5", "lastFundingRate": "0.0001"},
                {"symbol": "SOLUSDT", "markPrice": "148.25", "lastFundingRate": "0.0002"},
                {"symbol": "BTCUSDC", "markPrice": "95105.0", "lastFundingRate": "0.0000"},
            ]
        if url.endswith("/fapi/v1/time"):
            return {"serverTime": 1_700_000_000_000}
        if url.endswith("/fapi/v1/klines"):
            return [
                [1_699_996_400_000, "100", "105", "99", "104", "500", 1_699_999_999_999, "52000", 123, "0", "0", "0"],
                [1_699_992_800_000, "98", "101", "97", "100", "400", 1_699_996_399_999, "40000", 90, "0", "0", "0"],
            ]
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(pub, "_get_json", fake_get_json)

    meta = pub.fetch_meta()
    assert set(meta.keys()) == {"BTC", "SOL"}
    assert meta["BTC"].min_notional == 50.0
    assert meta["BTC"].sz_decimals == 3
    assert meta["BTC"].tick_size == 0.1
    assert meta["SOL"].min_notional == 5.0
    assert meta["SOL"].sz_decimals == 2

    mids = pub.fetch_all_mids()
    assert mids == {"BTC": 95100.5, "SOL": 148.25}

    ctxs = pub.fetch_asset_contexts()
    assert ctxs["BTC"]["funding"] == 0.0001

    df = pub.fetch_candles("BTC", "1h", lookback_days=1.0)
    assert list(df.columns) == ["open_time_ms", "close_time_ms", "open", "high", "low", "close", "volume", "trades"]
    assert len(df) == 2
    assert df.iloc[0]["open_time_ms"] < df.iloc[1]["open_time_ms"]
    assert df.iloc[1]["close"] == 104.0


def test_binance_adapter_hmac_signing_clock_retry_and_gtx_reprice() -> None:
    calls: List[Tuple[str, str, Dict[str, str]]] = []
    state = {"order_attempt": 0, "account_attempt": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        qs = parse_qs(parsed.query, keep_blank_values=True)
        flat_qs = {k: v[0] for k, v in qs.items()}
        calls.append((request.method, parsed.path, flat_qs))

        if parsed.path == "/fapi/v1/account" or parsed.path == "/fapi/v2/account":
            state["account_attempt"] += 1
            if state["account_attempt"] == 1:
                return httpx.Response(400, json={"code": -1021, "msg": "Timestamp outside recvWindow"})
            # Verify signature on signed request
            assert request.headers.get("X-MBX-APIKEY") == "test_key_abc"
            raw_no_sig = parsed.query.rsplit("&signature=", 1)[0]
            expected_sig = hmac.new(b"test_secret_xyz", raw_no_sig.encode(), hashlib.sha256).hexdigest()
            assert flat_qs["signature"] == expected_sig
            return httpx.Response(200, json={"totalMarginBalance": "105.50", "assets": [{"asset": "USDT", "marginBalance": "105.50"}]})
        if parsed.path == "/fapi/v1/positionSide/dual":
            return httpx.Response(200, json={"dualSidePosition": False})
        if parsed.path == "/fapi/v1/marginType":
            return httpx.Response(400, json={"code": -4046, "msg": "No need to change margin type."})
        if parsed.path == "/fapi/v1/leverage":
            return httpx.Response(200, json={"leverage": 5})
        if parsed.path == "/fapi/v1/ticker/bookTicker":
            return httpx.Response(200, json={"bidPrice": "2499.50", "askPrice": "2499.80"})
        if parsed.path == "/fapi/v1/order" and request.method == "POST":
            state["order_attempt"] += 1
            if state["order_attempt"] == 1:
                return httpx.Response(400, json={"code": -5022, "msg": "Due to the order could not be executed as maker"})
            assert flat_qs["timeInForce"] == "GTX"
            assert flat_qs["price"] == "2499.50"
            return httpx.Response(200, json={"orderId": 99901, "status": "NEW", "executedQty": "0", "price": "2499.50"})
        return httpx.Response(404, json={"code": -1, "msg": f"unhandled {parsed.path}"})

    pub = BinanceFuturesPublicData(testnet=True)
    pub.get_server_time_ms = lambda: 1_700_000_000_000  # type: ignore[method-assign]
    pub.fetch_meta = _make_meta_map  # type: ignore[method-assign]

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = BinanceFuturesAdapter(_make_settings(), testnet=True, public_data=pub, client=client)

    eq = adapter.get_equity()
    assert eq == pytest.approx(105.50)
    assert state["account_attempt"] == 2

    sig = Signal(
        symbol="ETH",
        side=Side.LONG,
        strategy="h1_pullback_cta",
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.MAKER_LIMIT,
        entry_price=2500.0,
        stop_loss=2460.0,
        tp1_price=2572.0,
        tp2_price=2680.0,
        score=1.0,
        reason="pullback",
        timestamp_ms=0,
    )
    plan = PositionSizePlan("ETH", Side.LONG, 0.025, 0.011, 0.014, 62.5, 12.5, 1.0, 0.016, 5)
    resp = adapter.place_maker_entry_order(sig, plan)
    assert resp["orderId"] == 99901
    assert state["order_attempt"] == 2


def test_binance_runner_full_lifecycle_pending_tp1_trail_and_close() -> None:
    events: List[Tuple[str, str, Dict[str, str]]] = []
    world: Dict[str, Any] = {
        "order_status": "NEW",
        "order_exec_qty": "0",
        "order_avg_px": "0",
        "pos_amt": "0",
        "open_orders": [],
        "user_trades": [],
        "equity": "100.00",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        qs = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
        events.append((request.method, parsed.path, qs))

        if parsed.path == "/fapi/v2/account":
            return httpx.Response(200, json={"totalMarginBalance": world["equity"], "assets": [{"asset": "USDT", "marginBalance": world["equity"]}]})
        if parsed.path == "/fapi/v1/order" and request.method == "GET":
            return httpx.Response(200, json={
                "orderId": 555,
                "status": world["order_status"],
                "executedQty": world["order_exec_qty"],
                "avgPrice": world["order_avg_px"],
                "price": "2500.00",
            })
        if parsed.path == "/fapi/v1/algoOrder" and request.method == "POST":
            return httpx.Response(200, json={"algoId": 777, "status": "NEW"})
        if parsed.path == "/fapi/v1/algoOpenOrders" and request.method == "DELETE":
            return httpx.Response(200, json={"msg": "ok"})
        if parsed.path == "/fapi/v1/allOpenOrders" and request.method == "DELETE":
            return httpx.Response(200, json={"msg": "ok"})
        if parsed.path == "/fapi/v1/order" and request.method == "POST":
            return httpx.Response(200, json={"orderId": 888, "status": "NEW"})
        if parsed.path == "/fapi/v1/openOrders" and request.method == "GET":
            return httpx.Response(200, json=world["open_orders"])
        if parsed.path == "/fapi/v2/positionRisk" and request.method == "GET":
            return httpx.Response(200, json=[{
                "symbol": "ETHUSDT",
                "positionSide": "BOTH",
                "positionAmt": world["pos_amt"],
                "entryPrice": "2500.00",
                "markPrice": "2570.00",
                "leverage": "5",
            }])
        if parsed.path == "/fapi/v1/userTrades" and request.method == "GET":
            return httpx.Response(200, json=world["user_trades"])
        return httpx.Response(404, json={"code": -1, "msg": f"unhandled {request.method} {parsed.path}"})

    settings = _make_settings()
    pub = BinanceFuturesPublicData(testnet=True)
    pub.get_server_time_ms = lambda: 1_700_000_000_000  # type: ignore[method-assign]
    pub.fetch_meta = _make_meta_map  # type: ignore[method-assign]
    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = BinanceFuturesAdapter(settings, testnet=True, public_data=pub, client=client)

    runner = TradingBotRunner.__new__(TradingBotRunner)
    runner.settings = settings
    runner.adapter = adapter
    runner.public = pub
    runner.meta_map = _make_meta_map()
    runner.store = _DummyStore()  # type: ignore[assignment]
    runner.tg = _DummyTG()  # type: ignore[assignment]
    runner.active_position = None
    runner.active_trail_mult = 2.0
    runner.last_trail_bar_ms = 0
    runner.kill_switch = False
    runner.is_paused = False
    runner.daily_pnl = 0.0
    runner.cumulative_net_pnl = 0.0
    runner.recent_outcomes = []
    runner.consec_losses = 0
    runner.cooldown_until = None
    runner.adaptive_mode = "STATIC"
    from hbot.adaptive.bandit import StrategyBanditAllocator

    runner.bandit = StrategyBanditAllocator()

    sig = Signal(
        symbol="ETH",
        side=Side.LONG,
        strategy="h1_pullback_cta",
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.MAKER_LIMIT,
        entry_price=2500.0,
        stop_loss=2450.0,
        tp1_price=2590.0,
        tp2_price=2750.0,
        score=1.0,
        reason="test",
        timestamp_ms=0,
    )
    plan = PositionSizePlan("ETH", Side.LONG, 0.020, 0.009, 0.011, 50.0, 10.0, 1.0, 0.02, 5)
    now = datetime.now(timezone.utc)
    runner.pending_order = PendingMakerOrder(
        signal=sig,
        plan=plan,
        ai_mode="RULE_ONLY",
        risk_mult=1.0,
        trail_mult=2.0,
        ai_decision=None,
        created_bar_ms=1000,
        expires_at=now + timedelta(hours=2),
        exchange_order_id=555,
        placed_entry_price=2500.0,
    )

    # 1. Pending GTX fills -> places algoOrder STOP_MARKET + TP1 + TP2 reduceOnly orders
    world["order_status"] = "FILLED"
    world["order_exec_qty"] = "0.020"
    world["order_avg_px"] = "2500.00"
    runner._process_pending_order({"ETH": 2500.5}, {"ETH": _dummy_df()}, now, 100.0)
    assert runner.pending_order is None
    assert runner.active_position is not None
    assert runner.active_position.qty_initial == pytest.approx(0.020)

    algo_posts = [e for e in events if e[0] == "POST" and e[1] == "/fapi/v1/algoOrder"]
    limit_posts = [e for e in events if e[0] == "POST" and e[1] == "/fapi/v1/order"]
    assert len(algo_posts) == 1
    assert algo_posts[0][2]["type"] == "STOP_MARKET"
    assert algo_posts[0][2]["closePosition"] == "true"
    assert len(limit_posts) == 2
    assert all(p[2]["reduceOnly"] == "true" for p in limit_posts)

    # 2. TP1 partial fill -> moves SL to Entry + 0.10% (2502.50) without canceling TP2
    events.clear()
    world["pos_amt"] = "0.011"
    world["open_orders"] = [{"clientOrderId": "hbot_tp2_123", "type": "LIMIT", "orderId": 889}]
    runner._manage_binance_position(2592.0, _dummy_df(), now)
    assert runner.active_position.tp1_filled is True
    assert runner.active_position.be_moved is True
    assert runner.active_position.stop_loss == pytest.approx(2502.50)
    assert any(e[0] == "DELETE" and e[1] == "/fapi/v1/algoOpenOrders" for e in events)
    assert not any(e[1] == "/fapi/v1/allOpenOrders" for e in events)
    algo_moves = [e for e in events if e[0] == "POST" and e[1] == "/fapi/v1/algoOrder"]
    assert algo_moves[0][2]["triggerPrice"] == "2502.50"

    # 3. Closed-bar Chandelier ATR trail advances stop loss
    events.clear()
    future_close_ms = int(now.timestamp() * 1000) + 3_600_000
    trail_df = _dummy_df(last_high=2660.0, last_low=2580.0, atr14=20.0, close_ms=future_close_ms)
    runner._manage_binance_position(2650.0, trail_df, now)
    # Candidate = 2660.0 - 2.0 * 20.0 = 2620.0
    assert runner.active_position.stop_loss == pytest.approx(2620.0)
    algo_trails = [e for e in events if e[0] == "POST" and e[1] == "/fapi/v1/algoOrder"]
    assert algo_trails[0][2]["triggerPrice"] == "2620.00"

    # 4. Exchange closes position -> cancels leftovers, reconciles userTrades PnL & fees, records TradeRecord
    events.clear()
    world["pos_amt"] = "0"
    world["equity"] = "102.07"
    world["user_trades"] = [
        {"side": "BUY", "qty": "0.020", "price": "2500.00", "realizedPnl": "0", "commission": "0.009", "commissionAsset": "USDT"},
        {"side": "SELL", "qty": "0.009", "price": "2590.00", "realizedPnl": "0.81", "commission": "0.004", "commissionAsset": "USDT"},
        {"side": "SELL", "qty": "0.011", "price": "2620.00", "realizedPnl": "1.32", "commission": "0.013", "commissionAsset": "USDT"},
    ]
    runner._manage_binance_position(2620.0, trail_df, now)
    assert runner.active_position is None
    assert len(runner.store.trades) == 1
    tr = runner.store.trades[0]
    assert tr.gross_pnl == pytest.approx(2.13)
    assert tr.fee_usd == pytest.approx(0.026)
    assert tr.net_pnl == pytest.approx(2.104)
    assert tr.exit_reason == "TRAIL_STOP"
    assert tr.tp1_hit is True


def test_binance_move_stop_loss_minus_2021_closes_market_immediately() -> None:
    events: List[Tuple[str, str, Dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        qs = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
        events.append((request.method, parsed.path, qs))
        if parsed.path == "/fapi/v1/algoOpenOrders" and request.method == "DELETE":
            return httpx.Response(200, json={"msg": "ok"})
        if parsed.path == "/fapi/v1/allOpenOrders" and request.method == "DELETE":
            return httpx.Response(200, json={"msg": "ok"})
        if parsed.path == "/fapi/v1/algoOrder" and request.method == "POST":
            return httpx.Response(400, json={"code": -2021, "msg": "Order would immediately trigger."})
        if parsed.path == "/fapi/v2/positionRisk":
            return httpx.Response(200, json=[{"symbol": "ETHUSDT", "positionSide": "BOTH", "positionAmt": "0.011", "entryPrice": "2500.0"}])
        if parsed.path == "/fapi/v1/order" and request.method == "POST":
            return httpx.Response(200, json={"orderId": 999, "status": "FILLED", "avgPrice": "2501.0", "executedQty": "0.011"})
        if parsed.path == "/fapi/v1/userTrades":
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"code": -1, "msg": parsed.path})

    pub = BinanceFuturesPublicData(testnet=True)
    pub.get_server_time_ms = lambda: 1_700_000_000_000  # type: ignore[method-assign]
    pub.fetch_meta = _make_meta_map  # type: ignore[method-assign]
    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = BinanceFuturesAdapter(_make_settings(), testnet=True, public_data=pub, client=client)

    now = datetime.now(timezone.utc)
    pos = Position(
        symbol="ETH",
        side=Side.LONG,
        strategy="h1_pullback_cta",
        ai_mode="RULE_ONLY",  # type: ignore[arg-type]
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.MAKER_LIMIT,
        entry_price=2500.0,
        qty_initial=0.020,
        qty_remaining=0.011,
        notional_usd=50.0,
        margin_usd=10.0,
        leverage=5,
        stop_loss=2450.0,
        tp1_price=2590.0,
        tp2_price=2750.0,
        opened_at=now,
        time_stop_at=now + timedelta(hours=1),
        tp1_filled=True,
    )
    adapter.move_stop_loss(pos, 2502.50, _make_meta_map()["ETH"])
    assert pos.qty_remaining == 0.0
    mkt_close = [e for e in events if e[0] == "POST" and e[1] == "/fapi/v1/order"]
    assert len(mkt_close) == 1
    assert mkt_close[0][2]["type"] == "MARKET"
    assert mkt_close[0][2]["reduceOnly"] == "true"


def test_equity_cap_usd_simulates_100_subaccount_on_5000_demo() -> None:
    class _StubAdapter:
        def get_equity(self) -> float:
            return 5000.0

    settings_capped = _make_settings(
        equity_cap_usd=100.0,
        initial_capital=100.0,
        equity_floor_usd=80.0,
        daily_loss_limit_pct=0.03,
        risk_per_trade_pct=0.01,
    )
    runner = TradingBotRunner.__new__(TradingBotRunner)
    runner.settings = settings_capped
    runner.adapter = _StubAdapter()  # type: ignore[assignment]
    runner.cumulative_net_pnl = 0.0

    # Starts capped at $100.00 instead of raw $5,000.00
    eq = runner._effective_equity()
    assert eq == pytest.approx(100.0)

    rm = RiskManager(settings_capped)
    meta = _make_meta_map()["ETH"]
    sig = Signal(
        symbol="ETH",
        side=Side.LONG,
        strategy="h1_pullback_cta",
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.MAKER_LIMIT,
        entry_price=2500.0,
        stop_loss=2462.5,  # 1.5% SL -> $1.00 risk = ~$66.67 notional (NOT $250 cap)
        tp1_price=2567.5,
        tp2_price=2650.0,
        score=1.0,
        reason="cap_test",
        timestamp_ms=0,
    )
    plan, status = rm.compute_position_size(sig, eq, meta)
    assert plan is not None and status == "OK"
    assert plan.notional_usd == pytest.approx(65.0)
    assert plan.risk_usd == pytest.approx(0.975)

    # Daily loss -$3.10 trips 3% limit on $100 day_start_equity
    now = datetime.now(timezone.utc)
    can_open_dl, reason_dl = rm.check_can_open(
        equity=96.90,
        day_start_equity=100.0,
        daily_pnl=-3.10,
        consec_losses=1,
        cooldown_until=None,
        now=now,
        open_positions_count=0,
        kill_switch=False,
        is_paused=False,
    )
    assert not can_open_dl and "DAILY_LOSS_LIMIT_HIT" in reason_dl

    # Cumulative loss -$20.50 drops virtual equity to $79.50 -> trips $80 floor
    runner.cumulative_net_pnl = -20.50
    eq_floor = runner._effective_equity()
    assert eq_floor == pytest.approx(79.50)
    can_open_fl, reason_fl = rm.check_can_open(
        equity=eq_floor,
        day_start_equity=80.0,
        daily_pnl=-0.50,
        consec_losses=1,
        cooldown_until=None,
        now=now,
        open_positions_count=0,
        kill_switch=False,
        is_paused=False,
    )
    assert not can_open_fl and "EQUITY_FLOOR_HIT" in reason_fl

    # Disabled when equity_cap_usd=0.0
    runner.settings = _make_settings(equity_cap_usd=0.0)
    assert runner._effective_equity() == pytest.approx(5000.0)

