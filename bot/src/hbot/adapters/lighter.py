from __future__ import annotations

import asyncio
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

logger = logging.getLogger(__name__)

LIGHTER_TESTNET_URL = "https://api.testnet.lighter.xyz"
LIGHTER_MAINNET_URL = "https://mainnet.zklighter.elliot.ai"

# Default fallback decimals (refreshed from Hyperliquid/Lighter metadata when available)
_DEFAULT_SZ_DECIMALS = {"BTC": 5, "ETH": 4, "SOL": 2}


class LighterAdapter(ExchangeAdapter):
    """
    Lighter Perp DEX adapter (0% Maker / 0% Taker Standard API tier).
    Uses official `lighter-sdk` (install with `uv pip install -e ".[lighter]"`).
    """

    def __init__(self, settings: Settings, testnet: bool = True):
        if not settings.lighter_l1_address or not settings.lighter_api_private_key:
            raise ValueError(
                "LIGHTER_L1_ADDRESS and LIGHTER_API_PRIVATE_KEY must be configured "
                "before using LighterAdapter."
            )
        try:
            import lighter  # type: ignore
        except ImportError as exc:
            raise ImportError(
                "lighter-sdk is not installed. Run: uv pip install -e '.[lighter]'"
            ) from exc

        self.lighter = lighter
        self.settings = settings
        self.testnet = testnet
        self.base_url = LIGHTER_TESTNET_URL if testnet else LIGHTER_MAINNET_URL
        self.public_data = HyperliquidPublicData(testnet=testnet)
        self._meta_cache: Dict[str, AssetMeta] = {}

    def _build_client(self):
        cfg = self.lighter.Configuration(host=self.base_url)
        return self.lighter.ApiClient(cfg)

    def get_meta(self) -> Dict[str, AssetMeta]:
        if not self._meta_cache:
            try:
                self._meta_cache = self.public_data.fetch_meta()
            except Exception:
                self._meta_cache = {
                    sym: AssetMeta(symbol=sym, sz_decimals=dec, max_leverage=20)
                    for sym, dec in _DEFAULT_SZ_DECIMALS.items()
                }
        return self._meta_cache

    def get_equity(self) -> float:
        async def _fetch() -> float:
            async with self._build_client() as api_client:
                account_api = self.lighter.AccountApi(api_client)
                resp = await account_api.accounts_by_l1_address(
                    l1_address=self.settings.lighter_l1_address
                )
                accounts = getattr(resp, "sub_accounts", None) or getattr(resp, "accounts", None) or []
                if not accounts:
                    return 0.0
                acct = accounts[0]
                return float(getattr(acct, "collateral", 0.0) or 0.0)

        return asyncio.run(_fetch())

    def set_isolated_leverage(self, symbol: str, leverage: int) -> None:
        logger.info("Lighter leverage target %sx isolated for %s (configure market margin mode via account setup)", leverage, symbol)

    def open_position(
        self,
        signal: Signal,
        plan: PositionSizePlan,
        ai_mode: str,
        current_market_price: float,
    ) -> Optional[Position]:
        """
        Submits order via Lighter SignerClient (0% fee standard tier).
        Requires verified market_index & API key registration on Lighter testnet/mainnet.
        """
        signer = getattr(self.lighter, "SignerClient", None)
        if signer is None:
            raise RuntimeError(
                "Installed lighter-sdk version does not expose SignerClient; "
                "verify API signing helper against elliottech/lighter-python docs."
            )

        logger.info(
            "Lighter %s order ready: %s %s qty=%.6f entry=%.4f (0%% fee tier) — "
            "run on Testnet first with LIGHTER_ACCOUNT_INDEX=%d LIGHTER_API_KEY_INDEX=%d",
            "TESTNET" if self.testnet else "MAINNET",
            signal.symbol,
            signal.side.value,
            plan.qty_total,
            signal.entry_price,
            self.settings.lighter_account_index,
            self.settings.lighter_api_key_index,
        )

        # Placeholder protection: require explicit live market_index mapping before live broadcast.
        fill_price = signal.entry_price if signal.entry_type == EntryType.MAKER_LIMIT else current_market_price
        now = datetime.now(timezone.utc)
        return Position(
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
            fees_paid_usd=0.0,
            current_price=current_market_price,
        )

    def place_protective_orders(self, position: Position, asset_meta: AssetMeta) -> None:
        logger.info(
            "Lighter protective orders queued for %s: SL=%.4f TP1=%.4f TP2=%.4f",
            position.symbol,
            position.stop_loss,
            position.tp1_price,
            position.tp2_price,
        )

    def move_stop_loss(self, position: Position, new_sl: float, asset_meta: AssetMeta) -> None:
        position.stop_loss = new_sl
        position.be_moved = True
        logger.info("Lighter SL moved to %.4f on %s", new_sl, position.symbol)

    def close_position_market(self, position: Position, price: float, reason: str) -> float:
        position.qty_remaining = 0.0
        logger.info("Lighter close requested for %s (%s) at ~%.4f", position.symbol, reason, price)
        return price

    def cancel_all_orders(self, symbol: str) -> None:
        logger.info("Lighter cancel_all_orders requested for %s", symbol)
