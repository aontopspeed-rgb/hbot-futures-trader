-- Adaptive Trader Brain Schema Upgrade
-- Adds DynamicPlaybook storage, Walk-Forward Backtest Gate audit history,
-- adaptive mode controls, and tactical per-trade AI parameter columns.

alter table public.bot_config
  alter column active_strategies set default array['h1_pullback_cta', 'h1_donchian_48']::text[],
  add column if not exists adaptive_mode text not null default 'APPROVAL_REQUIRED'
    check (adaptive_mode in ('STATIC', 'APPROVAL_REQUIRED', 'AUTO_ADAPT')),
  add column if not exists active_playbook_json jsonb not null default '{}'::jsonb;

alter table public.ai_decisions
  add column if not exists risk_multiplier numeric(6, 3),
  add column if not exists sl_atr_mult numeric(6, 3),
  add column if not exists tp1_rr numeric(6, 3),
  add column if not exists trail_atr_mult numeric(6, 3);

create table if not exists public.strategy_playbooks (
  id bigint generated always as identity primary key,
  owner_id uuid not null references auth.users (id) on delete cascade,
  version integer not null,
  status text not null default 'PROPOSED'
    check (status in ('PROPOSED', 'ACTIVE', 'REJECTED', 'ROLLED_BACK')),
  playbook_json jsonb not null,
  baseline_oos_pf numeric(8, 3),
  proposed_oos_pf numeric(8, 3),
  baseline_max_dd numeric(8, 3),
  proposed_max_dd numeric(8, 3),
  passed_gate boolean not null default false,
  rationale_th text,
  created_at timestamptz not null default now(),
  activated_at timestamptz
);

create index if not exists strategy_playbooks_owner_created_idx
  on public.strategy_playbooks (owner_id, created_at desc);

alter table public.strategy_playbooks enable row level security;
alter table public.strategy_playbooks force row level security;

create policy strategy_playbooks_owner_select on public.strategy_playbooks
  for select to authenticated
  using ((select auth.uid()) = owner_id);

create policy strategy_playbooks_owner_update on public.strategy_playbooks
  for update to authenticated
  using ((select auth.uid()) = owner_id)
  with check ((select auth.uid()) = owner_id);

do $$
begin
  if not exists (
    select 1
    from pg_publication_tables
    where pubname = 'supabase_realtime'
      and schemaname = 'public'
      and tablename = 'strategy_playbooks'
  ) then
    alter publication supabase_realtime add table public.strategy_playbooks;
  end if;
end;
$$;
