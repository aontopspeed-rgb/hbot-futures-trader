-- Hyperliquid Short-Term Futures Trading Bot Schema
-- Follows Supabase Postgres Best Practices:
--   - bigint identity PKs (uuid FK only for auth.users owner)
--   - numeric for prices/money/quantities, timestamptz for timestamps
--   - RLS enabled & forced with (select auth.uid()) cached per query
--   - Indexes on all FK and query filter columns
--   - security_invoker = true on reporting views

create table if not exists public.bot_config (
  owner_id uuid primary key references auth.users (id) on delete cascade,
  ai_mode text not null default 'AI_HYBRID'
    check (ai_mode in ('RULE_ONLY', 'AI_HYBRID')),
  exchange_venue text not null default 'hyperliquid'
    check (exchange_venue in ('hyperliquid', 'lighter')),
  exchange_mode text not null default 'paper'
    check (exchange_mode in ('paper', 'testnet', 'mainnet')),
  is_paused boolean not null default false,
  kill_switch boolean not null default false,
  initial_capital numeric(18, 4) not null default 100.0000
    check (initial_capital > 0),
  risk_per_trade_pct numeric(8, 5) not null default 0.01000
    check (risk_per_trade_pct > 0 and risk_per_trade_pct <= 0.05),
  leverage integer not null default 5
    check (leverage >= 1 and leverage <= 20),
  max_notional_usd numeric(18, 4) not null default 250.0000
    check (max_notional_usd >= 10),
  daily_loss_limit_pct numeric(8, 5) not null default 0.03000
    check (daily_loss_limit_pct > 0 and daily_loss_limit_pct <= 0.20),
  equity_floor_usd numeric(18, 4) not null default 80.0000
    check (equity_floor_usd >= 0),
  max_consec_losses integer not null default 3
    check (max_consec_losses >= 1 and max_consec_losses <= 20),
  cooldown_minutes integer not null default 120
    check (cooldown_minutes >= 5 and cooldown_minutes <= 1440),
  ai_timeout_action text not null default 'SKIP'
    check (ai_timeout_action in ('SKIP', 'FALLBACK_RULE')),
  symbols text[] not null default array['BTC', 'ETH', 'SOL']::text[],
  active_strategies text[] not null default array['vwap_pullback', 'micro_breakout', 'liquidity_sweep']::text[],
  updated_at timestamptz not null default now()
);

create table if not exists public.bot_heartbeat (
  id bigint generated always as identity primary key,
  owner_id uuid not null references auth.users (id) on delete cascade,
  bot_instance text not null default 'primary',
  status text not null default 'ONLINE'
    check (status in ('ONLINE', 'PAUSED', 'COOLDOWN', 'KILLED', 'ERROR')),
  exchange_venue text not null default 'hyperliquid'
    check (exchange_venue in ('hyperliquid', 'lighter')),
  exchange_mode text not null default 'paper'
    check (exchange_mode in ('paper', 'testnet', 'mainnet')),
  ai_mode text not null default 'AI_HYBRID'
    check (ai_mode in ('RULE_ONLY', 'AI_HYBRID')),
  current_equity numeric(18, 4) not null default 100.0000,
  open_positions_count integer not null default 0,
  last_regime text,
  last_error text,
  last_seen_at timestamptz not null default now(),
  watchdog_alerted_at timestamptz
);

create unique index if not exists bot_heartbeat_owner_instance_uidx
  on public.bot_heartbeat (owner_id, bot_instance);

create table if not exists public.regime_snapshots (
  id bigint generated always as identity primary key,
  owner_id uuid not null references auth.users (id) on delete cascade,
  symbol text not null,
  regime text not null
    check (regime in ('TRENDING_UP', 'TRENDING_DOWN', 'RANGING', 'HIGH_RISK')),
  confidence numeric(5, 4) not null default 0.5000
    check (confidence >= 0 and confidence <= 1),
  source text not null default 'RULE_PROXY'
    check (source in ('GEMINI_PRO', 'RULE_PROXY')),
  summary_th text,
  metrics_json jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now()
);

create index if not exists regime_snapshots_owner_created_idx
  on public.regime_snapshots (owner_id, created_at desc);

create table if not exists public.positions (
  id bigint generated always as identity primary key,
  owner_id uuid not null references auth.users (id) on delete cascade,
  symbol text not null,
  side text not null check (side in ('LONG', 'SHORT')),
  strategy text not null,
  ai_mode text not null check (ai_mode in ('RULE_ONLY', 'AI_HYBRID')),
  entry_price numeric(18, 8) not null,
  current_price numeric(18, 8),
  qty_initial numeric(18, 8) not null,
  qty_remaining numeric(18, 8) not null,
  notional_usd numeric(18, 4) not null,
  margin_usd numeric(18, 4) not null,
  leverage integer not null default 5,
  stop_loss numeric(18, 8) not null,
  tp1_price numeric(18, 8) not null,
  tp2_price numeric(18, 8) not null,
  tp1_filled boolean not null default false,
  be_moved boolean not null default false,
  unrealized_pnl numeric(18, 6) not null default 0,
  status text not null default 'OPEN' check (status in ('OPEN', 'CLOSED')),
  opened_at timestamptz not null default now(),
  time_stop_at timestamptz not null,
  closed_at timestamptz
);

create index if not exists positions_owner_status_idx
  on public.positions (owner_id, status, opened_at desc);

create table if not exists public.trades (
  id bigint generated always as identity primary key,
  owner_id uuid not null references auth.users (id) on delete cascade,
  position_id bigint references public.positions (id) on delete set null,
  symbol text not null,
  side text not null check (side in ('LONG', 'SHORT')),
  strategy text not null,
  ai_mode text not null check (ai_mode in ('RULE_ONLY', 'AI_HYBRID')),
  regime text,
  entry_price numeric(18, 8) not null,
  avg_exit_price numeric(18, 8) not null,
  qty numeric(18, 8) not null,
  notional_usd numeric(18, 4) not null,
  gross_pnl numeric(18, 6) not null,
  fee_usd numeric(18, 6) not null default 0,
  funding_usd numeric(18, 6) not null default 0,
  net_pnl numeric(18, 6) not null,
  pnl_pct_equity numeric(10, 6) not null,
  exit_reason text not null,
  tp1_hit boolean not null default false,
  hold_minutes numeric(10, 2) not null default 0,
  opened_at timestamptz not null,
  closed_at timestamptz not null default now()
);

create index if not exists trades_owner_closed_idx
  on public.trades (owner_id, closed_at desc);
create index if not exists trades_position_id_idx
  on public.trades (position_id);

create table if not exists public.ai_decisions (
  id bigint generated always as identity primary key,
  owner_id uuid not null references auth.users (id) on delete cascade,
  symbol text not null,
  side text not null check (side in ('LONG', 'SHORT')),
  strategy text not null,
  regime text,
  model_name text not null,
  decision text not null
    check (decision in ('APPROVE', 'REJECT', 'SKIP_TIMEOUT', 'ERROR')),
  confidence numeric(5, 4) not null default 0.0000
    check (confidence >= 0 and confidence <= 1),
  latency_ms integer not null default 0,
  reason_th text,
  context_json jsonb not null default '{}'::jsonb,
  executed boolean not null default false,
  trade_id bigint references public.trades (id) on delete set null,
  created_at timestamptz not null default now()
);

create index if not exists ai_decisions_owner_created_idx
  on public.ai_decisions (owner_id, created_at desc);
create index if not exists ai_decisions_trade_id_idx
  on public.ai_decisions (trade_id);

create table if not exists public.shadow_evaluations (
  id bigint generated always as identity primary key,
  owner_id uuid not null references auth.users (id) on delete cascade,
  ai_decision_id bigint not null references public.ai_decisions (id) on delete cascade,
  symbol text not null,
  side text not null check (side in ('LONG', 'SHORT')),
  strategy text not null,
  entry_price numeric(18, 8) not null,
  stop_loss numeric(18, 8) not null,
  tp1_price numeric(18, 8) not null,
  tp2_price numeric(18, 8) not null,
  hypothetical_exit_price numeric(18, 8) not null,
  hypothetical_exit_reason text not null,
  hypothetical_net_pnl numeric(18, 6) not null,
  ai_was_right boolean not null,
  evaluated_at timestamptz not null default now()
);

create index if not exists shadow_evaluations_owner_eval_idx
  on public.shadow_evaluations (owner_id, evaluated_at desc);
create index if not exists shadow_evaluations_decision_id_idx
  on public.shadow_evaluations (ai_decision_id);

create table if not exists public.equity_snapshots (
  id bigint generated always as identity primary key,
  owner_id uuid not null references auth.users (id) on delete cascade,
  equity_usd numeric(18, 4) not null,
  daily_pnl_usd numeric(18, 4) not null default 0,
  drawdown_pct numeric(10, 6) not null default 0,
  open_positions integer not null default 0,
  recorded_at timestamptz not null default now()
);

create index if not exists equity_snapshots_owner_recorded_idx
  on public.equity_snapshots (owner_id, recorded_at desc);

create table if not exists public.daily_reports (
  id bigint generated always as identity primary key,
  owner_id uuid not null references auth.users (id) on delete cascade,
  report_date date not null,
  trades_count integer not null default 0,
  win_rate_pct numeric(6, 2) not null default 0,
  net_pnl_usd numeric(18, 4) not null default 0,
  fee_usd numeric(18, 4) not null default 0,
  rule_only_pnl_usd numeric(18, 4) not null default 0,
  ai_hybrid_pnl_usd numeric(18, 4) not null default 0,
  ai_saved_usd numeric(18, 4) not null default 0,
  summary_th text,
  recommendations_json jsonb not null default '[]'::jsonb,
  created_at timestamptz not null default now(),
  unique (owner_id, report_date)
);

create index if not exists daily_reports_owner_date_idx
  on public.daily_reports (owner_id, report_date desc);

create table if not exists public.bot_commands (
  id bigint generated always as identity primary key,
  owner_id uuid not null references auth.users (id) on delete cascade,
  command text not null,
  source text not null check (source in ('DASHBOARD', 'TELEGRAM')),
  payload jsonb not null default '{}'::jsonb,
  status text not null default 'PENDING'
    check (status in ('PENDING', 'PROCESSED', 'FAILED')),
  result_text text,
  created_at timestamptz not null default now(),
  processed_at timestamptz
);

create index if not exists bot_commands_owner_status_idx
  on public.bot_commands (owner_id, status, created_at asc);

-- Updated-at trigger helper for bot_config
create or replace function public.set_bot_config_updated_at()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  new.updated_at := now();
  return new;
end;
$$;

drop trigger if exists trg_bot_config_updated_at on public.bot_config;
create trigger trg_bot_config_updated_at
  before update on public.bot_config
  for each row execute function public.set_bot_config_updated_at();

-- Enable and force RLS on every table
alter table public.bot_config enable row level security;
alter table public.bot_config force row level security;

alter table public.bot_heartbeat enable row level security;
alter table public.bot_heartbeat force row level security;

alter table public.regime_snapshots enable row level security;
alter table public.regime_snapshots force row level security;

alter table public.positions enable row level security;
alter table public.positions force row level security;

alter table public.trades enable row level security;
alter table public.trades force row level security;

alter table public.ai_decisions enable row level security;
alter table public.ai_decisions force row level security;

alter table public.shadow_evaluations enable row level security;
alter table public.shadow_evaluations force row level security;

alter table public.equity_snapshots enable row level security;
alter table public.equity_snapshots force row level security;

alter table public.daily_reports enable row level security;
alter table public.daily_reports force row level security;

alter table public.bot_commands enable row level security;
alter table public.bot_commands force row level security;

-- Cached (select auth.uid()) RLS owner policies
create policy bot_config_owner_all on public.bot_config
  for all to authenticated
  using ((select auth.uid()) = owner_id)
  with check ((select auth.uid()) = owner_id);

create policy bot_heartbeat_owner_select on public.bot_heartbeat
  for select to authenticated
  using ((select auth.uid()) = owner_id);

create policy regime_snapshots_owner_select on public.regime_snapshots
  for select to authenticated
  using ((select auth.uid()) = owner_id);

create policy positions_owner_select on public.positions
  for select to authenticated
  using ((select auth.uid()) = owner_id);

create policy trades_owner_select on public.trades
  for select to authenticated
  using ((select auth.uid()) = owner_id);

create policy ai_decisions_owner_select on public.ai_decisions
  for select to authenticated
  using ((select auth.uid()) = owner_id);

create policy shadow_evaluations_owner_select on public.shadow_evaluations
  for select to authenticated
  using ((select auth.uid()) = owner_id);

create policy equity_snapshots_owner_select on public.equity_snapshots
  for select to authenticated
  using ((select auth.uid()) = owner_id);

create policy daily_reports_owner_select on public.daily_reports
  for select to authenticated
  using ((select auth.uid()) = owner_id);

create policy bot_commands_owner_select on public.bot_commands
  for select to authenticated
  using ((select auth.uid()) = owner_id);

create policy bot_commands_owner_insert on public.bot_commands
  for insert to authenticated
  with check ((select auth.uid()) = owner_id);

-- Reporting views (security_invoker preserves caller RLS)
create or replace view public.v_strategy_performance
with (security_invoker = true) as
select
  owner_id,
  strategy,
  ai_mode,
  count(*) as trades_count,
  count(*) filter (where net_pnl > 0) as wins,
  count(*) filter (where net_pnl <= 0) as losses,
  round(
    100.0 * count(*) filter (where net_pnl > 0) / nullif(count(*), 0),
    2
  ) as win_rate_pct,
  round(coalesce(sum(net_pnl), 0)::numeric, 4) as total_net_pnl_usd,
  round(coalesce(sum(fee_usd), 0)::numeric, 4) as total_fee_usd,
  round(coalesce(avg(hold_minutes), 0)::numeric, 2) as avg_hold_minutes,
  round(
    coalesce(sum(net_pnl) filter (where net_pnl > 0), 0)::numeric
    / nullif(abs(coalesce(sum(net_pnl) filter (where net_pnl < 0), 0)::numeric), 0),
    3
  ) as profit_factor
from public.trades
group by owner_id, strategy, ai_mode;

create or replace view public.v_ai_shadow_ab_summary
with (security_invoker = true) as
select
  owner_id,
  count(*) as rejected_evaluated_count,
  count(*) filter (where ai_was_right) as correct_rejects,
  count(*) filter (where not ai_was_right) as missed_winners,
  round(
    100.0 * count(*) filter (where ai_was_right) / nullif(count(*), 0),
    2
  ) as reject_accuracy_pct,
  round(coalesce(sum(case when hypothetical_net_pnl < 0 then -hypothetical_net_pnl else 0 end), 0)::numeric, 4) as loss_avoided_usd,
  round(coalesce(sum(case when hypothetical_net_pnl > 0 then hypothetical_net_pnl else 0 end), 0)::numeric, 4) as profit_missed_usd,
  round(coalesce(-sum(hypothetical_net_pnl), 0)::numeric, 4) as net_ai_value_usd
from public.shadow_evaluations
group by owner_id;

-- Realtime publication for live Dashboard updates
do $$
declare
  tbl text;
begin
  foreach tbl in array array[
    'bot_config',
    'bot_heartbeat',
    'positions',
    'trades',
    'ai_decisions',
    'regime_snapshots'
  ]
  loop
    if not exists (
      select 1
      from pg_publication_tables
      where pubname = 'supabase_realtime'
        and schemaname = 'public'
        and tablename = tbl
    ) then
      execute format('alter publication supabase_realtime add table public.%I', tbl);
    end if;
  end loop;
end;
$$;
