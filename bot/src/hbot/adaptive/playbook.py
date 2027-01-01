from __future__ import annotations

from dataclasses import dataclass
from typing import List, Literal, Optional

from pydantic import BaseModel, Field


class DynamicPlaybook(BaseModel):
    """
    Mutable trading playbook clamped by HARD IMMUTABLE SAFETY RAILS.
    Neither Gemini AI nor auto-adaptation can ever exceed these Pydantic bounds.
    """

    version: int = 1
    timeframe: Literal["15m", "1h"] = "1h"
    active_strategies: List[str] = Field(
        default_factory=lambda: ["h1_pullback_cta", "h1_donchian_48"]
    )
    adx_min_4h: float = Field(22.0, ge=16.0, le=32.0)
    pullback_sl_atr_mult: float = Field(1.8, ge=1.3, le=2.8)
    pullback_tp1_rr: float = Field(1.8, ge=1.2, le=2.6)
    pullback_trail_atr_mult: float = Field(2.2, ge=1.6, le=3.5)
    donchian_sl_atr_mult: float = Field(2.2, ge=1.5, le=3.0)
    donchian_tp1_rr: float = Field(1.8, ge=1.2, le=2.6)
    donchian_trail_atr_mult: float = Field(2.5, ge=1.8, le=3.8)
    tp1_close_ratio: float = Field(0.45, ge=0.30, le=0.70)
    # Hard immutable ceiling: base risk per trade can NEVER exceed 1.5%
    base_risk_pct: float = Field(0.010, ge=0.005, le=0.015)
    drawdown_half_risk_pct: float = Field(0.05, ge=0.03, le=0.10)
    rationale_th: str = "ค่าตั้งต้น Round 3 CTA ผ่าน Stress Test 365 วัน"


@dataclass(frozen=True)
class AdaptiveAdjustment:
    risk_mult: float
    sl_mult_adj: float
    trail_mult_adj: float
    vol_regime: str  # LOW_VOL | NORMAL_VOL | HIGH_VOL
    reason_th: str


class AdaptiveScaler:
    """
    Thinks like a seasoned trader managing risk dynamically on EVERY setup:
      - Shrinks risk when in drawdown or losing streak (capital preservation)
      - Gently presses edge only when at equity peak with strong recent win rate
      - Widens SL/trail modestly in high volatility & tightens in calm regimes
    """

    def evaluate(
        self,
        *,
        drawdown_pct: float,
        consec_losses: int,
        atr_pct_rank: float,
        recent_win_rate: Optional[float] = None,
    ) -> AdaptiveAdjustment:
        reasons: List[str] = []

        # 1) Drawdown & streak defense
        if drawdown_pct >= 0.08 or consec_losses >= 3:
            risk_mult = 0.50
            reasons.append(f"ลดเสี่ยงครึ่งหนึ่ง (DD={drawdown_pct*100:.1f}%, แพ้ติด={consec_losses})")
        elif drawdown_pct >= 0.04 or consec_losses >= 2:
            risk_mult = 0.70
            reasons.append(f"ชะลอขนาดไม้ (DD={drawdown_pct*100:.1f}%, แพ้ติด={consec_losses})")
        elif drawdown_pct <= 0.015 and consec_losses == 0 and (recent_win_rate or 0.0) >= 0.50:
            risk_mult = 1.15
            reasons.append("พอร์ตใกล้ไฮ + ฟอร์มดี ขยายเสี่ยงเล็กน้อย")
        else:
            risk_mult = 1.00

        # 2) Volatility regime adjustment
        if atr_pct_rank < 0.30:
            sl_adj = 0.92
            trail_adj = 0.92
            vol_regime = "LOW_VOL"
            reasons.append("ตลาดนิ่ง กระชับ SL/Trail")
        elif atr_pct_rank > 0.85:
            sl_adj = 1.15
            trail_adj = 1.15
            risk_mult *= 0.75
            vol_regime = "HIGH_VOL"
            reasons.append("ความผันผวนสูง เผื่อ SL/Trail กว้างและลดขนาดไม้")
        else:
            sl_adj = 1.00
            trail_adj = 1.00
            vol_regime = "NORMAL_VOL"

        risk_mult = max(0.35, min(1.25, risk_mult))
        return AdaptiveAdjustment(
            risk_mult=round(risk_mult, 3),
            sl_mult_adj=round(sl_adj, 3),
            trail_mult_adj=round(trail_adj, 3),
            vol_regime=vol_regime,
            reason_th=" | ".join(reasons) if reasons else "สภาวะปกติ",
        )
