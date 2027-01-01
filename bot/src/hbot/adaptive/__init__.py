"""Bounded Adaptive Trader Brain: dynamic sizing, bandit allocation, tactical AI, and meta-coach."""

from hbot.adaptive.bandit import StrategyBanditAllocator
from hbot.adaptive.meta_coach import MetaCoach, PlaybookGateResult
from hbot.adaptive.playbook import AdaptiveAdjustment, AdaptiveScaler, DynamicPlaybook
from hbot.adaptive.tactical_ai import TacticalAiTrader, TacticalPlan

__all__ = [
    "AdaptiveAdjustment",
    "AdaptiveScaler",
    "DynamicPlaybook",
    "MetaCoach",
    "PlaybookGateResult",
    "StrategyBanditAllocator",
    "TacticalAiTrader",
    "TacticalPlan",
]
