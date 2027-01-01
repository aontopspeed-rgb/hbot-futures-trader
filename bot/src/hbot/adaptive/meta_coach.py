from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict

import pandas as pd

from hbot.adaptive.playbook import DynamicPlaybook
from hbot.ai.gemini_client import GeminiBrain
from hbot.config import Settings
from hbot.models import AssetMeta
from hbot.strategies.registry import ALL_STRATEGIES

logger = logging.getLogger(__name__)


@dataclass
class PlaybookGateResult:
    proposed: DynamicPlaybook
    baseline_oos_pf: float
    proposed_oos_pf: float
    baseline_oos_net: float
    proposed_oos_net: float
    baseline_max_dd: float
    proposed_max_dd: float
    proposed_oos_trades: int
    passed_gate: bool
    gate_reason_th: str


class MetaCoach:
    """
    Layer 4: Reviews rolling performance & market conditions using Gemini Pro,
    proposes a new DynamicPlaybook inside safety bounds, and REQUIRES it to pass
    an automated Walk-Forward Out-of-Sample Backtest Gate before activation.
    """

    def __init__(self, brain: GeminiBrain, settings: Settings):
        self.brain = brain
        self.settings = settings

    def propose_playbook(
        self,
        current: DynamicPlaybook,
        recent_stats: Dict[str, Any],
        market_summary: Dict[str, Any],
    ) -> DynamicPlaybook:
        if not self.brain.enabled:
            # Safe deterministic heuristic proposal when Gemini Pro key isn't configured yet
            wr = float(recent_stats.get("win_rate_pct", 45.0))
            dd = float(recent_stats.get("max_drawdown_pct", 0.0))
            adx_min = min(28.0, current.adx_min_4h + (2.0 if wr < 40.0 else 0.0))
            risk_pct = max(0.006, current.base_risk_pct * (0.85 if dd > 8.0 else 1.0))
            return current.model_copy(
                update={
                    "version": current.version + 1,
                    "adx_min_4h": round(adx_min, 1),
                    "base_risk_pct": round(risk_pct, 4),
                    "rationale_th": "ข้อเสนออัตโนมัติตามกฎ (ยังไม่ได้ตั้งค่า GEMINI_API_KEY)",
                }
            )

        prompt = (
            "คุณคือ Head of Quantitative Research ของบอทเทรด Crypto Futures พอร์ต $100-$300 "
            "จงวิเคราะห์ผลงานล่าสุดและเสนอพารามิเตอร์ DynamicPlaybook รุ่นใหม่ที่อยู่ภายในกรอบความปลอดภัย "
            "ตอบเป็น JSON เท่านั้นที่มีคีย์:\n"
            '{"adx_min_4h": 16-32, "pullback_sl_atr_mult": 1.3-2.8, "pullback_tp1_rr": 1.2-2.6, '
            '"pullback_trail_atr_mult": 1.6-3.5, "donchian_sl_atr_mult": 1.5-3.0, '
            '"donchian_tp1_rr": 1.2-2.6, "donchian_trail_atr_mult": 1.8-3.8, '
            '"tp1_close_ratio": 0.30-0.70, "base_risk_pct": 0.005-0.015, '
            '"rationale_th": "เหตุผลภาษาไทย 2-3 ประโยค"}\n\n'
            f"Playbook ปัจจุบัน: {current.model_dump_json()}\n"
            f"ผลงานล่าสุด: {json.dumps(recent_stats, ensure_ascii=False)}\n"
            f"ภาพรวมตลาด: {json.dumps(market_summary, ensure_ascii=False)}"
        )
        try:
            data = self.brain._call_json(self.settings.gemini_pro_model, prompt, timeout_sec=18.0)
            payload = {
                **current.model_dump(),
                **data,
                "version": current.version + 1,
            }
            return DynamicPlaybook.model_validate(payload)
        except Exception as exc:
            logger.warning("MetaCoach Gemini proposal failed: %s", exc)
            return current.model_copy(
                update={
                    "version": current.version + 1,
                    "rationale_th": f"คงค่าเดิมไว้ก่อน (เรียก Gemini Pro ไม่สำเร็จ: {type(exc).__name__})",
                }
            )

    def evaluate_gate(
        self,
        *,
        proposed: DynamicPlaybook,
        baseline_oos_pf: float,
        proposed_oos_pf: float,
        baseline_oos_net: float,
        proposed_oos_net: float,
        baseline_max_dd: float,
        proposed_max_dd: float,
        proposed_oos_trades: int,
    ) -> PlaybookGateResult:
        if proposed_oos_trades < 8:
            passed = False
            reason = f"ไม่ผ่าน Gate: ไม้ OOS น้อยเกินไป ({proposed_oos_trades} < 8 ไม้)"
        elif proposed_oos_pf < max(1.10, baseline_oos_pf):
            passed = False
            reason = f"ไม่ผ่าน Gate: OOS PF {proposed_oos_pf:.2f} ต่ำกว่าเกณฑ์ {max(1.10, baseline_oos_pf):.2f}"
        elif proposed_max_dd > baseline_max_dd + 1.5:
            passed = False
            reason = f"ไม่ผ่าน Gate: MaxDD {proposed_max_dd:.2f}% สูงเกินค่าเดิม ({baseline_max_dd:.2f}% + 1.5%)"
        else:
            passed = True
            reason = (
                f"ผ่าน Backtest Gate! OOS PF {baseline_oos_pf:.2f} -> {proposed_oos_pf:.2f} | "
                f"MaxDD {proposed_max_dd:.2f}%"
            )
        return PlaybookGateResult(
            proposed=proposed,
            baseline_oos_pf=round(baseline_oos_pf, 3),
            proposed_oos_pf=round(proposed_oos_pf, 3),
            baseline_oos_net=round(baseline_oos_net, 2),
            proposed_oos_net=round(proposed_oos_net, 2),
            baseline_max_dd=round(baseline_max_dd, 2),
            proposed_max_dd=round(proposed_max_dd, 2),
            proposed_oos_trades=proposed_oos_trades,
            passed_gate=passed,
            gate_reason_th=reason,
        )

    def verify_with_backtest_gate(
        self,
        current: DynamicPlaybook,
        proposed: DynamicPlaybook,
        datasets: Dict[str, pd.DataFrame],
        meta_map: Dict[str, AssetMeta],
        bar_minutes: int = 60,
    ) -> PlaybookGateResult:
        from hbot.backtest.engine import WalkForwardBacktester, compute_walk_forward_split

        _start_ms, split_ms, end_ms = compute_walk_forward_split(datasets, train_ratio=0.70)
        strats = [ALL_STRATEGIES[n] for n in current.active_strategies if n in ALL_STRATEGIES]
        prop_strats = [ALL_STRATEGIES[n] for n in proposed.active_strategies if n in ALL_STRATEGIES] or strats

        base_settings = Settings(
            timeframe=current.timeframe,
            exchange_venue=self.settings.exchange_venue,
            initial_capital=self.settings.initial_capital,
            equity_floor_usd=self.settings.equity_floor_usd,
            max_notional_usd=self.settings.max_notional_usd,
            risk_per_trade_pct=current.base_risk_pct,
            tp1_close_ratio=current.tp1_close_ratio,
            time_stop_minutes=0,
            runner_trail_atr_mult=current.pullback_trail_atr_mult,
        )
        prop_settings = base_settings.model_copy(
            update={
                "risk_per_trade_pct": proposed.base_risk_pct,
                "tp1_close_ratio": proposed.tp1_close_ratio,
                "runner_trail_atr_mult": proposed.pullback_trail_atr_mult,
            }
        )

        m_base = WalkForwardBacktester(base_settings, meta_map).run(
            label="baseline",
            datasets=datasets,
            strategies=strats,
            start_ms=split_ms,
            end_ms=end_ms,
            window_name="OUT_OF_SAMPLE",
            bar_minutes=bar_minutes,
            runner_trail_atr_mult=current.pullback_trail_atr_mult,
            playbook=current,
        )
        m_prop = WalkForwardBacktester(prop_settings, meta_map).run(
            label="proposed",
            datasets=datasets,
            strategies=prop_strats,
            start_ms=split_ms,
            end_ms=end_ms,
            window_name="OUT_OF_SAMPLE",
            bar_minutes=bar_minutes,
            runner_trail_atr_mult=proposed.pullback_trail_atr_mult,
            playbook=proposed,
        )
        return self.evaluate_gate(
            proposed=proposed,
            baseline_oos_pf=m_base.profit_factor,
            proposed_oos_pf=m_prop.profit_factor,
            baseline_oos_net=m_base.net_pnl_usd,
            proposed_oos_net=m_prop.net_pnl_usd,
            baseline_max_dd=m_base.max_drawdown_pct,
            proposed_max_dd=m_prop.max_drawdown_pct,
            proposed_oos_trades=m_prop.trades_count,
        )
