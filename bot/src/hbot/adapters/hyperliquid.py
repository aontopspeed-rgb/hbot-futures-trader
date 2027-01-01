from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

from hbot.adapters.base import ExchangeAdapter
from hbot.config import Settings
from hbot.data.hyperliquid_data import HyperliquidPublicData
from hbot.models import (
    AIMode,
    AssetMeta,
    EntryType,
    Position,
    PositionSizePlan,
    Side,
    Signal,
)
from hbot.risk import floor_to_decimals, round_price_sigfigs

logger = logging.getLogger(__name__)


class HyperliquidAdapter(ExchangeAdapter):
    """Hyperliquid Testnet/Mainnet execution adapter using Agent/API Wallet (no withdraw rights)."""

    def __init__(self, settings: Settings, testnet: bool = True):
        if not settings.hyperliquid_account_address or not settings.hyperliquid_api_wallet_private_key:
            raise ValueError(
                "HYPERLIQUID_ACCOUNT_ADDRESS and HYPERLIQUID_API_WALLET_PRIVATE_KEY "
                "must be configured before using HyperliquidAdapter."
            )

        from eth_account import Account
        from hyperliquid.exchange import Exchange
        from hyperliquid.info import Info
        from hyperliquid.utils import constants

        self.settings = settings
        self.testnet = testnet
        self.base_url = constants.TESTNET_API_URL if testnet else constants.MAINNET_API_URL
        self.account_address = settings.hyperliquid_account_address
        self.agent_wallet = Account.from_key(settings.hyperliquid_api_wallet_private_key)
        self.info = Info(self.base_url, skip_ws=True)
        self.exchange = Exchange(
            self.agent_wallet,
            self.base_url,
            account_address=self.account_address,
        )
        self.public_data = HyperliquidPublicData(testnet=testnet)
        self._meta_cache: Dict[str, AssetMeta] = {}

    def get_meta(self) -> Dict[str, AssetMeta]:
        if not self._meta_cache:
            self._meta_cache = self.public_data.fetch_meta()
        return self._meta_cache

    def get_equity(self) -> float:
        state = self.info.user_state(self.account_address)
        margin_summary = state.get("marginSummary", {})
        return float(margin_summary.get("accountValue", 0.0) or 0.0)

    def set_isolated_leverage(self, symbol: str, leverage: int) -> None:
        resp = self.exchange.update_leverage(leverage, symbol.upper(), is_cross=False)
        logger.info("Set Isolated %sx leverage on %s: %s", leverage, symbol, resp)

    def open_position(
        self,
        signal: Signal,
        plan: PositionSizePlan,
        ai_mode: str,
        current_market_price: float,
    ) -> Optional[Position]:
        meta = self.get_meta()[signal.symbol]
        self.set_isolated_leverage(signal.symbol, plan.leverage)
        is_buy = signal.side == Side.LONG

        if signal.entry_type == EntryType.MAKER_LIMIT:
            px = round_price_sigfigs(signal.entry_price, meta.sz_decimals)
            order_type = {"limit": {"tif": "Alo"}}  # Post-Only Maker
            resp = self.exchange.order(
                signal.symbol,
                is_buy,
                plan.qty_total,
                px,
                order_type,
                reduce_only=False,
            )
            fill_price = px
            logger.info("Placed Maker Alo entry %s %s qty=%s px=%s resp=%s", signal.symbol, signal.side.value, plan.qty_total, px, resp)
            # Note: live fill confirmation should poll user_state/open_orders in production loop
        else:
            resp = self.exchange.market_open(signal.symbol, is_buy, plan.qty_total, slippage=0.002)
            fill_price = current_market_price
            logger.info("Placed Market entry %s %s qty=%s resp=%s", signal.symbol, signal.side.value, plan.qty_total, resp)

        status = (resp or {}).get("status")
        if status != "ok":
            logger.warning("Order rejected on %s: %s", signal.symbol, resp)
            return None

        now = datetime.now(timezone.utc)
        pos = Position(
            symbol=signal.symbol,
            side=signal.side,
            strategy=signal.strategy,
            ai_mode=AIMode(ai_mode),
            regime=signal.regime,
            entry_type=signal.entry_type,
            entry_price=fill_price,
            qty_initial=plan.qty_total,
            qty_remaining=plan.qty_total,
            notional_usd=plan.qty_total * fill_price,
            margin_usd=(plan.qty_total * fill_price) / plan.leverage,
            leverage=plan.leverage,
            stop_loss=signal.stop_loss,
            tp1_price=signal.tp1_price,
            tp2_price=signal.tp2_price,
            opened_at=now,
            time_stop_at=now + timedelta(minutes=self.settings.time_stop_minutes),
            current_price=current_market_price,
        )
        self.place_protective_orders(pos, meta)
        return pos

    def place_protective_orders(self, position: Position, asset_meta: AssetMeta) -> None:
        close_is_buy = position.side == Side.SHORT
        sl_px = round_price_sigfigs(position.stop_loss, asset_meta.sz_decimals)
        tp1_px = round_price_sigfigs(position.tp1_price, asset_meta.sz_decimals)
        tp2_px = round_price_sigfigs(position.tp2_price, asset_meta.sz_decimals)

        # Hard Stop Loss trigger on exchange (reduce_only=True)
        self.exchange.order(
            position.symbol,
            close_is_buy,
            position.qty_remaining,
            sl_px,
            {"trigger": {"triggerPx": sl_px, "isMarket": True, "tpsl": "sl"}},
            reduce_only=True,
        )

        # Partial TP1 (60%) & TP2 (40%) Maker Limit orders (reduce_only=True bypasses $10 min)
        qty_tp1 = floor_to_decimals(position.qty_initial * self.settings.tp1_close_ratio, asset_meta.sz_decimals)
        qty_tp2 = floor_to_decimals(position.qty_remaining - qty_tp1, asset_meta.sz_decimals)
        if qty_tp1 > 0:
            self.exchange.order(
                position.symbol,
                close_is_buy,
                qty_tp1,
                tp1_px,
                {"limit": {"tif": "Alo"}},
                reduce_only=True,
            )
        if qty_tp2 > 0:
            self.exchange.order(
                position.symbol,
                close_is_buy,
                qty_tp2,
                tp2_px,
                {"limit": {"tif": "Alo"}},
                reduce_only=True,
            )

    def move_stop_loss(self, position: Position, new_sl: float, asset_meta: AssetMeta) -> None:
        # Cancel existing SL trigger orders for this symbol, then place updated BE+fee SL
        self.cancel_all_orders(position.symbol)
        position.stop_loss = new_sl
        position.be_moved = True
        close_is_buy = position.side == Side.SHORT
        sl_px = round_price_sigfigs(new_sl, asset_meta.sz_decimals)
        self.exchange.order(
            position.symbol,
            close_is_buy,
            position.qty_remaining,
            sl_px,
            {"trigger": {"triggerPx": sl_px, "isMarket": True, "tpsl": "sl"}},
            reduce_only=True,
        )
        if position.qty_remaining > 0:
            tp2_px = round_price_sigfigs(position.tp2_price, asset_meta.sz_decimals)
            self.exchange.order(
                position.symbol,
                close_is_buy,
                position.qty_remaining,
                tp2_px,
                {"limit": {"tif": "Alo"}},
                reduce_only=True,
            )

    def close_position_market(self, position: Position, price: float, reason: str) -> float:
        self.cancel_all_orders(position.symbol)
        self.exchange.market_close(position.symbol)
        position.qty_remaining = 0.0
        logger.info("Market closed %s due to %s", position.symbol, reason)
        return price

    def cancel_all_orders(self, symbol: str) -> None:
        open_orders = self.info.open_orders(self.account_address)
        for o in open_orders:
            if str(o.get("coin", "")).upper() == symbol.upper():
                self.exchange.cancel(symbol.upper(), int(o["oid"]))
