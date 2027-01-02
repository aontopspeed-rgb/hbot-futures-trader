from __future__ import annotations

from typing import Any, List, Literal, Optional

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings with conservative defaults tailored for $100 Hyperliquid capital."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # Runtime mode
    exchange_venue: Literal["hyperliquid", "lighter", "binance"] = "hyperliquid"
    exchange_mode: Literal["paper", "testnet", "mainnet"] = "paper"
    # 1h (Round 3 CTA validated 365d) | 15m (Round 2) | 5m (legacy scalp)
    timeframe: Literal["5m", "15m", "1h"] = "1h"
    ai_mode: Literal["RULE_ONLY", "AI_HYBRID"] = "AI_HYBRID"
    adaptive_mode: Literal["STATIC", "APPROVAL_REQUIRED", "AUTO_ADAPT"] = "APPROVAL_REQUIRED"
    symbols_raw: str = Field(
        default="BTC,ETH,SOL",
        validation_alias=AliasChoices("symbols_raw", "SYMBOLS", "SYMBOLS_RAW"),
    )
    active_strategies_raw: str = Field(
        default="h1_pullback_cta,h1_donchian_48",
        validation_alias=AliasChoices("active_strategies_raw", "ACTIVE_STRATEGIES", "ACTIVE_STRATEGIES_RAW"),
    )
    # Cross-sectional Top-K daily trend scanner & M5a gates (defaults disabled for backward compat)
    top_k_symbols: int = Field(
        default=0,
        validation_alias=AliasChoices("top_k_symbols", "TOP_K_SYMBOLS"),
    )
    macro_min_adx_1d: float = Field(
        default=0.0,
        validation_alias=AliasChoices("macro_min_adx_1d", "MACRO_MIN_ADX_1D"),
    )
    macro_min_spread_1d: float = Field(
        default=0.0,
        validation_alias=AliasChoices("macro_min_spread_1d", "MACRO_MIN_SPREAD_1D"),
    )
    macro_require_1d_slope: bool = Field(
        default=False,
        validation_alias=AliasChoices("macro_require_1d_slope", "MACRO_REQUIRE_1D_SLOPE"),
    )
    donchian_min_adx_4h: float = Field(
        default=22.0,
        validation_alias=AliasChoices("donchian_min_adx_4h", "DONCHIAN_MIN_ADX_4H"),
    )

    # $100 Pilot / 10,000 THB Capital & risk rules
    initial_capital: float = 100.0
    leverage: int = 5
    risk_per_trade_pct: float = 0.01
    max_notional_usd: float = 250.0
    min_notional_usd: float = 15.0
    max_open_positions: int = 1
    daily_loss_limit_pct: float = 0.03
    max_consec_losses: int = 3
    cooldown_minutes: int = 120
    equity_floor_usd: float = 80.0
    equity_cap_usd: float = 0.0  # >0 simulates a virtual sub-account base (e.g. 100.0 on $5,000 Binance Demo)
    tp1_close_ratio: float = 0.45
    be_fee_buffer_pct: float = 0.0010
    time_stop_minutes: int = 0
    runner_trail_atr_mult: float = 2.3

    # Stop loss floors by symbol (prevents fee drag & noise stop-outs)
    min_sl_pct_default: float = 0.0060
    max_sl_pct: float = 0.0180

    # Fee & execution model (Hyperliquid defaults; Lighter returns 0% fees)
    maker_fee_rate: float = 0.00015
    taker_fee_rate: float = 0.00045
    slippage_bps: float = 2.0
    lighter_slippage_bps: float = 3.5
    funding_rate_8h: float = 0.0001

    # Hyperliquid credentials (Agent / API Wallet only — no withdraw rights)
    hyperliquid_account_address: str = ""
    hyperliquid_api_wallet_private_key: str = ""

    # Lighter DEX credentials (Standard 0% fee API tier)
    lighter_l1_address: str = ""
    lighter_api_private_key: str = ""
    lighter_api_key_index: int = 2
    lighter_account_index: int = 0

    # Binance USD-M Futures credentials & fee profile (Trade-only API key, NO Withdraw permission)
    binance_api_key: str = ""
    binance_api_secret: str = ""
    binance_quote_asset: Literal["USDT", "USDC"] = "USDT"
    binance_testnet_url: str = "https://demo-fapi.binance.com"
    binance_maker_fee_rate: float = 0.00018
    binance_taker_fee_rate: float = 0.00045
    binance_usdc_maker_fee_rate: float = 0.0
    binance_usdc_taker_fee_rate: float = 0.00040
    binance_slippage_bps: float = 1.5

    # Optional runtime DynamicPlaybook (set programmatically by MetaCoach / backtest)
    playbook: Optional[Any] = None

    # Google AI Ultra / Gemini API
    gemini_api_key: str = ""
    gemini_flash_model: str = "gemini-3.5-flash-lite"
    gemini_pro_model: str = "gemini-3.5-flash-lite"
    gemini_fallback_model: str = "gemini-3.8-flash"
    ai_timeout_sec: float = 6.0
    ai_timeout_action: Literal["SKIP", "FALLBACK_RULE"] = "SKIP"
    regime_refresh_minutes: int = 120

    # Supabase Pro
    supabase_url: str = ""
    supabase_service_role_key: str = ""
    bot_owner_id: str = ""
    bot_instance: str = "primary"
    stats_epoch_utc: str = Field(
        default="",
        validation_alias=AliasChoices("stats_epoch_utc", "STATS_EPOCH_UTC"),
    )

    # Telegram notifications
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    @property
    def symbols(self) -> List[str]:
        return [s.strip().upper() for s in self.symbols_raw.split(",") if s.strip()]

    @property
    def active_strategies(self) -> List[str]:
        return [s.strip() for s in self.active_strategies_raw.split(",") if s.strip()]

    def min_sl_pct_for(self, symbol: str) -> float:
        if self.timeframe == "1h":
            return 0.0080
        if self.timeframe == "15m":
            return 0.0060
        sym = symbol.upper()
        if sym in ("BTC", "ETH"):
            return 0.0040
        if sym == "SOL":
            return 0.0060
        return self.min_sl_pct_default

    def effective_max_sl_pct(self) -> float:
        if self.timeframe == "1h":
            return 0.0600
        return self.max_sl_pct

    def effective_fee_profile(self) -> tuple[float, float, float]:
        """Returns (maker_fee_rate, taker_fee_rate, slippage_bps) for the active venue."""
        if self.exchange_venue == "lighter":
            return (0.0, 0.0, self.lighter_slippage_bps)
        if self.exchange_venue == "binance":
            if self.binance_quote_asset.upper() == "USDC":
                return (
                    self.binance_usdc_maker_fee_rate,
                    self.binance_usdc_taker_fee_rate,
                    self.binance_slippage_bps,
                )
            return (self.binance_maker_fee_rate, self.binance_taker_fee_rate, self.binance_slippage_bps)
        return (self.maker_fee_rate, self.taker_fee_rate, self.slippage_bps)

    @field_validator("risk_per_trade_pct")
    @classmethod
    def _validate_risk(cls, value: float) -> float:
        if not (0 < value <= 0.05):
            raise ValueError("risk_per_trade_pct must be between 0 and 0.05")
        return value

    @field_validator("tp1_close_ratio")
    @classmethod
    def _validate_tp1_ratio(cls, value: float) -> float:
        if not (0.2 <= value <= 0.9):
            raise ValueError("tp1_close_ratio must be between 0.2 and 0.9")
        return value

    @field_validator("top_k_symbols")
    @classmethod
    def _validate_top_k(cls, value: int) -> int:
        if value < 0:
            raise ValueError("top_k_symbols must be >= 0")
        return value
