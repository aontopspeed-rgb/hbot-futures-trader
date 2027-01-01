from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Any, Dict, Optional

from hbot.config import Settings
from hbot.models import AIDecision, Regime, RegimeSnapshot, Signal

logger = logging.getLogger(__name__)


def _parse_json_text(raw: str) -> Dict[str, Any]:
    text = (raw or "{}").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip() or "{}"
    return json.loads(text)


class GeminiBrain:
    """3-Tier AI Brain powered by Google AI Ultra / Gemini API credits."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = None
        if settings.gemini_api_key:
            try:
                from google import genai

                self.client = genai.Client(api_key=settings.gemini_api_key)
            except Exception as exc:  # pragma: no cover - optional runtime dependency
                logger.warning("Failed to initialize google-genai client: %s", exc)

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def _call_json(self, model: str, prompt: str, timeout_sec: float) -> Dict[str, Any]:
        from google.genai import types

        candidates = [model]
        fallback = (self.settings.gemini_fallback_model or "").strip()
        if fallback and fallback != model:
            candidates.append(fallback)

        last_exc: Optional[Exception] = None
        for idx, candidate in enumerate(candidates):
            def _invoke(target_model: str = candidate) -> str:
                resp = self.client.models.generate_content(
                    model=target_model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.1,
                        http_options=types.HttpOptions(
                            timeout=max(1000, int(timeout_sec * 1000)),
                            retry_options=types.HttpRetryOptions(attempts=1),
                        ),
                    ),
                )
                return resp.text or "{}"

            pool = ThreadPoolExecutor(max_workers=1)
            try:
                future = pool.submit(_invoke)
                raw = future.result(timeout=timeout_sec)
                return _parse_json_text(raw)
            except Exception as exc:
                last_exc = exc
                if idx + 1 < len(candidates):
                    logger.warning(
                        "Gemini model %s failed (%s); falling back to %s",
                        candidate,
                        type(exc).__name__,
                        candidates[idx + 1],
                    )
                    continue
                raise
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
        raise last_exc or RuntimeError("No Gemini candidate models available")

    def filter_signal(self, signal: Signal, extra_context: Optional[Dict[str, Any]] = None) -> AIDecision:
        """Tier 1: Fast Gemini Flash gatekeeper for AI_HYBRID mode."""
        t0 = time.perf_counter()
        merged_ctx = {**signal.context, **(extra_context or {})}
        if not self.enabled:
            return AIDecision(
                symbol=signal.symbol,
                side=signal.side,
                strategy=signal.strategy,
                regime=signal.regime.value,
                model_name=self.settings.gemini_flash_model,
                decision="APPROVE" if self.settings.ai_timeout_action == "FALLBACK_RULE" else "SKIP_TIMEOUT",
                confidence=0.0,
                latency_ms=0,
                reason_th="ยังไม่ได้ตั้งค่า GEMINI_API_KEY (ทำงานตามโหมด fail-safe)",
                context=merged_ctx,
            )

        prompt = (
            "คุณคือผู้ช่วยคัดกรองสัญญาณเทรด Futures ระยะสั้น (5m/15m) พอร์ต $100 "
            "จงเข้มงวดกับค่าธรรมเนียมและสัญญาณหลอก ตอบเป็น JSON เท่านั้นที่มีคีย์: "
            '{"decision": "APPROVE" | "REJECT", "confidence": 0.0-1.0, "reason_th": "เหตุผลภาษาไทยสั้นกระชับ"}\n\n'
            f"สัญญาณ: {signal.symbol} {signal.side.value} กลยุทธ์={signal.strategy} "
            f"Regime={signal.regime.value} ประเภทเข้า={signal.entry_type.value}\n"
            f"ราคาเข้า={signal.entry_price:.4f} SL={signal.stop_loss:.4f} ({signal.sl_distance_pct*100:.2f}%) "
            f"TP1={signal.tp1_price:.4f} TP2={signal.tp2_price:.4f}\n"
            f"บริบทเทคนิค: {json.dumps(merged_ctx, ensure_ascii=False)}\n"
            f"เหตุผลจากกฎ: {signal.reason}"
        )

        try:
            data = self._call_json(
                self.settings.gemini_flash_model,
                prompt,
                timeout_sec=self.settings.ai_timeout_sec,
            )
            latency_ms = int((time.perf_counter() - t0) * 1000)
            raw_dec = str(data.get("decision", "REJECT")).upper()
            decision = "APPROVE" if raw_dec == "APPROVE" else "REJECT"
            conf = max(0.0, min(1.0, float(data.get("confidence", 0.5))))
            return AIDecision(
                symbol=signal.symbol,
                side=signal.side,
                strategy=signal.strategy,
                regime=signal.regime.value,
                model_name=self.settings.gemini_flash_model,
                decision=decision,
                confidence=conf,
                latency_ms=latency_ms,
                reason_th=str(data.get("reason_th", "ไม่มีเหตุผลระบุ")),
                context=merged_ctx,
            )
        except FuturesTimeoutError:
            latency_ms = int((time.perf_counter() - t0) * 1000)
            return AIDecision(
                symbol=signal.symbol,
                side=signal.side,
                strategy=signal.strategy,
                regime=signal.regime.value,
                model_name=self.settings.gemini_flash_model,
                decision="APPROVE" if self.settings.ai_timeout_action == "FALLBACK_RULE" else "SKIP_TIMEOUT",
                confidence=0.0,
                latency_ms=latency_ms,
                reason_th=f"Gemini Flash ตอบช้าเกิน {self.settings.ai_timeout_sec}s (fail-safe)",
                context=merged_ctx,
            )
        except Exception as exc:
            latency_ms = int((time.perf_counter() - t0) * 1000)
            logger.warning("Gemini Flash filter error: %s", exc)
            return AIDecision(
                symbol=signal.symbol,
                side=signal.side,
                strategy=signal.strategy,
                regime=signal.regime.value,
                model_name=self.settings.gemini_flash_model,
                decision="ERROR",
                confidence=0.0,
                latency_ms=latency_ms,
                reason_th=f"เรียก Gemini Flash ไม่สำเร็จ: {type(exc).__name__}",
                context=merged_ctx,
            )

    def detect_regime(
        self,
        symbol: str,
        metrics: Dict[str, Any],
        fallback_regime: Regime,
    ) -> RegimeSnapshot:
        """Tier 2: Gemini Pro classifies market regime every 2–4h."""
        if not self.enabled:
            return RegimeSnapshot(
                symbol=symbol,
                regime=fallback_regime,
                confidence=0.6,
                source="RULE_PROXY",
                summary_th=f"ประเมินจากอินดิเคเตอร์ (ADX={metrics.get('adx15m', '-')}) — ยังไม่เปิดใช้ Gemini Pro",
                metrics=metrics,
            )

        prompt = (
            "คุณคือนักวิเคราะห์โครงสร้างตลาด Crypto Futures ระยะสั้น "
            "ประเมินสภาพตลาดต่อไปนี้และตอบเป็น JSON เท่านั้น: "
            '{"regime": "TRENDING_UP"|"TRENDING_DOWN"|"RANGING"|"HIGH_RISK", '
            '"confidence": 0.0-1.0, "summary_th": "สรุปภาษาไทย 1-2 ประโยค"}\n'
            f"เหรียญ: {symbol}\n"
            f"ข้อมูลตลาด: {json.dumps(metrics, ensure_ascii=False)}"
        )
        try:
            data = self._call_json(self.settings.gemini_pro_model, prompt, timeout_sec=12.0)
            raw_regime = str(data.get("regime", fallback_regime.value)).upper()
            regime = Regime(raw_regime) if raw_regime in Regime._value2member_map_ else fallback_regime
            return RegimeSnapshot(
                symbol=symbol,
                regime=regime,
                confidence=max(0.0, min(1.0, float(data.get("confidence", 0.65)))),
                source="GEMINI_PRO",
                summary_th=str(data.get("summary_th", "")),
                metrics=metrics,
            )
        except Exception as exc:
            logger.warning("Gemini Pro regime detector fallback for %s: %s", symbol, exc)
            return RegimeSnapshot(
                symbol=symbol,
                regime=fallback_regime,
                confidence=0.55,
                source="RULE_PROXY",
                summary_th=f"ใช้ค่าจากกฎแทนชั่วคราว ({type(exc).__name__})",
                metrics=metrics,
            )

    def generate_daily_report(
        self,
        stats: Dict[str, Any],
        shadow_summary: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Tier 3: Gemini Pro nightly analyst summarizing wins, losses, fees, and A/B value."""
        if not self.enabled:
            return {
                "summary_th": (
                    f"เทรด {stats.get('trades_count', 0)} ไม้ | Win Rate {stats.get('win_rate_pct', 0)}% | "
                    f"สุทธิ ${stats.get('net_pnl_usd', 0):.2f} (ค่า Fee ${stats.get('fee_usd', 0):.2f})"
                ),
                "recommendations": [
                    "เปิดใช้ GEMINI_API_KEY จากเครดิต Google AI Ultra เพื่อให้ AI วิเคราะห์เชิงลึกทุกคืน"
                ],
            }

        prompt = (
            "คุณคือผู้จัดการความเสี่ยงและนักวิเคราะห์บอทเทรด Futures พอร์ต $100 "
            "สรุปผลเทรดวันนี้เป็น JSON เท่านั้น: "
            '{"summary_th": "สรุปภาษาไทยกระชับ 3-4 ประโยค", "recommendations": ["คำแนะนำ 1", "คำแนะนำ 2"]}\n'
            f"สถิติวันนี้: {json.dumps(stats, ensure_ascii=False)}\n"
            f"ผล Shadow A/B (ไม้ที่ AI ปฏิเสธ): {json.dumps(shadow_summary, ensure_ascii=False)}"
        )
        try:
            data = self._call_json(self.settings.gemini_pro_model, prompt, timeout_sec=15.0)
            return {
                "summary_th": str(data.get("summary_th", "")),
                "recommendations": list(data.get("recommendations", [])),
            }
        except Exception as exc:
            logger.warning("Daily report generation error: %s", exc)
            return {
                "summary_th": f"สรุปอัตโนมัติไม่สำเร็จ ({type(exc).__name__})",
                "recommendations": [],
            }
