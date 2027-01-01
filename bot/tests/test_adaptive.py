from __future__ import annotations

import pytest
from pydantic import ValidationError

from hbot.adaptive.bandit import StrategyBanditAllocator
from hbot.adaptive.meta_coach import MetaCoach
from hbot.adaptive.playbook import AdaptiveScaler, DynamicPlaybook
from hbot.adaptive.tactical_ai import TacticalAiTrader
from hbot.ai.gemini_client import GeminiBrain
from hbot.config import Settings
from hbot.models import EntryType, Regime, Side, Signal


def test_dynamic_playbook_enforces_hard_risk_ceiling():
    with pytest.raises(ValidationError):
        DynamicPlaybook(base_risk_pct=0.05)  # exceeds 1.5% immutable ceiling
    pb = DynamicPlaybook(base_risk_pct=0.012, adx_min_4h=24.0)
    assert pb.base_risk_pct == 0.012


def test_adaptive_scaler_drawdown_and_volatility_defense():
    scaler = AdaptiveScaler()
    calm_hot = scaler.evaluate(drawdown_pct=0.0, consec_losses=0, atr_pct_rank=0.20, recent_win_rate=0.60)
    assert calm_hot.risk_mult > 1.0
    assert calm_hot.vol_regime == "LOW_VOL"
    assert calm_hot.sl_mult_adj < 1.0

    stressed = scaler.evaluate(drawdown_pct=0.09, consec_losses=3, atr_pct_rank=0.92, recent_win_rate=0.25)
    assert stressed.risk_mult <= 0.40
    assert stressed.vol_regime == "HIGH_VOL"
    assert stressed.sl_mult_adj > 1.0


def test_bandit_demotes_loser_and_promotes_on_shadow_recovery():
    b = StrategyBanditAllocator(window=10, demote_pf=0.75, promote_pf=1.05, min_samples=6)
    for _ in range(6):
        b.record_live("weak_strat", -1.0)
    assert b.is_shadow_only("weak_strat") is True
    assert b.get_weight("weak_strat") == 0.0

    for _ in range(4):
        b.record_shadow("weak_strat", 1.5)
    assert b.is_shadow_only("weak_strat") is False
    assert b.get_weight("weak_strat") == 1.0


def test_tactical_ai_trader_clamps_and_falls_back_safely():
    s = Settings(gemini_api_key="", ai_timeout_action="SKIP")
    trader = TacticalAiTrader(GeminiBrain(s), s)
    sig = Signal(
        symbol="BTC",
        side=Side.LONG,
        strategy="h1_pullback_cta",
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.MAKER_LIMIT,
        entry_price=50000.0,
        stop_loss=49000.0,
        tp1_price=51800.0,
        tp2_price=58000.0,
        score=70.0,
        reason="test",
        timestamp_ms=1_700_000_000_000,
    )
    plan = trader.evaluate(sig, default_sl_atr=1.8, default_tp1_rr=1.8, default_trail_atr=2.2)
    assert plan.action == "SKIP"
    assert 0.5 <= plan.risk_multiplier <= 1.25


def test_meta_coach_backtest_gate():
    s = Settings(gemini_api_key="")
    coach = MetaCoach(GeminiBrain(s), s)
    pb = DynamicPlaybook(version=2)

    passed = coach.evaluate_gate(
        proposed=pb,
        baseline_oos_pf=1.25,
        proposed_oos_pf=1.40,
        baseline_oos_net=5.0,
        proposed_oos_net=8.0,
        baseline_max_dd=8.0,
        proposed_max_dd=8.5,
        proposed_oos_trades=15,
    )
    assert passed.passed_gate is True

    rejected = coach.evaluate_gate(
        proposed=pb,
        baseline_oos_pf=1.30,
        proposed_oos_pf=1.05,
        baseline_oos_net=8.0,
        proposed_oos_net=2.0,
        baseline_max_dd=8.0,
        proposed_max_dd=12.0,
        proposed_oos_trades=12,
    )
    assert rejected.passed_gate is False
