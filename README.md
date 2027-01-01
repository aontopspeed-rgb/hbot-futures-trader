# Hyperliquid Short-Term Futures Trading Bot (\$100 Pilot)

ระบบบอทเทรด Futures ระยะสั้น (5m / 15m) สำหรับ **Hyperliquid** ออกแบบมาสำหรับทุนเริ่มต้น **\$100** โดยใช้ **ของที่เรามีอยู่แล้วทั้งหมด** (**Google AI Ultra** + **Supabase Pro** + **Cloudflare** + **Telegram**)

---

## โครงสร้างโปรเจกต์

- `bot/` — Python 3.12 Core Engine, **Bounded Adaptive Trader Brain** (`adaptive/`: `DynamicPlaybook` + `AdaptiveScaler` + `StrategyBanditAllocator` + `TacticalAiTrader` + `MetaCoach` Backtest Gate), Multi-Venue Walk-Forward Backtest Arena (`Hyperliquid` vs `Lighter 0%` vs `Binance USDⓈ-M Futures`), Risk Manager คุมทุน 10,000฿ (3 ขั้น), `PaperAdapter` + `BinanceFuturesAdapter` (พร้อม Live Sync ครบวงจร) + `HyperliquidAdapter` + `LighterAdapter`, Round 3 (`1h/4h/1d` CTA ผ่าน 365d Stress Test), `Dockerfile` + `docker-compose.yml`
- `supabase/` — Migrations (`20270101000000_init_trading_bot.sql` + `20270101000100_adaptive_brain.sql` + `20270101000200_add_binance_venue.sql`) พร้อม RLS, Indexes, Reporting Views, `strategy_playbooks`, และ Realtime publication
- `worker/` — Cloudflare Worker สำหรับ **2-Way Telegram Control** (`/status`, `/pause`, `/resume`, `/mode hybrid`, `/mode rule`, `/kill`) + **Watchdog Cron ทุก 5 นาที**
- `dashboard/` — Cloudflare Pages Web Dashboard (React + Vite + Tailwind CSS) รองรับทั้งโหมด Live (Supabase Auth + RLS) และโหมด Preview ผล Backtest Arena จริง

---

## 1. ทดสอบทันที (ไม่ต้องใช้ API Key หรือเงินจริง)

```bash
# รัน Unit Tests
cd bot
.venv/bin/pytest -v

# รัน Dual-Venue 52-Day Walk-Forward Backtest Arena (Hyperliquid vs Lighter 0% Fee — ทุน $100)
.venv/bin/python -m hbot.backtest.arena
cp reports/backtest_arena_latest.json ../dashboard/public/backtest_arena_latest.json

# ทดสอบ Paper Trading 1 รอบบนราคาสด (เลือก Venue ได้ทั้ง 3 กระดาน)
.venv/bin/python -m hbot.runner --mode paper --venue binance --ai-mode RULE_ONLY --adaptive-mode STATIC --once
.venv/bin/python -m hbot.runner --mode paper --venue hyperliquid --ai-mode RULE_ONLY --once
.venv/bin/python -m hbot.runner --mode paper --venue lighter --ai-mode RULE_ONLY --once
```

---

## 2. ตั้งค่า Supabase Pro

1. สร้างโปรเจกต์ใหม่บน Supabase Pro (โซน Singapore `ap-southeast-1`)
2. เปิด **SQL Editor** แล้วรันไฟล์ `supabase/migrations/20270101000000_init_trading_bot.sql`
3. ไปที่ **Authentication → Users** สร้างบัญชีของพี่เองแล้วคัดลอก `User UID`
4. รัน SQL จาก `supabase/seed_owner_example.sql` เพื่อสร้างแถว `bot_config` เริ่มต้น
5. จดค่า 3 อย่าง: `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`, และ `BOT_OWNER_ID`

---

## 3. Deploy Cloudflare Worker (Telegram Control + Watchdog) & Dashboard

### Cloudflare Worker (`worker/`)
```bash
cd worker
npm install
npx wrangler secret put SUPABASE_URL
npx wrangler secret put SUPABASE_SERVICE_ROLE_KEY
npx wrangler secret put BOT_OWNER_ID
npx wrangler secret put TELEGRAM_BOT_TOKEN
npx wrangler secret put ALLOWED_TELEGRAM_CHAT_ID
npx wrangler secret put TELEGRAM_WEBHOOK_SECRET
npx wrangler deploy
```
จากนั้นผูก Telegram Webhook ไปที่ `https://<worker-url>/telegram` พร้อมส่ง `secret_token` ให้ตรงกับ `TELEGRAM_WEBHOOK_SECRET`

### Cloudflare Pages Dashboard (`dashboard/`)
1. Connect GitHub Private Repo หรืออัปโหลด `dashboard/dist/` ขึ้น Cloudflare Pages
2. ตั้ง Environment Variables: `VITE_SUPABASE_URL`, `VITE_SUPABASE_ANON_KEY`
3. คำสั่ง Build: `npm run build` | Output directory: `dist`

---

## 4. ขั้นตอนขึ้น Hyperliquid Testnet → GCP Singapore → Mainnet \$100

1. คัดลอก `bot/.env.example` → `bot/.env` แล้วใส่ค่า **Google AI Studio (`GEMINI_API_KEY` จากเครดิต Google AI Ultra)**, **Supabase**, **Telegram**, และ **Hyperliquid Testnet API Wallet (Agent Wallet — ถอนเงินไม่ได้)**
2. รัน **Testnet** บน Mac อย่างน้อย 1–2 สัปดาห์:
   ```bash
   cd bot
   .venv/bin/python -m hbot.runner --mode testnet --ai-mode AI_HYBRID
   ```
3. เมื่อต้องการรัน 24/7 ให้เปิด **GCP VM โซน Singapore (`asia-southeast1`)** ด้วยเครดิต **Google AI Ultra** *(ไม่แนะนำโซน US เพื่อเลี่ยง Geo-block)* แล้วรัน:
   ```bash
   docker compose up -d --build
   ```
4. หลังสถิติและระบบเสถียรบน Testnet ค่อยเปลี่ยนเป็น `EXCHANGE_MODE=mainnet` พร้อมเติมทุนจริง **\$100 USDC บน Arbitrum** (+ ETH ~\$1–\$2 สำหรับค่า Gas โอนเข้าครั้งแรก)

---

## ข้อควรระวังด้านความปลอดภัย

- **ห้าม Commit ไฟล์ `.env` หรือ Private Key ลง Git เด็ดขาด**
- ใช้เฉพาะ **API Wallet / Agent Wallet** ที่เทรดได้อย่างเดียว (ไม่มีสิทธิ์ถอนเงิน)
- เก็บ Seed Phrase ของ Wallet หลักแบบ Offline เท่านั้น
