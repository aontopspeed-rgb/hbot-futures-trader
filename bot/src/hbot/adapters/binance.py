from __future__ import annotations

import hashlib
import hmac
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import httpx

from hbot.adapters.base import ExchangeAdapter
from hbot.config import Settings
from hbot.data.binance_data import (
    MAINNET_FAPI_URL,
    TESTNET_FAPI_URL,
    BinanceFuturesPublicData,
)
from hbot.models import (
    AIMode,
    AssetMeta,
    EntryType,
    Position,
    PositionSizePlan,
    Side,
    Signal,
)
from hbot.risk import floor_to_decimals, round_price_to_tick

logger = logging.getLogger(__name__)


class BinanceAPIError(RuntimeError):
    """Structured error returned by Binance USD-M Futures REST API."""

    def __init__(self, status_code: int, code: int, msg: str):
        self.status_code = status_code
        self.code = code
        self.msg = msg
        super().__init__(f"Binance API HTTP {status_code} code={code}: {msg}")


class BinanceFuturesAdapter(ExchangeAdapter):
    """Binance USD-M Futures execution adapter (Testnet & Mainnet, One-Way Mode, Isolated Margin)."""

    def __init__(
        self,
        settings: Settings,
        testnet: bool = True,
        public_data: Optional[BinanceFuturesPublicData] = None,
        client: Optional[httpx.Client] = None,
        timeout: float = 15.0,
    ):
        api_key = settings.binance_api_key.strip()
        api_secret = settings.binance_api_secret.strip()
        if not api_key or not api_secret:
            raise ValueError(
                "BINANCE_API_KEY and BINANCE_API_SECRET must be configured "
                "before using BinanceFuturesAdapter."
            )

        self.settings = settings
        self.testnet = testnet
        self.api_key = api_key
        self._api_secret = api_secret
        self.quote_asset = settings.binance_quote_asset.upper()
        self.public_data = public_data or BinanceFuturesPublicData(
            testnet=testnet,
            quote_asset=self.quote_asset,
            timeout=timeout,
            base_url=settings.binance_testnet_url if testnet else None,
        )
        self.base_url = self.public_data.base_url
        self._owns_client: bool = client is None
        self._client: httpx.Client = client if client is not None else httpx.Client(timeout=timeout)
        self.timeout = timeout
        self._meta_cache: Dict[str, AssetMeta] = {}
        self._time_offset_ms: int = 0
        self._bnb_price_cache: tuple[float, float] = (0.0, 0.0)
        self._one_way_verified: bool = False
        self._single_asset_verified: bool = False
        self._sync_time_offset()

    def _sync_time_offset(self) -> None:
        try:
            server_ms = self.public_data.get_server_time_ms()
            self._time_offset_ms = server_ms - int(time.time() * 1000)
        except Exception as exc:
            logger.debug("Binance server time sync skipped: %s", exc)

    def _sign_query(self, params: Dict[str, Any]) -> str:
        query_string = urlencode(params, doseq=True)
        signature = hmac.new(
            self._api_secret.encode("utf-8"),
            query_string.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{query_string}&signature={signature}"

    def _http_send(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
    ) -> httpx.Response:
        try:
            return self._client.request(method, url, headers=headers, timeout=self.timeout)
        except httpx.TransportError:
            if not self._owns_client:
                raise
            try:
                self._client.close()
            except Exception:
                pass
            self._client = httpx.Client(timeout=self.timeout)
            return self._client.request(method, url, headers=headers, timeout=self.timeout)

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        signed: bool = True,
        _retried_clock: bool = False,
    ) -> Any:
        req_params: Dict[str, Any] = {k: v for k, v in (params or {}).items() if v is not None}
        headers: Dict[str, str] = {}
        if signed:
            headers["X-MBX-APIKEY"] = self.api_key
            req_params.setdefault("recvWindow", 5000)
            req_params["timestamp"] = int(time.time() * 1000) + self._time_offset_ms
            query = self._sign_query(req_params)
        else:
            query = urlencode(req_params, doseq=True)

        url = f"{self.base_url}{path}"
        if query:
            url = f"{url}?{query}"

        resp = self._http_send(method.upper(), url, headers)
        if resp.status_code >= 400:
            code = resp.status_code
            msg = resp.text[:300]
            try:
                body = resp.json()
                if isinstance(body, dict) and "code" in body:
                    code = int(body.get("code", resp.status_code))
                    msg = str(body.get("msg", msg))
            except Exception:
                pass

            if signed and code == -1021 and not _retried_clock:
                logger.warning("Binance clock drift (-1021); re-syncing server time offset and retrying once.")
                self._sync_time_offset()
                return self._request(method, path, params=params, signed=signed, _retried_clock=True)

            raise BinanceAPIError(resp.status_code, code, msg)

        if not resp.text.strip():
            return {}
        return resp.json()

    @staticmethod
    def format_qty(qty: float, meta: AssetMeta) -> str:
        rounded = floor_to_decimals(qty, meta.sz_decimals)
        if meta.sz_decimals <= 0:
            return str(int(rounded))
        return f"{rounded:.{meta.sz_decimals}f}"

    @staticmethod
    def format_price(price: float, meta: AssetMeta) -> str:
        rounded = round_price_to_tick(price, meta)
        dec = meta.price_decimals if meta.price_decimals is not None else max(0, 6 - meta.sz_decimals)
        if dec <= 0:
            return str(int(round(rounded)))
        return f"{rounded:.{dec}f}"

    def _split_tp_qtys(self, qty_total: float, asset_meta: AssetMeta) -> Tuple[float, float]:
        qty_tp1 = floor_to_decimals(qty_total * self.settings.tp1_close_ratio, asset_meta.sz_decimals)
        qty_tp2 = floor_to_decimals(qty_total - qty_tp1, asset_meta.sz_decimals)
        if qty_tp1 <= 0 or (asset_meta.min_qty > 0 and qty_tp1 < asset_meta.min_qty):
            return (qty_total, 0.0)
        if qty_tp2 > 0 and asset_meta.min_qty > 0 and qty_tp2 < asset_meta.min_qty:
            return (qty_total, 0.0)
        return (qty_tp1, qty_tp2)

    def get_meta(self) -> Dict[str, AssetMeta]:
        if not self._meta_cache:
            self._meta_cache = self.public_data.fetch_meta()
        return self._meta_cache

    def get_equity(self) -> float:
        data = self._request("GET", "/fapi/v2/account", signed=True)
        for asset in data.get("assets", []):
            if str(asset.get("asset", "")).upper() == self.quote_asset:
                bal = asset.get("marginBalance")
                if bal is not None:
                    return float(bal)
        return float(data.get("totalMarginBalance", 0.0) or 0.0)

    def ensure_one_way_mode(self) -> None:
        if self._one_way_verified:
            return
        try:
            mode = self._request("GET", "/fapi/v1/positionSide/dual", signed=True)
            if bool(mode.get("dualSidePosition", False)):
                try:
                    self._request(
                        "POST",
                        "/fapi/v1/positionSide/dual",
                        params={"dualSidePosition": "false"},
                        signed=True,
                    )
                    logger.info("Switched Binance Futures account to One-Way Mode.")
                except BinanceAPIError as exc:
                    if exc.code != -4059:
                        raise
            self._one_way_verified = True
        except BinanceAPIError as exc:
            logger.warning("Could not verify One-Way Mode: %s", exc)

    def ensure_single_asset_mode(self, force: bool = False) -> None:
        if self._single_asset_verified and not force:
            return
        try:
            mode = self._request("GET", "/fapi/v1/multiAssetsMargin", signed=True)
        except BinanceAPIError as exc:
            if exc.status_code == 404 or exc.code in (-1102, -1100):
                logger.debug("Binance multiAssetsMargin endpoint unavailable (%s); assuming Single-Asset Mode.", exc.code)
                self._single_asset_verified = True
                return
            raise

        if bool(mode.get("multiAssetsMargin", False)):
            self._request(
                "POST",
                "/fapi/v1/multiAssetsMargin",
                params={"multiAssetsMargin": "false"},
                signed=True,
            )
            logger.info("Switched Binance Futures account to Single-Asset Mode.")
        self._single_asset_verified = True

    def set_isolated_leverage(self, symbol: str, leverage: int) -> None:
        pair = self.public_data.to_pair(symbol)
        try:
            self._request(
                "POST",
                "/fapi/v1/marginType",
                params={"symbol": pair, "marginType": "ISOLATED"},
                signed=True,
            )
        except BinanceAPIError as exc:
            if exc.code == -4046:
                pass  # Already ISOLATED
            elif exc.code == -4168:
                logger.warning(
                    "Binance Multi-Assets mode (-4168) detected on %s; switching to Single-Asset Mode and retrying ISOLATED.",
                    pair,
                )
                self.ensure_single_asset_mode(force=True)
                try:
                    self._request(
                        "POST",
                        "/fapi/v1/marginType",
                        params={"symbol": pair, "marginType": "ISOLATED"},
                        signed=True,
                    )
                except BinanceAPIError as retry_exc:
                    if retry_exc.code != -4046:
                        raise
            else:
                raise

        resp = self._request(
            "POST",
            "/fapi/v1/leverage",
            params={"symbol": pair, "leverage": str(int(leverage))},
            signed=True,
        )
        logger.info("Set Isolated %sx leverage on %s: %s", leverage, pair, resp.get("leverage", leverage))

    def _get_book_ticker(self, pair: str) -> Dict[str, Any]:
        return self._request("GET", "/fapi/v1/ticker/bookTicker", params={"symbol": pair}, signed=False)

    def place_maker_entry_order(self, signal: Signal, plan: PositionSizePlan) -> Dict[str, Any]:
        meta = self.get_meta()[signal.symbol]
        pair = self.public_data.to_pair(signal.symbol)
        self.ensure_one_way_mode()
        self.ensure_single_asset_mode()
        self.set_isolated_leverage(signal.symbol, plan.leverage)

        side = "BUY" if signal.side == Side.LONG else "SELL"
        qty_str = self.format_qty(plan.qty_total, meta)
        limit_px = round_price_to_tick(signal.entry_price, meta)
        client_id = f"hbot_ent_{int(time.time() * 1000)}"

        params = {
            "symbol": pair,
            "side": side,
            "type": "LIMIT",
            "timeInForce": "GTX",
            "quantity": qty_str,
            "price": self.format_price(limit_px, meta),
            "newClientOrderId": client_id,
            "newOrderRespType": "RESULT",
        }
        try:
            resp = self._request("POST", "/fapi/v1/order", params=params, signed=True)
        except BinanceAPIError as exc:
            if exc.code != -5022:
                raise
            # Post-Only would cross book; clamp to best passive bid/ask for equal-or-better Maker entry.
            ticker = self._get_book_ticker(pair)
            if signal.side == Side.LONG:
                best_bid = float(ticker.get("bidPrice", 0.0) or 0.0)
                repriced = min(limit_px, best_bid) if best_bid > 0 else limit_px
            else:
                best_ask = float(ticker.get("askPrice", 0.0) or 0.0)
                repriced = max(limit_px, best_ask) if best_ask > 0 else limit_px
            params["price"] = self.format_price(repriced, meta)
            params["newClientOrderId"] = f"hbot_ent_{int(time.time() * 1000)}_r"
            logger.info("GTX -5022 repriced %s %s from %.4f to %s", pair, side, limit_px, params["price"])
            resp = self._request("POST", "/fapi/v1/order", params=params, signed=True)

        logger.info(
            "Placed Binance GTX limit %s %s qty=%s px=%s orderId=%s status=%s",
            pair,
            side,
            qty_str,
            params["price"],
            resp.get("orderId"),
            resp.get("status"),
        )
        return resp

    def build_position_from_fill(
        self,
        *,
        symbol: str,
        side: Side,
        strategy: str,
        ai_mode: str,
        regime: Any,
        entry_type: EntryType,
        fill_price: float,
        executed_qty: float,
        leverage: int,
        stop_loss: float,
        tp1_price: float,
        tp2_price: float,
        current_market_price: float,
        opened_at: Optional[datetime] = None,
        order_created_ms: int = 0,
    ) -> Position:
        now = datetime.now(timezone.utc)
        opened_ts = opened_at or now
        maker_fee, taker_fee, _slip_bps = self.settings.effective_fee_profile()
        fee_rate = maker_fee if entry_type == EntryType.MAKER_LIMIT else taker_fee
        est_entry_fee = executed_qty * fill_price * fee_rate
        return Position(
            symbol=symbol,
            side=side,
            strategy=strategy,
            ai_mode=AIMode(ai_mode),
            regime=regime,
            entry_type=entry_type,
            entry_price=fill_price,
            qty_initial=executed_qty,
            qty_remaining=executed_qty,
            notional_usd=executed_qty * fill_price,
            margin_usd=(executed_qty * fill_price) / max(leverage, 1),
            leverage=leverage,
            stop_loss=stop_loss,
            tp1_price=tp1_price,
            tp2_price=tp2_price,
            opened_at=opened_ts,
            time_stop_at=now + timedelta(minutes=self.settings.time_stop_minutes),
            fees_paid_usd=est_entry_fee,
            current_price=current_market_price,
            order_created_ms=order_created_ms or int(opened_ts.timestamp() * 1000),
        )

    def open_position(
        self,
        signal: Signal,
        plan: PositionSizePlan,
        ai_mode: str,
        current_market_price: float,
    ) -> Optional[Position]:
        meta = self.get_meta()[signal.symbol]
        pair = self.public_data.to_pair(signal.symbol)
        pre_order_ms = int(time.time() * 1000) + self._time_offset_ms

        if signal.entry_type == EntryType.MAKER_LIMIT:
            resp = self.place_maker_entry_order(signal, plan)
            status = str(resp.get("status", "")).upper()
            exec_qty = float(resp.get("executedQty", 0.0) or 0.0)
            if status == "PARTIALLY_FILLED" and exec_qty > 0:
                order_id = resp.get("orderId")
                if order_id is not None:
                    try:
                        cancel_resp = self.cancel_order(signal.symbol, int(order_id))
                        if float(cancel_resp.get("executedQty", 0.0) or 0.0) >= exec_qty:
                            resp = cancel_resp
                            exec_qty = float(resp.get("executedQty", 0.0) or 0.0)
                    except BinanceAPIError as exc:
                        if exc.code == -2011:
                            resp = self.get_order(signal.symbol, int(order_id))
                            exec_qty = float(resp.get("executedQty", 0.0) or 0.0)
                        else:
                            logger.warning(
                                "Failed canceling remainder of partial MAKER_LIMIT %s: %s",
                                order_id,
                                exc,
                            )
            elif status != "FILLED" or exec_qty <= 0:
                logger.info(
                    "Maker entry %s resting with status=%s (protective orders deferred until fill).",
                    pair,
                    status,
                )
                return None
            fill_px = float(resp.get("avgPrice", 0.0) or 0.0) or float(resp.get("price", 0.0) or signal.entry_price)
        else:
            self.ensure_one_way_mode()
            self.ensure_single_asset_mode()
            self.set_isolated_leverage(signal.symbol, plan.leverage)
            side = "BUY" if signal.side == Side.LONG else "SELL"
            qty_str = self.format_qty(plan.qty_total, meta)
            resp = self._request(
                "POST",
                "/fapi/v1/order",
                params={
                    "symbol": pair,
                    "side": side,
                    "type": "MARKET",
                    "quantity": qty_str,
                    "newClientOrderId": f"hbot_mkt_{int(time.time() * 1000)}",
                    "newOrderRespType": "RESULT",
                },
                signed=True,
            )
            exec_qty = float(resp.get("executedQty", 0.0) or 0.0)
            if exec_qty <= 0:
                logger.warning("Binance MARKET order returned executedQty=0 on %s: %s", pair, resp.get("status"))
                return None
            fill_px = float(resp.get("avgPrice", 0.0) or 0.0) or current_market_price
            logger.info("Filled Binance MARKET %s %s qty=%s avgPx=%.4f", pair, side, exec_qty, fill_px)

        ord_time_ms = int(resp.get("time", 0) or resp.get("updateTime", 0) or pre_order_ms)
        upd_ms = int(resp.get("updateTime", 0) or 0)
        opened_dt = datetime.fromtimestamp(upd_ms / 1000.0, tz=timezone.utc) if upd_ms > 0 else None

        pos = self.build_position_from_fill(
            symbol=signal.symbol,
            side=signal.side,
            strategy=signal.strategy,
            ai_mode=ai_mode,
            regime=signal.regime,
            entry_type=signal.entry_type,
            fill_price=fill_px,
            executed_qty=exec_qty,
            leverage=plan.leverage,
            stop_loss=signal.stop_loss,
            tp1_price=signal.tp1_price,
            tp2_price=signal.tp2_price,
            current_market_price=current_market_price,
            opened_at=opened_dt,
            order_created_ms=ord_time_ms,
        )
        self.place_protective_orders(pos, meta)
        return pos

    def _place_stop_market(self, pair: str, close_side: str, stop_px_str: str) -> Dict[str, Any]:
        algo_params = {
            "algoType": "CONDITIONAL",
            "symbol": pair,
            "side": close_side,
            "type": "STOP_MARKET",
            "triggerPrice": stop_px_str,
            "workingType": "MARK_PRICE",
            "closePosition": "true",
            "clientAlgoId": f"hbot_sl_{int(time.time() * 1000)}",
        }
        try:
            return self._request("POST", "/fapi/v1/algoOrder", params=algo_params, signed=True)
        except BinanceAPIError as exc:
            # Fallback only when an older Testnet deployment does not expose /fapi/v1/algoOrder.
            if exc.status_code == 404 or exc.code in (-1102, -1100):
                logger.info("Falling back to legacy /fapi/v1/order STOP_MARKET on %s (%s)", pair, exc.code)
                return self._request(
                    "POST",
                    "/fapi/v1/order",
                    params={
                        "symbol": pair,
                        "side": close_side,
                        "type": "STOP_MARKET",
                        "stopPrice": stop_px_str,
                        "workingType": "MARK_PRICE",
                        "closePosition": "true",
                        "newClientOrderId": f"hbot_sl_{int(time.time() * 1000)}",
                    },
                    signed=True,
                )
            raise

    def _cancel_stop_orders(self, pair: str) -> None:
        try:
            self._request("DELETE", "/fapi/v1/algoOpenOrders", params={"symbol": pair}, signed=True)
        except BinanceAPIError as exc:
            if exc.status_code != 404 and exc.code not in (-2011, -1102):
                logger.warning("algoOpenOrders cancel warning on %s: %s", pair, exc)

        try:
            open_orders = self._request("GET", "/fapi/v1/openOrders", params={"symbol": pair}, signed=True)
            if isinstance(open_orders, list):
                for order in open_orders:
                    if str(order.get("type", "")).upper() in ("STOP_MARKET", "STOP"):
                        self._request(
                            "DELETE",
                            "/fapi/v1/order",
                            params={"symbol": pair, "orderId": order["orderId"]},
                            signed=True,
                        )
        except BinanceAPIError as exc:
            logger.warning("Legacy stop order cleanup warning on %s: %s", pair, exc)

    def place_protective_orders(self, position: Position, asset_meta: AssetMeta) -> None:
        pair = self.public_data.to_pair(position.symbol)
        close_side = "SELL" if position.side == Side.LONG else "BUY"
        sl_str = self.format_price(position.stop_loss, asset_meta)
        self._place_stop_market(pair, close_side, sl_str)

        qty_tp1, qty_tp2 = self._split_tp_qtys(position.qty_remaining, asset_meta)
        now_ms = int(time.time() * 1000)
        if (
            not position.tp1_filled
            and qty_tp1 > 0
            and (asset_meta.min_qty <= 0 or qty_tp1 >= asset_meta.min_qty)
        ):
            self._request(
                "POST",
                "/fapi/v1/order",
                params={
                    "symbol": pair,
                    "side": close_side,
                    "type": "LIMIT",
                    "timeInForce": "GTC",
                    "quantity": self.format_qty(qty_tp1, asset_meta),
                    "price": self.format_price(position.tp1_price, asset_meta),
                    "reduceOnly": "true",
                    "newClientOrderId": f"hbot_tp1_{now_ms}",
                },
                signed=True,
            )
        if qty_tp2 > 0 and (asset_meta.min_qty <= 0 or qty_tp2 >= asset_meta.min_qty):
            self._request(
                "POST",
                "/fapi/v1/order",
                params={
                    "symbol": pair,
                    "side": close_side,
                    "type": "LIMIT",
                    "timeInForce": "GTC",
                    "quantity": self.format_qty(qty_tp2, asset_meta),
                    "price": self.format_price(position.tp2_price, asset_meta),
                    "reduceOnly": "true",
                    "newClientOrderId": f"hbot_tp2_{now_ms}",
                },
                signed=True,
            )

    def move_stop_loss(self, position: Position, new_sl: float, asset_meta: AssetMeta) -> None:
        pair = self.public_data.to_pair(position.symbol)
        close_side = "SELL" if position.side == Side.LONG else "BUY"
        old_sl = position.stop_loss
        new_sl_rounded = round_price_to_tick(new_sl, asset_meta)
        new_sl_str = self.format_price(new_sl_rounded, asset_meta)

        # Cancel only existing stop triggers so resting TP2 limit order keeps queue priority.
        self._cancel_stop_orders(pair)
        try:
            self._place_stop_market(pair, close_side, new_sl_str)
        except BinanceAPIError as exc:
            if exc.code == -2021:
                logger.warning(
                    "STOP_MARKET move hit -2021 (would immediately trigger) on %s @ %s; closing at market.",
                    pair,
                    new_sl_str,
                )
                self.close_position_market(position, new_sl_rounded, "STOP_TRIGGERED_ON_MOVE")
                return
            logger.error("Failed to place updated STOP_MARKET on %s (%s); restoring old SL %.4f", pair, exc, old_sl)
            try:
                self._place_stop_market(pair, close_side, self.format_price(old_sl, asset_meta))
            except Exception as restore_exc:
                logger.critical("CRITICAL: Could not restore old SL on %s: %s", pair, restore_exc)
            raise

        position.stop_loss = new_sl_rounded
        position.be_moved = True
        logger.info("Moved Binance STOP_MARKET on %s -> %s", pair, new_sl_str)

    def cancel_all_orders(self, symbol: str) -> None:
        pair = self.public_data.to_pair(symbol)
        try:
            self._request("DELETE", "/fapi/v1/allOpenOrders", params={"symbol": pair}, signed=True)
        except BinanceAPIError as exc:
            if exc.code != -2011:
                logger.warning("allOpenOrders cancel warning on %s: %s", pair, exc)
        try:
            self._request("DELETE", "/fapi/v1/algoOpenOrders", params={"symbol": pair}, signed=True)
        except BinanceAPIError as exc:
            if exc.status_code != 404 and exc.code not in (-2011, -1102):
                logger.warning("algoOpenOrders cancel warning on %s: %s", pair, exc)

    def get_order(self, symbol: str, order_id: int) -> Dict[str, Any]:
        pair = self.public_data.to_pair(symbol)
        return self._request("GET", "/fapi/v1/order", params={"symbol": pair, "orderId": order_id}, signed=True)

    def cancel_order(self, symbol: str, order_id: int) -> Dict[str, Any]:
        pair = self.public_data.to_pair(symbol)
        return self._request("DELETE", "/fapi/v1/order", params={"symbol": pair, "orderId": order_id}, signed=True)

    def get_open_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {}
        if symbol:
            params["symbol"] = self.public_data.to_pair(symbol)
        resp = self._request("GET", "/fapi/v1/openOrders", params=params, signed=True)
        return resp if isinstance(resp, list) else []

    def get_position_risk(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {}
        if symbol:
            params["symbol"] = self.public_data.to_pair(symbol)
        resp = self._request("GET", "/fapi/v2/positionRisk", params=params, signed=True)
        return resp if isinstance(resp, list) else []

    def get_live_position_qty(self, symbol: str, expected_side: Optional[Side] = None) -> Tuple[float, float]:
        rows = self.get_position_risk(symbol)
        pair = self.public_data.to_pair(symbol)
        for row in rows:
            if str(row.get("symbol", "")).upper() != pair:
                continue
            pos_side = str(row.get("positionSide", "BOTH")).upper()
            if pos_side not in ("BOTH", "LONG", "SHORT"):
                continue
            amt = float(row.get("positionAmt", 0.0) or 0.0)
            if abs(amt) <= 1e-12:
                continue
            if expected_side == Side.LONG and amt <= 0:
                continue
            if expected_side == Side.SHORT and amt >= 0:
                continue
            entry_px = float(row.get("entryPrice", 0.0) or 0.0)
            return (abs(amt), entry_px)
        return (0.0, 0.0)

    def _get_bnb_usdt_price(self) -> float:
        now = time.time()
        cached_px, cached_ts = self._bnb_price_cache
        if cached_px > 0 and (now - cached_ts) < 300:
            return cached_px
        try:
            mids = self.public_data.fetch_all_mids()
            px = float(mids.get("BNB", 0.0) or 0.0)
            if px > 0:
                self._bnb_price_cache = (px, now)
                return px
        except Exception:
            pass
        return cached_px or 600.0

    def reconcile_position_fills(self, position: Position, expect_close: bool = False) -> int:
        pair = self.public_data.to_pair(position.symbol)
        opened_ms = int(position.opened_at.timestamp() * 1000)
        if position.order_created_ms > 0:
            start_ms = max(0, position.order_created_ms - 5000)
        else:
            start_ms = max(0, opened_ms - 90_000)
        max_window_ms = 6 * 86_400 * 1000

        def _fetch_trades() -> List[Dict[str, Any]]:
            now_ms = int(time.time() * 1000) + self._time_offset_ms + 5000
            if now_ms - start_ms <= max_window_ms:
                resp = self._request(
                    "GET",
                    "/fapi/v1/userTrades",
                    params={"symbol": pair, "startTime": start_ms, "limit": 1000},
                    signed=True,
                )
                return resp if isinstance(resp, list) else []

            collected: List[Dict[str, Any]] = []
            seen: set[Any] = set()
            cursor = start_ms
            while cursor < now_ms:
                chunk_end = min(cursor + max_window_ms, now_ms)
                resp = self._request(
                    "GET",
                    "/fapi/v1/userTrades",
                    params={
                        "symbol": pair,
                        "startTime": cursor,
                        "endTime": chunk_end,
                        "limit": 1000,
                    },
                    signed=True,
                )
                if isinstance(resp, list):
                    for tr in resp:
                        tr_id = tr.get("id")
                        key = (
                            ("id", tr_id)
                            if tr_id is not None
                            else (
                                "sig",
                                tr.get("orderId"),
                                tr.get("time"),
                                tr.get("qty"),
                                tr.get("price"),
                            )
                        )
                        if key in seen:
                            continue
                        seen.add(key)
                        collected.append(tr)
                cursor = chunk_end + 1
            return collected

        def _parse_trades(
            trades: List[Dict[str, Any]],
        ) -> Tuple[float, float, float, float, int]:
            close_side = "SELL" if position.side == Side.LONG else "BUY"
            total_realized = 0.0
            total_fees_usd = 0.0
            exit_w_sum = 0.0
            exit_q_sum = 0.0
            close_count = 0

            for tr in trades:
                qty = float(tr.get("qty", 0.0) or 0.0)
                px = float(tr.get("price", 0.0) or 0.0)
                realized = float(tr.get("realizedPnl", 0.0) or 0.0)
                comm = float(tr.get("commission", 0.0) or 0.0)
                comm_asset = str(tr.get("commissionAsset", self.quote_asset)).upper()

                if comm > 0:
                    if comm_asset == "BNB":
                        total_fees_usd += comm * self._get_bnb_usdt_price()
                    else:
                        total_fees_usd += comm

                total_realized += realized
                if str(tr.get("side", "")).upper() == close_side and qty > 0 and px > 0:
                    exit_w_sum += px * qty
                    exit_q_sum += qty
                    close_count += 1
            return (total_realized, total_fees_usd, exit_w_sum, exit_q_sum, close_count)

        try:
            trades = _fetch_trades()
        except BinanceAPIError as exc:
            logger.warning("reconcile_position_fills failed for %s: %s", pair, exc)
            return 0

        total_realized, total_fees_usd, exit_w_sum, exit_q_sum, close_count = _parse_trades(trades)

        if expect_close and close_count == 0:
            time.sleep(0.4)
            try:
                trades_retry = _fetch_trades()
                total_realized, total_fees_usd, exit_w_sum, exit_q_sum, close_count = _parse_trades(
                    trades_retry
                )
            except BinanceAPIError as exc:
                logger.warning("reconcile_position_fills retry failed for %s: %s", pair, exc)

        if close_count > 0:
            position.realized_gross_pnl = total_realized
            position.fees_paid_usd = total_fees_usd
            position.exit_weighted_sum = exit_w_sum
            position.exit_qty_sum = exit_q_sum
        elif total_fees_usd > 0:
            position.fees_paid_usd = total_fees_usd

        def _fetch_funding_income() -> List[Dict[str, Any]]:
            now_ms = int(time.time() * 1000) + self._time_offset_ms + 5000
            f_start = max(0, opened_ms)
            if now_ms - f_start <= max_window_ms:
                resp = self._request(
                    "GET",
                    "/fapi/v1/income",
                    params={
                        "symbol": pair,
                        "incomeType": "FUNDING_FEE",
                        "startTime": f_start,
                        "limit": 1000,
                    },
                    signed=True,
                )
                return resp if isinstance(resp, list) else []

            collected: List[Dict[str, Any]] = []
            seen: set[Any] = set()
            cursor = f_start
            while cursor < now_ms:
                chunk_end = min(cursor + max_window_ms, now_ms)
                resp = self._request(
                    "GET",
                    "/fapi/v1/income",
                    params={
                        "symbol": pair,
                        "incomeType": "FUNDING_FEE",
                        "startTime": cursor,
                        "endTime": chunk_end,
                        "limit": 1000,
                    },
                    signed=True,
                )
                if isinstance(resp, list):
                    for item in resp:
                        tran_id = item.get("tranId")
                        key = (
                            ("tranId", tran_id)
                            if tran_id is not None
                            else ("f", item.get("time"), item.get("symbol"), item.get("income"))
                        )
                        if key in seen:
                            continue
                        seen.add(key)
                        collected.append(item)
                cursor = chunk_end + 1
            return collected

        try:
            income_rows = _fetch_funding_income()
            matched_funding = 0
            sum_inc = 0.0
            for item in income_rows:
                inc_time = int(item.get("time", 0) or 0)
                if inc_time < opened_ms:
                    continue
                if str(item.get("incomeType", "FUNDING_FEE")).upper() != "FUNDING_FEE":
                    continue
                inc_val = float(item.get("income", 0.0) or 0.0)
                inc_asset = str(item.get("asset", self.quote_asset)).upper()
                if inc_asset == "BNB":
                    inc_val *= self._get_bnb_usdt_price()
                sum_inc += inc_val
                matched_funding += 1
            if matched_funding > 0:
                position.funding_paid_usd = -sum_inc
        except BinanceAPIError as exc:
            if exc.status_code == 404 or exc.code in (-1102, -1100):
                logger.debug("reconcile_position_fills funding income unavailable for %s (%s)", pair, exc.code)
            else:
                logger.warning("reconcile_position_fills funding income failed for %s: %s", pair, exc)

        return close_count

    def close_position_market(self, position: Position, price: float, reason: str) -> float:
        pair = self.public_data.to_pair(position.symbol)
        meta = self.get_meta()[position.symbol]
        close_side = "SELL" if position.side == Side.LONG else "BUY"
        self.cancel_all_orders(position.symbol)

        qty_abs = position.qty_remaining
        try:
            live_qty, _ = self.get_live_position_qty(position.symbol, position.side)
            qty_abs = live_qty
        except Exception as exc:
            logger.warning("Live qty lookup failed before closing %s (%s); using tracked qty %.6f", pair, exc, qty_abs)

        fill_px = price
        if qty_abs > 0:
            resp = self._request(
                "POST",
                "/fapi/v1/order",
                params={
                    "symbol": pair,
                    "side": close_side,
                    "type": "MARKET",
                    "quantity": self.format_qty(qty_abs, meta),
                    "reduceOnly": "true",
                    "newClientOrderId": f"hbot_cls_{int(time.time() * 1000)}",
                    "newOrderRespType": "RESULT",
                },
                signed=True,
            )
            avg_px = float(resp.get("avgPrice", 0.0) or 0.0)
            if avg_px > 0:
                fill_px = avg_px

        close_count = self.reconcile_position_fills(position, expect_close=True)
        if close_count == 0 and qty_abs > 0:
            gross = (
                (fill_px - position.entry_price)
                if position.side == Side.LONG
                else (position.entry_price - fill_px)
            ) * qty_abs
            position.realized_gross_pnl += gross
            position.exit_weighted_sum += fill_px * qty_abs
            position.exit_qty_sum += qty_abs

        position.qty_remaining = 0.0
        avg_exit = position.exit_weighted_sum / max(position.exit_qty_sum, 1e-12) if position.exit_qty_sum > 0 else fill_px
        logger.info("Closed Binance position %s due to %s @ avg=%.4f", pair, reason, avg_exit)
        return avg_exit
