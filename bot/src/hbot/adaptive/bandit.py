from __future__ import annotations

from collections import defaultdict, deque
from typing import Deque, Dict, Optional


def _rolling_pf(pnls: Deque[float]) -> Optional[float]:
    if not pnls:
        return None
    wins = sum(p for p in pnls if p > 0)
    losses = abs(sum(p for p in pnls if p <= 0))
    if losses == 0:
        return 99.0 if wins > 0 else 0.0
    return wins / losses


class StrategyBanditAllocator:
    """
    Rolling performance allocator (multi-armed bandit style):
      - Demotes an underperforming strategy to SHADOW MODE (weight=0.0) when rolling PF < demote_pf
      - Keeps tracking shadow trades while demoted; auto-promotes back to LIVE when rolling PF >= promote_pf
      - Gives modest priority boost (weight=1.25) to strategies currently in a hot regime (PF >= 1.35)
    """

    def __init__(
        self,
        window: int = 12,
        demote_pf: float = 0.75,
        promote_pf: float = 1.05,
        min_samples: int = 6,
    ):
        self.window = window
        self.demote_pf = demote_pf
        self.promote_pf = promote_pf
        self.min_samples = min_samples
        self._live: Dict[str, Deque[float]] = defaultdict(lambda: deque(maxlen=window))
        self._shadow: Dict[str, Deque[float]] = defaultdict(lambda: deque(maxlen=window))
        self._demoted: Dict[str, bool] = defaultdict(bool)

    def record_live(self, strategy: str, net_pnl: float) -> None:
        self._live[strategy].append(net_pnl)
        hist = self._live[strategy]
        if len(hist) >= self.min_samples:
            pf = _rolling_pf(hist) or 0.0
            if pf < self.demote_pf:
                self._demoted[strategy] = True
                self._shadow[strategy].clear()

    def record_shadow(self, strategy: str, net_pnl: float) -> None:
        self._shadow[strategy].append(net_pnl)
        if self._demoted[strategy] and len(self._shadow[strategy]) >= 4:
            pf = _rolling_pf(self._shadow[strategy]) or 0.0
            if pf >= self.promote_pf:
                self._demoted[strategy] = False
                self._live[strategy].clear()

    def is_shadow_only(self, strategy: str) -> bool:
        return bool(self._demoted.get(strategy, False))

    def get_weight(self, strategy: str) -> float:
        if self.is_shadow_only(strategy):
            return 0.0
        hist = self._live.get(strategy)
        if hist and len(hist) >= self.min_samples:
            pf = _rolling_pf(hist) or 1.0
            if pf >= 1.35:
                return 1.25
        return 1.0

    def snapshot(self) -> Dict[str, Dict]:
        names = set(self._live.keys()) | set(self._shadow.keys()) | set(self._demoted.keys())
        out: Dict[str, Dict] = {}
        for name in sorted(names):
            live_pf = _rolling_pf(self._live[name])
            sh_pf = _rolling_pf(self._shadow[name])
            out[name] = {
                "status": "SHADOW_ONLY" if self.is_shadow_only(name) else "LIVE",
                "weight": self.get_weight(name),
                "live_n": len(self._live[name]),
                "live_pf": round(live_pf, 2) if live_pf is not None else None,
                "shadow_n": len(self._shadow[name]),
                "shadow_pf": round(sh_pf, 2) if sh_pf is not None else None,
            }
        return out
