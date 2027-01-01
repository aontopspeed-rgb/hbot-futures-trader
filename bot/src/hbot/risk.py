from __future__ import annotations

import math
from datetime import datetime
from typing import Optional, Tuple

from hbot.config import Settings
from hbot.models import AssetMeta, PositionSizePlan, Regime, Signal


def floor_to_decimals(value: float, decimals: int) -> float:
    factor = 10 ** max(decimals, 0)
    return math.floor(value * factor + 1e-12) / factor


def round_price_sigfigs(price: float, sz_decimals: int, is_perp: bool = True) -> float:
    """Hyperliquid price rule: <= 5 significant figures and <= (6 - szDecimals) decimals for perps."""
    if price <= 0:
        return 0.0
    max_decimals = (6 if is_perp else 8) - sz_decimals
    max_decimals = max(max_decimals, 0)
    sig_rounded = float(f"{price:.5g}")
    return round(sig_rounded, max_decimals)


def round_price_to_tick(price: float, asset_meta: AssetMeta, is_perp: bool = True) -> float:
    """Round price to exchange tick_size when available, else fallback to Hyperliquid sigfigs."""
    if price <= 0:
        return 0.0
    if asset_meta.tick_size is not None and asset_meta.tick_size > 0:
        ticks = round(price / asset_meta.tick_size)
        px = ticks * asset_meta.tick_size
        dec = asset_meta.price_decimals if asset_meta.price_decimals is not None else 8
        return round(px, max(dec, 0))
    return round_price_sigfigs(price, asset_meta.sz_decimals, is_perp=is_perp)


class RiskManager:
    """Enforces $100 capital preservation, fee-aware SL floors, and circuit breakers."""

    def __init__(self, settings: Settings):
        self.settings = settings

    def check_can_open(
        self,
        *,
        equity: float,
        day_start_equity: float,
        daily_pnl: float,
        consec_losses: int,
        cooldown_until: Optional[datetime],
        now: datetime,
        open_positions_count: int,
        kill_switch: bool,
        is_paused: bool,
        regime: Optional[Regime] = None,
    ) -> Tuple[bool, str]:
        if kill_switch:
            return False, "KILL_SWITCH_ACTIVE"
        if is_paused:
            return False, "BOT_PAUSED"
        if equity <= self.settings.equity_floor_usd:
            return False, f"EQUITY_FLOOR_HIT ({equity:.2f} <= {self.settings.equity_floor_usd:.2f})"
        if open_positions_count >= self.settings.max_open_positions:
            return False, "MAX_OPEN_POSITIONS_REACHED"
        if regime == Regime.HIGH_RISK:
            return False, "REGIME_HIGH_RISK"

        daily_limit = -abs(day_start_equity * self.settings.daily_loss_limit_pct)
        if daily_pnl <= daily_limit:
            return False, f"DAILY_LOSS_LIMIT_HIT ({daily_pnl:.2f} <= {daily_limit:.2f})"

        if consec_losses >= self.settings.max_consec_losses and cooldown_until is not None:
            if now < cooldown_until:
                return False, f"CONSEC_LOSS_COOLDOWN_UNTIL_{cooldown_until.isoformat()}"

        return True, "OK"

    def compute_position_size(
        self,
        signal: Signal,
        equity: float,
        asset_meta: AssetMeta,
        risk_mult: float = 1.0,
    ) -> Tuple[Optional[PositionSizePlan], str]:
        min_sl = self.settings.min_sl_pct_for(signal.symbol)
        sl_pct = signal.sl_distance_pct

        if sl_pct <= 0 or sl_pct < min_sl * 0.999:
            return None, f"SL_TOO_TIGHT ({sl_pct:.4%} < {min_sl:.4%})"
        max_sl = self.settings.effective_max_sl_pct()
        if sl_pct > max_sl:
            return None, f"SL_TOO_WIDE ({sl_pct:.4%} > {max_sl:.4%})"

        leverage = min(self.settings.leverage, asset_meta.max_leverage)
        effective_risk_pct = max(0.003, min(0.015, self.settings.risk_per_trade_pct * risk_mult))
        risk_usd = equity * effective_risk_pct
        raw_notional = risk_usd / sl_pct
        equity_cap_notional = equity * leverage * 0.65
        notional = min(raw_notional, self.settings.max_notional_usd, equity_cap_notional)

        if notional < self.settings.min_notional_usd:
            return None, f"NOTIONAL_BELOW_MIN (${notional:.2f} < ${self.settings.min_notional_usd:.2f})"

        qty_total = floor_to_decimals(notional / signal.entry_price, asset_meta.sz_decimals)
        actual_notional = qty_total * signal.entry_price
        venue_min_notional = asset_meta.min_notional if asset_meta.min_notional > 0 else 10.0
        if (
            qty_total <= 0
            or (asset_meta.min_qty > 0 and qty_total < asset_meta.min_qty)
            or actual_notional < venue_min_notional
        ):
            return None, f"ROUNDED_NOTIONAL_BELOW_MIN (${actual_notional:.2f} < ${venue_min_notional:.2f})"

        qty_tp1 = floor_to_decimals(qty_total * self.settings.tp1_close_ratio, asset_meta.sz_decimals)
        qty_tp2 = floor_to_decimals(qty_total - qty_tp1, asset_meta.sz_decimals)

        # Ensure remainder is valid; if dust rounding left 0 or below min_qty, keep full size on TP1.
        if qty_tp1 <= 0 or (asset_meta.min_qty > 0 and qty_tp1 < asset_meta.min_qty):
            qty_tp1 = qty_total
            qty_tp2 = 0.0
        elif qty_tp2 > 0 and asset_meta.min_qty > 0 and qty_tp2 < asset_meta.min_qty:
            qty_tp1 = qty_total
            qty_tp2 = 0.0

        margin_usd = actual_notional / leverage
        if margin_usd > equity * 0.70:
            return None, f"MARGIN_TOO_HIGH (${margin_usd:.2f})"

        actual_risk_usd = actual_notional * sl_pct
        return (
            PositionSizePlan(
                symbol=signal.symbol,
                side=signal.side,
                qty_total=qty_total,
                qty_tp1=qty_tp1,
                qty_tp2=qty_tp2,
                notional_usd=actual_notional,
                margin_usd=margin_usd,
                risk_usd=actual_risk_usd,
                sl_pct=sl_pct,
                leverage=leverage,
            ),
            "OK",
        )
