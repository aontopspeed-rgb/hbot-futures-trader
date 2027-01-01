from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Dict, Literal, Optional

from hbot.ai.gemini_client import GeminiBrain
from hbot.config import Settings
from hbot.models import Signal

logger = logging.getLogger(__name__)


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


@dataclass
class TacticalPlan:
    """Bounded per-trade tactical decision emitted by Gemini Flash (always clamped inside safety rails)."""

    action: Literal["ENTER", "SKIP"]
    confidence: float
    risk_multiplier: float
    sl_atr_mult: float
    tp1_rr: float
    trail_atr_mult: float
    thesis_th: str
    latency_ms: int
    model_name: str


class TacticalAiTrader:
    """
    Layer 3: Thinks through every candidate trade like a disciplined human futures trader,
    adapting sizing/SL/TP/trail within strict mathematical guardrails.
    """

    def __init__(self, brain: GeminiBrain, settings: Settings):
        self.brain = brain
        self.settings = settings

    def evaluate(
        self,
        signal: Signal,
        default_sl_atr: float,
        default_tp1_rr: float,
        default_trail_atr: float,
        extra_context: Optional[Dict[str, Any]] = None,
    ) -> TacticalPlan:
        t0 = time.perf_counter()
        merged_ctx = {**signal.context, **(extra_context or {})}

        if not self.brain.enabled:
            action: Literal["ENTER", "SKIP"] = (
                "ENTER" if self.settings.ai_timeout_action == "FALLBACK_RULE" else "SKIP"
            )
            return TacticalPlan(
                action=action,
                confidence=0.0,
                risk_multiplier=1.0,
                sl_atr_mult=default_sl_atr,
                tp1_rr=default_tp1_rr,
                trail_atr_mult=default_trail_atr,
                thesis_th="ยังไม่ได้ตั้งค่า GEMINI_API_KEY (ใช้ค่าตั้งต้นตามกฎความปลอดภัย)",
                latency_ms=0,
                model_name=self.settings.gemini_flash_model,
            )

        prompt = (
            "คุณคือนักเทรด Crypto Futures มืออาชีพที่บริหารพอร์ตอย่างมีวินัย "
            "วิเคราะห์สัญญาณนี้แล้วออกแบบแผนเทรดที่ปรับตามความผันผวน/โมเมนตัมจริง "
            "ตอบเป็น JSON เท่านั้นที่มีคีย์:\n"
            '{"action": "ENTER"|"SKIP", "confidence": 0.0-1.0, '
            '"risk_multiplier": 0.5-1.25, "sl_atr_mult": 1.4-2.6, '
            '"tp1_rr": 1.3-2.4, "trail_atr_mult": 1.8-3.2, '
            '"thesis_th": "วิเคราะห์ภาษาไทยสั้นคม 1-2 ประโยค"}\n\n'
            f"สัญญาณ: {signal.symbol} {signal.side.value} กลยุทธ์={signal.strategy} "
            f"Regime={signal.regime.value} Entry={signal.entry_price:.4f}\n"
            f"ค่าตั้งต้น: SL={default_sl_atr}x ATR | TP1={default_tp1_rr}R | Trail={default_trail_atr}x ATR\n"
            f"บริบทตลาด: {json.dumps(merged_ctx, ensure_ascii=False)}\n"
            f"เหตุผลจากกฎ: {signal.reason}"
        )

        try:
            data = self.brain._call_json(
                self.settings.gemini_flash_model,
                prompt,
                timeout_sec=self.settings.ai_timeout_sec,
            )
            latency_ms = int((time.perf_counter() - t0) * 1000)
            raw_act = str(data.get("action", "SKIP")).upper()
            action = "ENTER" if raw_act == "ENTER" else "SKIP"
            return TacticalPlan(
                action=action,
                confidence=_clamp(data.get("confidence", 0.5), 0.0, 1.0),
                risk_multiplier=round(_clamp(data.get("risk_multiplier", 1.0), 0.50, 1.25), 3),
                sl_atr_mult=round(_clamp(data.get("sl_atr_mult", default_sl_atr), 1.4, 2.6), 2),
                tp1_rr=round(_clamp(data.get("tp1_rr", default_tp1_rr), 1.3, 2.4), 2),
                trail_atr_mult=round(_clamp(data.get("trail_atr_mult", default_trail_atr), 1.8, 3.2), 2),
                thesis_th=str(data.get("thesis_th", "ไม่มีคำอธิบาย")),
                latency_ms=latency_ms,
                model_name=self.settings.gemini_flash_model,
            )
        except Exception as exc:
            latency_ms = int((time.perf_counter() - t0) * 1000)
            logger.warning("TacticalAiTrader fallback (%s): %s", type(exc).__name__, exc)
            action = "ENTER" if self.settings.ai_timeout_action == "FALLBACK_RULE" else "SKIP"
            return TacticalPlan(
                action=action,
                confidence=0.0,
                risk_multiplier=1.0,
                sl_atr_mult=default_sl_atr,
                tp1_rr=default_tp1_rr,
                trail_atr_mult=default_trail_atr,
                thesis_th=f"AI ตอบช้า/ขัดข้อง ({type(exc).__name__}) ใช้แผน fail-safe",
                latency_ms=latency_ms,
                model_name=self.settings.gemini_flash_model,
            )
