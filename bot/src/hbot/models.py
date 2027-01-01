from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional


class Side(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"


class AIMode(str, Enum):
    RULE_ONLY = "RULE_ONLY"
    AI_HYBRID = "AI_HYBRID"


class Regime(str, Enum):
    TRENDING_UP = "TRENDING_UP"
    TRENDING_DOWN = "TRENDING_DOWN"
    RANGING = "RANGING"
    HIGH_RISK = "HIGH_RISK"


class EntryType(str, Enum):
    MAKER_LIMIT = "MAKER_LIMIT"
    TAKER_MARKET = "TAKER_MARKET"


@dataclass(frozen=True)
class AssetMeta:
    symbol: str
    sz_decimals: int
    max_leverage: int
    min_notional: float = 10.0
    price_decimals: Optional[int] = None
    tick_size: Optional[float] = None
    min_qty: float = 0.0


@dataclass
class Signal:
    symbol: str
    side: Side
    strategy: str
    regime: Regime
    entry_type: EntryType
    entry_price: float
    stop_loss: float
    tp1_price: float
    tp2_price: float
    score: float
    reason: str
    timestamp_ms: int
    ttl_bars: int = 2
    context: Dict[str, Any] = field(default_factory=dict)

    @property
    def sl_distance_pct(self) -> float:
        return abs(self.entry_price - self.stop_loss) / self.entry_price

    @property
    def tp1_distance_pct(self) -> float:
        return abs(self.tp1_price - self.entry_price) / self.entry_price


@dataclass
class PositionSizePlan:
    symbol: str
    side: Side
    qty_total: float
    qty_tp1: float
    qty_tp2: float
    notional_usd: float
    margin_usd: float
    risk_usd: float
    sl_pct: float
    leverage: int


@dataclass
class Position:
    symbol: str
    side: Side
    strategy: str
    ai_mode: AIMode
    regime: Regime
    entry_type: EntryType
    entry_price: float
    qty_initial: float
    qty_remaining: float
    notional_usd: float
    margin_usd: float
    leverage: int
    stop_loss: float
    tp1_price: float
    tp2_price: float
    opened_at: datetime
    time_stop_at: datetime
    tp1_filled: bool = False
    be_moved: bool = False
    realized_gross_pnl: float = 0.0
    fees_paid_usd: float = 0.0
    funding_paid_usd: float = 0.0
    exit_weighted_sum: float = 0.0
    exit_qty_sum: float = 0.0
    current_price: float = 0.0
    db_id: Optional[int] = None
    order_created_ms: int = 0


@dataclass
class TradeRecord:
    symbol: str
    side: Side
    strategy: str
    ai_mode: AIMode
    regime: str
    entry_price: float
    avg_exit_price: float
    qty: float
    notional_usd: float
    gross_pnl: float
    fee_usd: float
    funding_usd: float
    net_pnl: float
    pnl_pct_equity: float
    exit_reason: str
    tp1_hit: bool
    hold_minutes: float
    opened_at: datetime
    closed_at: datetime
    position_id: Optional[int] = None
    db_id: Optional[int] = None


@dataclass
class AIDecision:
    symbol: str
    side: Side
    strategy: str
    regime: str
    model_name: str
    decision: str  # APPROVE | REJECT | SKIP_TIMEOUT | ERROR
    confidence: float
    latency_ms: int
    reason_th: str
    context: Dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    db_id: Optional[int] = None


@dataclass
class RegimeSnapshot:
    symbol: str
    regime: Regime
    confidence: float
    source: str  # GEMINI_PRO | RULE_PROXY
    summary_th: str
    metrics: Dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class ShadowEval:
    ai_decision_id: Optional[int]
    symbol: str
    side: Side
    strategy: str
    entry_price: float
    stop_loss: float
    tp1_price: float
    tp2_price: float
    hypothetical_exit_price: float
    hypothetical_exit_reason: str
    hypothetical_net_pnl: float
    ai_was_right: bool
    evaluated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    source: str = "AI_REJECT"


@dataclass
class BacktestMetrics:
    label: str
    window: str  # FULL | IN_SAMPLE | OUT_OF_SAMPLE
    start_equity: float
    end_equity: float
    net_pnl_usd: float
    return_pct: float
    trades_count: int
    wins: int
    losses: int
    win_rate_pct: float
    profit_factor: float
    max_drawdown_pct: float
    total_fee_usd: float
    total_funding_usd: float
    avg_hold_minutes: float
    tp1_hit_rate_pct: float
    maker_fill_rate_pct: float
    signals_generated: int
    signals_skipped_unfilled: int
    venue: str = "hyperliquid"
    equity_curve: List[Dict[str, Any]] = field(default_factory=list)
    trades: List[Dict[str, Any]] = field(default_factory=list)
