-- Allow 'binance' alongside 'hyperliquid' and 'lighter' in exchange_venue check constraints.

alter table public.bot_config
  drop constraint if exists bot_config_exchange_venue_check;

alter table public.bot_config
  add constraint bot_config_exchange_venue_check
  check (exchange_venue in ('hyperliquid', 'lighter', 'binance'));

alter table public.bot_heartbeat
  drop constraint if exists bot_heartbeat_exchange_venue_check;

alter table public.bot_heartbeat
  add constraint bot_heartbeat_exchange_venue_check
  check (exchange_venue in ('hyperliquid', 'lighter', 'binance'));
