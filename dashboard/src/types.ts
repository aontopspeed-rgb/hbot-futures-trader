export interface BotConfig {
  owner_id: string;
  ai_mode: "RULE_ONLY" | "AI_HYBRID";
  exchange_venue?: "hyperliquid" | "lighter" | "binance" | string;
  exchange_mode: "paper" | "testnet" | "mainnet";
  is_paused: boolean;
  kill_switch: boolean;
  initial_capital: number;
  daily_loss_limit_pct: number;
  equity_floor_usd: number;
  symbols?: string[];
}

export interface Heartbeat {
  status: string;
  exchange_venue?: "hyperliquid" | "lighter" | "binance" | string;
  exchange_mode: string;
  ai_mode: string;
  current_equity: number;
  open_positions_count: number;
  last_regime: string | null;
  last_seen_at: string;
}

export interface PositionRow {
  id: number;
  symbol: string;
  side: "LONG" | "SHORT";
  strategy: string;
  entry_price: number;
  current_price: number | null;
  notional_usd: number;
  margin_usd: number;
  leverage: number;
  stop_loss: number;
  tp1_price: number;
  tp2_price: number;
  tp1_filled: boolean;
  be_moved: boolean;
  time_stop_at: string;
  opened_at: string;
}

export interface TradeRow {
  id: number;
  symbol: string;
  side: "LONG" | "SHORT";
  strategy: string;
  ai_mode: string;
  entry_price: number;
  avg_exit_price: number;
  net_pnl: number;
  fee_usd: number;
  exit_reason: string;
  tp1_hit: boolean;
  hold_minutes: number;
  closed_at: string;
}

export interface AiDecisionRow {
  id: number;
  symbol: string;
  side: string;
  strategy: string;
  model_name: string;
  decision: string;
  confidence: number;
  latency_ms: number;
  reason_th: string | null;
  executed: boolean;
  created_at: string;
}

export interface ShadowSummary {
  rejected_evaluated_count: number;
  correct_rejects: number;
  missed_winners: number;
  reject_accuracy_pct: number;
  loss_avoided_usd: number;
  profit_missed_usd: number;
  net_ai_value_usd: number;
}

export interface MonthlyPnlRow {
  month: string;
  trades: number;
  wins: number;
  win_rate_pct: number;
  net_pnl_usd: number;
  fee_usd: number;
}

export interface ArenaResult {
  label: string;
  window: string;
  venue?: string;
  stage?: string;
  start_equity: number;
  end_equity: number;
  net_pnl_usd: number;
  return_pct: number;
  trades_count: number;
  win_rate_pct: number;
  profit_factor: number;
  max_drawdown_pct: number;
  total_fee_usd: number;
  avg_hold_minutes: number;
  tp1_hit_rate_pct: number;
  longest_losing_streak?: number;
  winning_months?: number;
  total_months?: number;
  monthly?: MonthlyPnlRow[];
  equity_curve: { ts: string; equity: number }[];
}

export interface ArenaReport {
  generated_at_utc: string;
  initial_capital_usd?: number;
  leverage?: number;
  timeframe?: string;
  lookback_days?: number;
  split_utc: string;
  symbols: string[];
  results: ArenaResult[];
}
