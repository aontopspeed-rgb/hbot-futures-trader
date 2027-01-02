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
    runner.adaptive_mode = "STATIC"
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
    bar_close_ms = int(now.timestamp() * 1000) + 3_600_000
    now_after = now + timedelta(hours=1, minutes=5)
    trail_df = _dummy_df(last_high=2660.0, last_low=2580.0, atr14=20.0, close_ms=bar_close_ms)
    runner._manage_binance_position(2650.0, trail_df, now_after)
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


def test_partial_fill_gtx_cancels_remainder_protects_and_preserves_order_created_ms() -> None:
    events: List[Tuple[str, str, Dict[str, str]]] = []
    now = datetime.now(timezone.utc)
    placed_at = now - timedelta(seconds=60)
    placed_ms = int(placed_at.timestamp() * 1000)
    fill_ms = int(now.timestamp() * 1000)

    def handler(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        qs = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
        events.append((request.method, parsed.path, qs))
        if parsed.path == "/fapi/v1/order" and request.method == "GET":
            return httpx.Response(200, json={
                "orderId": 601,
                "status": "PARTIALLY_FILLED",
                "executedQty": "0.010",
                "avgPrice": "2500.00",
                "price": "2500.00",
                "time": placed_ms,
                "updateTime": fill_ms,
            })
        if parsed.path == "/fapi/v1/order" and request.method == "DELETE":
            return httpx.Response(200, json={
                "orderId": 601,
                "status": "CANCELED",
                "executedQty": "0.012",
                "avgPrice": "2500.00",
                "price": "2500.00",
                "time": placed_ms,
                "updateTime": fill_ms,
            })
        if parsed.path == "/fapi/v1/algoOrder" and request.method == "POST":
            return httpx.Response(200, json={"algoId": 701, "status": "NEW"})
        if parsed.path == "/fapi/v1/order" and request.method == "POST":
            return httpx.Response(200, json={"orderId": 801, "status": "NEW"})
        if parsed.path == "/fapi/v1/userTrades" and request.method == "GET":
            return httpx.Response(200, json=[
                {"id": 1, "side": "BUY", "qty": "0.012", "price": "2500.00", "realizedPnl": "0", "commission": "0.0054", "commissionAsset": "USDT"},
                {"id": 2, "side": "SELL", "qty": "0.012", "price": "2590.00", "realizedPnl": "1.08", "commission": "0.0056", "commissionAsset": "USDT"},
            ])
        return httpx.Response(404, json={"code": -1, "msg": parsed.path})

    settings = _make_settings()
    pub = BinanceFuturesPublicData(testnet=True)
    pub.get_server_time_ms = lambda: fill_ms  # type: ignore[method-assign]
    pub.fetch_meta = _make_meta_map  # type: ignore[method-assign]
    adapter = BinanceFuturesAdapter(
        settings,
        testnet=True,
        public_data=pub,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    runner = TradingBotRunner.__new__(TradingBotRunner)
    runner.settings = settings
    runner.adapter = adapter
    runner.public = pub
    runner.meta_map = _make_meta_map()
    runner.store = _DummyStore()  # type: ignore[assignment]
    runner.tg = _DummyTG()  # type: ignore[assignment]
    runner.active_position = None
    runner.active_trail_mult = 2.3
    runner.last_trail_bar_ms = 0
    runner.kill_switch = False
    runner.is_paused = False
    runner.adaptive_mode = "STATIC"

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
        reason="partial_test",
        timestamp_ms=0,
    )
    plan = PositionSizePlan("ETH", Side.LONG, 0.020, 0.009, 0.011, 50.0, 10.0, 1.0, 0.02, 5)
    runner.pending_order = PendingMakerOrder(
        signal=sig,
        plan=plan,
        ai_mode="RULE_ONLY",
        risk_mult=1.0,
        trail_mult=2.3,
        ai_decision=None,
        created_bar_ms=1000,
        expires_at=now + timedelta(hours=2),
        exchange_order_id=601,
        placed_entry_price=2500.0,
        placed_at=placed_at,
        order_created_ms=placed_ms,
    )

    runner._process_pending_order({"ETH": 2501.0}, {"ETH": _dummy_df()}, now, 100.0)
    assert runner.pending_order is None
    assert runner.active_position is not None
    assert runner.active_position.qty_initial == pytest.approx(0.012)
    assert runner.active_position.order_created_ms == placed_ms
    assert any(e[0] == "DELETE" and e[1] == "/fapi/v1/order" for e in events)
    assert any(e[0] == "POST" and e[1] == "/fapi/v1/algoOrder" for e in events)

    # Confirm userTrades uses order_created_ms - 5000ms so entry fee from 60s earlier is captured
    events.clear()
    close_cnt = adapter.reconcile_position_fills(runner.active_position, expect_close=True)
    assert close_cnt == 1
    assert runner.active_position.fees_paid_usd == pytest.approx(0.011)
    ut_calls = [e for e in events if e[0] == "GET" and e[1] == "/fapi/v1/userTrades"]
    assert len(ut_calls) == 1
    assert int(ut_calls[0][2]["startTime"]) == placed_ms - 5000


def test_reconcile_position_fills_chunks_over_6_days_and_deduplicates() -> None:
    calls: List[Dict[str, str]] = []
    now = datetime.now(timezone.utc)
    opened_at = now - timedelta(days=10)
    max_window_ms = 6 * 86_400 * 1000

    def handler(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        qs = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
        if parsed.path == "/fapi/v1/userTrades":
            calls.append(qs)
            assert "endTime" in qs
            assert int(qs["endTime"]) - int(qs["startTime"]) <= max_window_ms
            if len(calls) == 1:
                return httpx.Response(200, json=[
                    {"id": 101, "side": "BUY", "qty": "0.020", "price": "2500.0", "realizedPnl": "0", "commission": "0.009", "commissionAsset": "USDT"},
                ])
            # Repeat id=101 on chunk boundary to confirm deduplication
            return httpx.Response(200, json=[
                {"id": 101, "side": "BUY", "qty": "0.020", "price": "2500.0", "realizedPnl": "0", "commission": "0.009", "commissionAsset": "USDT"},
                {"id": 102, "side": "SELL", "qty": "0.020", "price": "2600.0", "realizedPnl": "2.00", "commission": "0.010", "commissionAsset": "USDT"},
            ])
        return httpx.Response(404, json={"code": -1, "msg": parsed.path})

    pub = BinanceFuturesPublicData(testnet=True)
    pub.get_server_time_ms = lambda: int(now.timestamp() * 1000)  # type: ignore[method-assign]
    adapter = BinanceFuturesAdapter(
        _make_settings(),
        testnet=True,
        public_data=pub,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    pos = Position(
        symbol="ETH",
        side=Side.LONG,
        strategy="h1_donchian_48",
        ai_mode="RULE_ONLY",  # type: ignore[arg-type]
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.TAKER_MARKET,
        entry_price=2500.0,
        qty_initial=0.020,
        qty_remaining=0.020,
        notional_usd=50.0,
        margin_usd=10.0,
        leverage=5,
        stop_loss=2450.0,
        tp1_price=2590.0,
        tp2_price=2800.0,
        opened_at=opened_at,
        time_stop_at=now + timedelta(hours=1),
    )
    close_cnt = adapter.reconcile_position_fills(pos, expect_close=True)
    assert len(calls) == 2
    assert close_cnt == 1
    assert pos.realized_gross_pnl == pytest.approx(2.00)
    assert pos.fees_paid_usd == pytest.approx(0.019)


def test_exchange_close_empty_user_trades_fallback_and_avax_tp1_label(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("hbot.adapters.binance.time.sleep", lambda _s: None)
    now = datetime.now(timezone.utc)
    meta_map = {
        **_make_meta_map(),
        "AVAX": AssetMeta("AVAX", sz_decimals=0, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=1.0),
    }
    world: Dict[str, Any] = {"user_trades": []}

    def handler(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        if parsed.path == "/fapi/v2/account":
            return httpx.Response(200, json={"totalMarginBalance": "100.00", "assets": [{"asset": "USDT", "marginBalance": "100.00"}]})
        if parsed.path == "/fapi/v2/positionRisk":
            return httpx.Response(200, json=[])
        if parsed.path in ("/fapi/v1/allOpenOrders", "/fapi/v1/algoOpenOrders"):
            return httpx.Response(200, json={"msg": "ok"})
        if parsed.path == "/fapi/v1/userTrades":
            return httpx.Response(200, json=world["user_trades"])
        return httpx.Response(404, json={"code": -1, "msg": parsed.path})

    from hbot.adaptive.bandit import StrategyBanditAllocator

    settings = _make_settings(symbols_raw="ETH,AVAX")
    pub = BinanceFuturesPublicData(testnet=True)
    pub.get_server_time_ms = lambda: int(now.timestamp() * 1000)  # type: ignore[method-assign]
    pub.fetch_meta = lambda: meta_map  # type: ignore[method-assign]
    adapter = BinanceFuturesAdapter(
        settings,
        testnet=True,
        public_data=pub,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    runner = TradingBotRunner.__new__(TradingBotRunner)
    runner.settings = settings
    runner.adapter = adapter
    runner.public = pub
    runner.meta_map = meta_map
    runner.store = _DummyStore()  # type: ignore[assignment]
    runner.tg = _DummyTG()  # type: ignore[assignment]
    runner.bandit = StrategyBanditAllocator()
    runner.active_trail_mult = 2.3
    runner.last_trail_bar_ms = 0
    runner.daily_pnl = 0.0
    runner.cumulative_net_pnl = 0.0
    runner.recent_outcomes = []
    runner.consec_losses = 0
    runner.cooldown_until = None

    # Case A: Integer-lot AVAX closes 100% at TP1 -> labeled TP1 (not SL)
    world["user_trades"] = [
        {"id": 1, "side": "BUY", "qty": "2", "price": "20.000", "realizedPnl": "0", "commission": "0.0072", "commissionAsset": "USDT"},
        {"id": 2, "side": "SELL", "qty": "2", "price": "20.720", "realizedPnl": "1.44", "commission": "0.0075", "commissionAsset": "USDT"},
    ]
    runner.active_position = Position(
        symbol="AVAX",
        side=Side.LONG,
        strategy="h1_pullback_cta",
        ai_mode="RULE_ONLY",  # type: ignore[arg-type]
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.MAKER_LIMIT,
        entry_price=20.0,
        qty_initial=2.0,
        qty_remaining=2.0,
        notional_usd=40.0,
        margin_usd=8.0,
        leverage=5,
        stop_loss=19.6,
        tp1_price=20.72,
        tp2_price=23.2,
        opened_at=now - timedelta(hours=1),
        time_stop_at=now + timedelta(hours=1),
        tp1_filled=False,
    )
    runner._manage_binance_position(20.72, None, now)
    assert len(runner.store.trades) == 1
    assert runner.store.trades[0].exit_reason == "TP1"
    assert runner.store.trades[0].tp1_hit is True

    # Case B: Exchange SL close with empty userTrades even after retry -> fallback PnL (no $0.00 corruption)
    world["user_trades"] = []
    runner.active_position = Position(
        symbol="ETH",
        side=Side.LONG,
        strategy="h1_pullback_cta",
        ai_mode="RULE_ONLY",  # type: ignore[arg-type]
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.MAKER_LIMIT,
        entry_price=2500.0,
        qty_initial=0.020,
        qty_remaining=0.020,
        notional_usd=50.0,
        margin_usd=10.0,
        leverage=5,
        stop_loss=2450.0,
        tp1_price=2590.0,
        tp2_price=2750.0,
        opened_at=now - timedelta(hours=1),
        time_stop_at=now + timedelta(hours=1),
        fees_paid_usd=0.009,
        tp1_filled=False,
    )
    runner._manage_binance_position(2448.0, None, now)
    assert len(runner.store.trades) == 2
    tr_fb = runner.store.trades[1]
    assert tr_fb.exit_reason == "SL"
    assert tr_fb.gross_pnl == pytest.approx(-1.0)
    assert tr_fb.net_pnl < -1.0


def test_startup_restore_cancels_orphan_entries_and_protects_recovered_live() -> None:
    events: List[Tuple[str, str, Dict[str, str]]] = []
    open_order_gets: List[Dict[str, str]] = []
    meta_map = {
        **_make_meta_map(),
        "AVAX": AssetMeta("AVAX", sz_decimals=0, max_leverage=20, min_notional=5.0, price_decimals=3, tick_size=0.001, min_qty=1.0),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        qs = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
        events.append((request.method, parsed.path, qs))
        if parsed.path == "/fapi/v2/account":
            return httpx.Response(200, json={"totalMarginBalance": "100.00", "assets": [{"asset": "USDT", "marginBalance": "100.00"}]})
        if parsed.path == "/fapi/v1/openOrders" and request.method == "GET":
            open_order_gets.append(qs)
            if "symbol" not in qs:
                return httpx.Response(200, json=[
                    {"symbol": "SOLUSDT", "orderId": 444, "clientOrderId": "hbot_ent_123", "type": "LIMIT"},
                    {"symbol": "SOLUSDT", "orderId": 445, "clientOrderId": "manual_1", "type": "LIMIT"},
                ])
            return httpx.Response(200, json=[])
        if parsed.path == "/fapi/v1/order" and request.method == "DELETE":
            return httpx.Response(200, json={"orderId": int(qs["orderId"]), "status": "CANCELED"})
        if parsed.path == "/fapi/v2/positionRisk":
            return httpx.Response(200, json=[
                {"symbol": "AVAXUSDT", "positionSide": "BOTH", "positionAmt": "3", "entryPrice": "25.0", "markPrice": "25.5", "leverage": "5"},
            ])
        if parsed.path == "/fapi/v1/algoOpenOrders" and request.method == "DELETE":
            return httpx.Response(200, json={"msg": "ok"})
        if parsed.path == "/fapi/v1/algoOrder" and request.method == "POST":
            return httpx.Response(200, json={"algoId": 991, "status": "NEW"})
        return httpx.Response(404, json={"code": -1, "msg": parsed.path})

    class _EnabledStore(_DummyStore):
        enabled = True

        def fetch_recent_trades(self, limit: int = 500) -> List[Any]:
            return []

        def fetch_open_position(self) -> Any:
            return None

        def fetch_peak_equity(self) -> Any:
            return None

    from hbot.adaptive.bandit import StrategyBanditAllocator

    settings = _make_settings(symbols_raw="ETH,SOL,AVAX")
    pub = BinanceFuturesPublicData(testnet=True)
    pub.get_server_time_ms = lambda: int(datetime.now(timezone.utc).timestamp() * 1000)  # type: ignore[method-assign]
    pub.fetch_meta = lambda: meta_map  # type: ignore[method-assign]
    adapter = BinanceFuturesAdapter(
        settings,
        testnet=True,
        public_data=pub,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    runner = TradingBotRunner.__new__(TradingBotRunner)
    runner.settings = settings
    runner.adapter = adapter
    runner.public = pub
    runner.meta_map = meta_map
    runner.store = _EnabledStore()  # type: ignore[assignment]
    runner.bandit = StrategyBanditAllocator()
    runner.day_key = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    runner.ai_mode = "RULE_ONLY"
    runner.regime_map = {s: Regime.RANGING for s in settings.symbols}
    runner.active_position = None
    runner.consec_losses = 0
    runner.cooldown_until = None

    runner._restore_state_from_store()

    assert len(open_order_gets) >= 1 and "symbol" not in open_order_gets[0]
    del_orders = [e for e in events if e[0] == "DELETE" and e[1] == "/fapi/v1/order"]
    assert len(del_orders) == 1
    assert del_orders[0][2]["symbol"] == "SOLUSDT"
    assert del_orders[0][2]["orderId"] == "444"

    algo_posts = [e for e in events if e[0] == "POST" and e[1] == "/fapi/v1/algoOrder"]
    assert len(algo_posts) == 1
    assert algo_posts[0][2]["symbol"] == "AVAXUSDT"
    assert algo_posts[0][2]["triggerPrice"] == "24.500"
    assert runner.active_position is not None
    assert runner.active_position.symbol == "AVAX"
    assert len(runner.store.inserted_positions) == 1


def test_binance_adapter_and_public_data_transport_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    created_adapter: List[Any] = []

    class _FakeClient:
        def __init__(self, timeout: float = 15.0, fail_first: bool = False) -> None:
            self.timeout = timeout
            self.fail_first = fail_first
            self.closed = False
            self.calls = 0

        def close(self) -> None:
            self.closed = True

        def request(self, method: str, url: str, headers: Any = None, timeout: Any = None) -> httpx.Response:
            self.calls += 1
            if self.fail_first:
                raise httpx.ConnectError("transient TLS reset")
            return httpx.Response(
                200,
                json={"totalMarginBalance": "101.00", "assets": [{"asset": "USDT", "marginBalance": "101.00"}]},
            )

        def get(self, url: str, params: Any = None) -> httpx.Response:
            self.calls += 1
            if self.fail_first:
                raise httpx.ConnectError("transient public reset")
            return httpx.Response(
                200,
                json={"serverTime": 1_700_000_000_000},
                request=httpx.Request("GET", url),
            )

    def _adapter_client_factory(timeout: float = 15.0) -> _FakeClient:
        inst = _FakeClient(timeout=timeout, fail_first=(len(created_adapter) == 0))
        created_adapter.append(inst)
        return inst

    pub = BinanceFuturesPublicData(testnet=True)
    pub.get_server_time_ms = lambda: 1_700_000_000_000  # type: ignore[method-assign]
    monkeypatch.setattr("hbot.adapters.binance.httpx.Client", _adapter_client_factory)
    adapter = BinanceFuturesAdapter(_make_settings(), testnet=True, public_data=pub)
    assert adapter._owns_client is True
    assert adapter.get_equity() == pytest.approx(101.00)
    assert len(created_adapter) == 2
    assert created_adapter[0].closed is True
    assert created_adapter[1].calls == 1

    created_pub: List[Any] = []

    def _pub_client_factory(timeout: float = 15.0) -> _FakeClient:
        inst = _FakeClient(timeout=timeout, fail_first=(len(created_pub) == 0))
        created_pub.append(inst)
        return inst

    monkeypatch.setattr("hbot.data.binance_data.httpx.Client", _pub_client_factory)
    pub2 = BinanceFuturesPublicData(testnet=True)
    data = pub2._get_json("https://demo-fapi.binance.com/fapi/v1/time")
    assert data == {"serverTime": 1_700_000_000_000}
    assert len(created_pub) == 2
    assert created_pub[0].closed is True
    assert created_pub[1].calls == 1


def test_single_asset_mode_enforced_and_4168_blocks_silent_cross_margin() -> None:
    from hbot.adapters.binance import BinanceAPIError

    # Case A: Multi-Assets mode active -> switched to Single-Asset before placing maker order
    calls_a: List[Tuple[str, str, Dict[str, str]]] = []

    def handler_a(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        qs = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
        calls_a.append((request.method, parsed.path, qs))
        if parsed.path == "/fapi/v1/positionSide/dual":
            return httpx.Response(200, json={"dualSidePosition": False})
        if parsed.path == "/fapi/v1/multiAssetsMargin" and request.method == "GET":
            return httpx.Response(200, json={"multiAssetsMargin": True})
        if parsed.path == "/fapi/v1/multiAssetsMargin" and request.method == "POST":
            assert qs["multiAssetsMargin"] == "false"
            return httpx.Response(200, json={"code": 200, "msg": "success"})
        if parsed.path == "/fapi/v1/marginType":
            return httpx.Response(200, json={"code": 200, "msg": "success"})
        if parsed.path == "/fapi/v1/leverage":
            return httpx.Response(200, json={"leverage": 5})
        if parsed.path == "/fapi/v1/order" and request.method == "POST":
            return httpx.Response(200, json={"orderId": 12345, "status": "NEW", "executedQty": "0", "price": "2500.00"})
        return httpx.Response(404, json={"code": -1, "msg": parsed.path})

    pub = BinanceFuturesPublicData(testnet=True, quote_asset="USDC")
    pub.get_server_time_ms = lambda: 1_700_000_000_000  # type: ignore[method-assign]
    pub.fetch_meta = _make_meta_map  # type: ignore[method-assign]
    adapter_a = BinanceFuturesAdapter(
        _make_settings(binance_quote_asset="USDC"),
        testnet=True,
        public_data=pub,
        client=httpx.Client(transport=httpx.MockTransport(handler_a)),
    )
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
        reason="single_asset_test",
        timestamp_ms=0,
    )
    plan = PositionSizePlan("ETH", Side.LONG, 0.025, 0.011, 0.014, 62.5, 12.5, 1.0, 0.016, 5)
    resp = adapter_a.place_maker_entry_order(sig, plan)
    assert resp["orderId"] == 12345
    assert adapter_a._single_asset_verified is True
    assert any(m == "POST" and p == "/fapi/v1/multiAssetsMargin" for m, p, _ in calls_a)

    # Case B: -4168 on marginType -> force switch fails (-4171) -> MUST raise (no silent Cross Margin)
    def handler_b(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        if parsed.path == "/fapi/v1/marginType":
            return httpx.Response(400, json={"code": -4168, "msg": "Multi-Assets mode does not support ISOLATED"})
        if parsed.path == "/fapi/v1/multiAssetsMargin" and request.method == "GET":
            return httpx.Response(200, json={"multiAssetsMargin": True})
        if parsed.path == "/fapi/v1/multiAssetsMargin" and request.method == "POST":
            return httpx.Response(400, json={"code": -4171, "msg": "Open orders or positions exist"})
        return httpx.Response(404, json={"code": -1, "msg": parsed.path})

    adapter_b = BinanceFuturesAdapter(
        _make_settings(binance_quote_asset="USDC"),
        testnet=True,
        public_data=pub,
        client=httpx.Client(transport=httpx.MockTransport(handler_b)),
    )
    with pytest.raises(BinanceAPIError) as exc_info:
        adapter_b.set_isolated_leverage("ETH", 5)
    assert exc_info.value.code == -4171

    # Case C: -4168 -> force switch succeeds -> retry ISOLATED succeeds -> leverage set
    state_c = {"margin_calls": 0, "multi_asset": True}

    def handler_c(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        if parsed.path == "/fapi/v1/marginType":
            state_c["margin_calls"] += 1
            if state_c["margin_calls"] == 1:
                return httpx.Response(400, json={"code": -4168, "msg": "Multi-Assets mode"})
            assert state_c["multi_asset"] is False
            return httpx.Response(200, json={"code": 200, "msg": "success"})
        if parsed.path == "/fapi/v1/multiAssetsMargin" and request.method == "GET":
            return httpx.Response(200, json={"multiAssetsMargin": state_c["multi_asset"]})
        if parsed.path == "/fapi/v1/multiAssetsMargin" and request.method == "POST":
            state_c["multi_asset"] = False
            return httpx.Response(200, json={"code": 200, "msg": "success"})
        if parsed.path == "/fapi/v1/leverage":
            return httpx.Response(200, json={"leverage": 5})
        return httpx.Response(404, json={"code": -1, "msg": parsed.path})

    adapter_c = BinanceFuturesAdapter(
        _make_settings(binance_quote_asset="USDC"),
        testnet=True,
        public_data=pub,
        client=httpx.Client(transport=httpx.MockTransport(handler_c)),
    )
    adapter_c.set_isolated_leverage("ETH", 5)
    assert state_c["margin_calls"] == 2
    assert state_c["multi_asset"] is False


def test_reconcile_position_fills_funding_income_and_90s_restart_pad() -> None:
    ut_calls: List[Dict[str, str]] = []
    inc_calls: List[Dict[str, str]] = []
    now = datetime.now(timezone.utc)
    opened_at = now - timedelta(days=10)
    opened_ms = int(opened_at.timestamp() * 1000)
    max_window_ms = 6 * 86_400 * 1000

    def handler(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        qs = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
        if parsed.path == "/fapi/v1/userTrades":
            ut_calls.append(qs)
            assert int(qs["endTime"]) - int(qs["startTime"]) <= max_window_ms
            if len(ut_calls) == 1:
                return httpx.Response(200, json=[
                    {"id": 201, "side": "BUY", "qty": "0.020", "price": "2500.0", "realizedPnl": "0", "commission": "0.000", "commissionAsset": "USDC"},
                ])
            return httpx.Response(200, json=[
                {"id": 202, "side": "SELL", "qty": "0.020", "price": "2600.0", "realizedPnl": "2.00", "commission": "0.0208", "commissionAsset": "USDC"},
            ])
        if parsed.path == "/fapi/v1/income":
            inc_calls.append(qs)
            assert qs["incomeType"] == "FUNDING_FEE"
            assert int(qs["endTime"]) - int(qs["startTime"]) <= max_window_ms
            if len(inc_calls) == 1:
                return httpx.Response(200, json=[
                    # Older than opened_ms -> must be ignored
                    {"tranId": 10, "symbol": "ETHUSDC", "incomeType": "FUNDING_FEE", "income": "-0.50", "asset": "USDC", "time": opened_ms - 1000},
                    # Paid 0.08 funding while open
                    {"tranId": 11, "symbol": "ETHUSDC", "incomeType": "FUNDING_FEE", "income": "-0.08", "asset": "USDC", "time": opened_ms + 28_800_000},
                ])
            return httpx.Response(200, json=[
                # Duplicate tranId=11 on boundary -> must be deduplicated
                {"tranId": 11, "symbol": "ETHUSDC", "incomeType": "FUNDING_FEE", "income": "-0.08", "asset": "USDC", "time": opened_ms + 28_800_000},
                # Received +0.03 funding rebate -> net funding paid = 0.05
                {"tranId": 12, "symbol": "ETHUSDC", "incomeType": "FUNDING_FEE", "income": "0.03", "asset": "USDC", "time": opened_ms + 7 * 86_400_000},
            ])
        return httpx.Response(404, json={"code": -1, "msg": parsed.path})

    pub = BinanceFuturesPublicData(testnet=True, quote_asset="USDC")
    pub.get_server_time_ms = lambda: int(now.timestamp() * 1000)  # type: ignore[method-assign]
    adapter = BinanceFuturesAdapter(
        _make_settings(binance_quote_asset="USDC"),
        testnet=True,
        public_data=pub,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    pos = Position(
        symbol="ETH",
        side=Side.LONG,
        strategy="h1_pullback_cta",
        ai_mode="RULE_ONLY",  # type: ignore[arg-type]
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.MAKER_LIMIT,
        entry_price=2500.0,
        qty_initial=0.020,
        qty_remaining=0.020,
        notional_usd=50.0,
        margin_usd=10.0,
        leverage=5,
        stop_loss=2450.0,
        tp1_price=2590.0,
        tp2_price=2800.0,
        opened_at=opened_at,
        time_stop_at=now + timedelta(hours=1),
        order_created_ms=0,
    )
    close_cnt = adapter.reconcile_position_fills(pos, expect_close=True)
    assert close_cnt == 1
    assert len(ut_calls) == 2
    assert int(ut_calls[0]["startTime"]) == opened_ms - 90_000
    assert len(inc_calls) == 2
    assert int(inc_calls[0]["startTime"]) == opened_ms
    assert pos.realized_gross_pnl == pytest.approx(2.00)
    assert pos.fees_paid_usd == pytest.approx(0.0208)
    assert pos.funding_paid_usd == pytest.approx(0.05)


def test_stats_epoch_utc_isolates_stage_cutover_state() -> None:
    from hbot.adaptive.bandit import StrategyBanditAllocator
    from hbot.integrations.supabase_store import SupabaseStore

    # Part 1: Verify runner._restore_state_from_store forwards STATS_EPOCH_UTC and isolates peak/streak/daily PnL
    epoch = "2027-01-02T00:00:00+00:00"
    seen_since: Dict[str, Any] = {}

    class _EpochStore(_DummyStore):
        enabled = True

        def fetch_recent_trades(self, limit: int = 500, since_iso: Any = None) -> List[Any]:
            seen_since["trades"] = since_iso
            all_rows = [
                {"strategy": "h1_pullback_cta", "net_pnl": -1.5, "closed_at": "2027-01-01T10:00:00+00:00"},
                {"strategy": "h1_pullback_cta", "net_pnl": -1.5, "closed_at": "2027-01-01T12:00:00+00:00"},
                {"strategy": "h1_pullback_cta", "net_pnl": -1.5, "closed_at": "2027-01-01T14:00:00+00:00"},
                {"strategy": "h1_pullback_cta", "net_pnl": 2.25, "closed_at": "2027-01-02T03:00:00+00:00"},
            ]
            if since_iso:
                return [r for r in all_rows if r["closed_at"] >= since_iso]
            return all_rows

        def fetch_peak_equity(self, since_iso: Any = None) -> Any:
            seen_since["peak"] = since_iso
            return 102.25 if since_iso else 5010.0

        def fetch_open_position(self) -> Any:
            return None

    class _StubEqAdapter:
        def get_equity(self) -> float:
            return 102.25

    settings = _make_settings(
        exchange_mode="mainnet",
        binance_quote_asset="USDC",
        equity_cap_usd=0.0,
        stats_epoch_utc=epoch,
    )
    runner = TradingBotRunner.__new__(TradingBotRunner)
    runner.settings = settings
    runner.adapter = _StubEqAdapter()  # type: ignore[assignment]
    runner.store = _EpochStore()  # type: ignore[assignment]
    runner.bandit = StrategyBanditAllocator()
    runner.day_key = "2027-01-02"
    runner.active_position = None
    runner.consec_losses = 0
    runner.cooldown_until = None
    runner.cumulative_net_pnl = 0.0

    runner._restore_state_from_store()
    assert seen_since == {"trades": epoch, "peak": epoch}
    assert runner.peak_equity == pytest.approx(102.25)
    assert runner.consec_losses == 0
    assert runner.cooldown_until is None
    assert runner.daily_pnl == pytest.approx(2.25)
    assert runner.cumulative_net_pnl == pytest.approx(2.25)

    # Part 2: Verify SupabaseStore query builder applies .gte() only when since_iso is non-empty
    gte_filters: List[Tuple[str, str, str]] = []

    class _FakeResp:
        def __init__(self, data: Any) -> None:
            self.data = data

    class _FakeQuery:
        def __init__(self, table_name: str) -> None:
            self.table_name = table_name

        def select(self, *_a: Any) -> "_FakeQuery":
            return self

        def eq(self, *_a: Any) -> "_FakeQuery":
            return self

        def gte(self, col: str, val: str) -> "_FakeQuery":
            gte_filters.append((self.table_name, col, val))
            return self

        def order(self, *_a: Any, **_kw: Any) -> "_FakeQuery":
            return self

        def limit(self, *_a: Any) -> "_FakeQuery":
            return self

        def execute(self) -> _FakeResp:
            if self.table_name == "equity_snapshots":
                return _FakeResp([{"equity_usd": 102.25}])
            return _FakeResp([{"net_pnl": 2.25}])

    class _FakeClient:
        def table(self, name: str) -> _FakeQuery:
            return _FakeQuery(name)

    store = SupabaseStore.__new__(SupabaseStore)
    store.settings = settings
    store.owner_id = "owner-1"
    store.client = _FakeClient()

    assert store.fetch_recent_trades(limit=50, since_iso=epoch) == [{"net_pnl": 2.25}]
    assert store.fetch_peak_equity(since_iso=epoch) == pytest.approx(102.25)
    assert gte_filters == [
        ("trades", "closed_at", epoch),
        ("equity_snapshots", "recorded_at", epoch),
    ]
    gte_filters.clear()
    store.fetch_recent_trades(limit=50)
    store.fetch_peak_equity()
    assert gte_filters == []


def test_binance_public_data_fallback_meta_usdc_specs(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_451(url: str, params: Any = None) -> Any:
        req = httpx.Request("GET", url)
        resp = httpx.Response(451, request=req)
        raise httpx.HTTPStatusError("451 geo-blocked", request=req, response=resp)

    pub_usdc = BinanceFuturesPublicData(testnet=False, quote_asset="USDC")
    monkeypatch.setattr(pub_usdc, "_get_json", raise_451)
    meta_usdc = pub_usdc.fetch_meta()
    assert "DOT" not in meta_usdc
    for sym in ("ETH", "SOL", "BNB", "AVAX", "LINK", "DOGE", "XRP"):
        assert sym in meta_usdc
    assert meta_usdc["AVAX"].sz_decimals == 2
    assert meta_usdc["AVAX"].min_qty == pytest.approx(0.01)
    assert meta_usdc["LINK"].min_notional == pytest.approx(5.0)

    pub_usdt = BinanceFuturesPublicData(testnet=False, quote_asset="USDT")
    monkeypatch.setattr(pub_usdt, "_get_json", raise_451)
    meta_usdt = pub_usdt.fetch_meta()
    assert "DOT" in meta_usdt
    assert meta_usdt["AVAX"].sz_decimals == 0
    assert meta_usdt["LINK"].min_notional == pytest.approx(20.0)


