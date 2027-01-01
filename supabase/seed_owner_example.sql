-- ตัวอย่าง SQL สำหรับสร้างค่าตั้งต้นให้ Owner หลังสร้างบัญชีใน Supabase Auth
-- 1) ไปที่ Supabase Dashboard > Authentication > Users > คัดลอก User UID ของพี่
-- 2) แทนที่ <YOUR_AUTH_USER_UUID> แล้วรันคำสั่งด้านล่างใน SQL Editor

/*
insert into public.bot_config (
  owner_id,
  ai_mode,
  adaptive_mode,
  exchange_venue,
  exchange_mode,
  is_paused,
  kill_switch,
  initial_capital,
  risk_per_trade_pct,
  leverage,
  max_notional_usd,
  daily_loss_limit_pct,
  equity_floor_usd,
  max_consec_losses,
  cooldown_minutes,
  ai_timeout_action,
  symbols,
  active_strategies
)
values (
  '<YOUR_AUTH_USER_UUID>'::uuid,
  'AI_HYBRID',
  'APPROVAL_REQUIRED',
  'hyperliquid',
  'testnet',
  false,
  false,
  100.0000,
  0.01000,
  5,
  250.0000,
  0.03000,
  80.0000,
  3,
  120,
  'SKIP',
  array['BTC', 'ETH', 'SOL'],
  array['h1_pullback_cta', 'h1_donchian_48']
)
on conflict (owner_id) do nothing;
*/
