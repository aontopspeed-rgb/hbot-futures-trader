# คลังทรัพยากร & บทวิเคราะห์โปรเจกต์บอทเทรด Futures (Re-Analysis Blueprint)

> **สถานะเอกสาร**: อัปเกรดเป็น **Dual-Venue (`Hyperliquid` + `Lighter 0% Fee`)** + **กลยุทธ์ Round 3 (`1h` CTA + `4h/1d` + Chandelier ATR Trailing)** + **Round 4 Bounded Adaptive Brain** (ผ่าน 365-Day Walk-Forward Backtest & Adaptive Stress Test แล้ว) และตั้งค่า **Supabase Free Org (Singapore, 11 ตาราง)** + ตรวจสอบ **Cloudflare Workers Paid** + สร้างไฟล์ `.env` พร้อมเชื่อม Testnet แล้ว (ดูรายละเอียดใน [README.md](file:///Users/tanapol/Desktop/เทรดหุ้น/README.md) และ [BUG_LOG.md](file:///Users/tanapol/Desktop/เทรดหุ้น/BUG_LOG.md))  
> อัปเดตล่าสุด: 2027-01-01

---

## 1. คลังทรัพยากรทั้งหมดที่เรามี (Complete Resource Inventory)

| ทรัพยากร | สิ่งที่ได้ / บทบาทในระบบ | สถานะ & สิ่งที่ต้องเช็ก |
|---|---|---|
| **1. ทุนเทรดเริ่มต้น** | **10,000 บาท (~\$285–\$300 USD)** แบ่งปล่อย 3 ขั้น (ขั้น 0 = 0 บาท Testnet → ขั้น 1 = \$100 Pilot → ขั้น 2 = เติมเต็ม \$300 เมื่อสอบผ่าน) | เตรียมไว้ลงตามเกณฑ์สอบผ่าน |
| **2. Google AI Ultra & GCP Cloud** | **Developer Program Premium**: เครดิตรายเดือน **`฿1,361.52/เดือน`** (`all of Google Cloud Platform`, หมดอายุ `1 ม.ค. 2571`) + Welcome credit `฿10,211.40` (Billing `012EBF-9EBAA7-C39A11`) — **โปรเจกต์ `hbot-trading-sg` (`indigo-almanac-519506-s0`)**, Budget Alert `hbot-sg-guard-500thb` (`฿500/เดือน`) | **รันจริง 24/7 แล้ว** (`hbot-sg-01` / `asia-southeast1-a` / `e2-micro` / `35.198.212.16` / `~\$8.20/เดือน` ตัดจากเครดิตฟรี = 0 บาท) |
| **3. Supabase (Free Org แยกต่างหาก + Pro เดิม)** | แยก **Free Org `hbot-trading`** (`\$0/เดือน`, Slug `lalqegsczidbflzafoui`) → โปรเจกต์ **`hbot-futures-testnet`** (`eqorhxgtlvyihhnsutfo`, โซน **Singapore `ap-southeast-1`**) ไม่แตะโปรเจกต์ Pro เดิม (`ojcxvhpdtezbtuclwydx`) | **สร้างแล้ว & รัน Migration ครบ 11 ตาราง + RLS + Realtime** *(รอสร้าง Auth User + ใส่ `service_role` / `BOT_OWNER_ID` ใน `bot/.env`)* |
| **4. Cloudflare (~170 บาท/เดือน)** | **Workers Paid** (`\$5/เดือน`, Account ID `5ee58b6444a5be865c91a05a238eeffd`, Subdomain `aontopspeed.workers.dev`, โควตาเหลือเฟือ: CPU `2.48M/30M ms`, Requests `1.83M/10M`, ค่าส่วนเกิน `\$0.00`) — **Dashboard Live ที่ `https://hbot-dashboard.pages.dev/`** + **Worker Live ที่ `https://hbot-control-worker.aontopspeed.workers.dev`** (`*/5 * * * *` Watchdog + 2-Way Telegram Webhook) | **Deploy ครบทั้ง Pages & Worker แล้ว** |
| **5. เครื่องพัฒนาหลัก (macOS)** | `/Users/tanapol/Desktop/เทรดหุ้น` มี `python3`, `node`, `npm` พร้อม (ยังไม่มี `docker`, `gcloud` — ลงเพิ่มตอน Deploy Cloud) | พร้อมใช้งาน |
| **6. Google Workspace Plugins ในแอป** | `Google Sheets`, `Google Drive`, `Gmail` — ตัวเสริมสำหรับ Export Trading Journal / บัญชีสรุปรายเดือน / Backup รายงาน | ติดตั้งแล้ว *(ยังไม่ Sign-in — เปิดใช้ภายหลังได้)* |
| **7. Telegram Bot** | แจ้งเตือนสด + สั่งงานบอทแบบ 2-Way (ฟรี) | สร้างได้ทันทีผ่าน `@BotFather` |
| **8. บัญชีเทรด** | เลือกใช้ **Binance USDⓈ-M Futures** เป็นกระดานหลัก (`https://www.binance.bh/en/my/dashboard` — REST API `https://fapi.binance.com` & Testnet `https://testnet.binancefuture.com` ไม่โดน Geo-block จาก GCP Singapore `35.198.212.16`!) และคง `Hyperliquid` / `Lighter` ไว้ในโค้ด — แผน 3 ขั้น: **Stage 0** `Testnet` (`0฿`, 2–4 สัปดาห์) → **Stage 1 Pilot** `\$100` (`SYMBOLS=ETH,SOL`, `ADAPTIVE_MODE=STATIC`) → **Stage 2 Full** `\$300` (`SYMBOLS=BTC,ETH,SOL`, `ADAPTIVE_MODE=STATIC`) | `BinanceFuturesAdapter` พร้อมแล้ว (รอ Testnet API Key) |

> **ผลจำลอง 365 วันบน Binance USDⓈ-M (`0.018%/0.045%` Fee, `round3_combined`, `2026-01-01` → `2027-01-01`)**:
> - `\$100 ETH,SOL` (`STATIC`): **`+\$38.20 (+38.20%)`**, `PF = 1.47`, `MaxDD = 10.14%`, `OOS = +6.17% (PF 1.25)` *(ชนะ `\$100 BTC,ETH,SOL` `+\$28.52` เพราะ `BTC` ติด `stepSize 0.001` & `minNotional \$50`)*
> - `\$300 BTC,ETH,SOL` (`STATIC`): **`+\$102.13 (+34.04%)`**, `PF = 1.33`, `MaxDD = 12.69%`, `OOS = +10.49% (PF 1.37)`, `BTC skip = 0`
> - **หมายเหตุสำคัญ**: หลังแก้ Bandit look-ahead (`BUG-011`) โหมด `STATIC` ชนะ `ADAPTIVE` ชัดเจน (`\$300`: `+\$102.13` vs `+\$21.67`) จึงแนะนำ `ADAPTIVE_MODE=STATIC` บน Binance
> - **ข้อควรระวังเรื่องกระดานเทรด**: เปิด API Key แบบ **Trade-Only (ห้ามเปิด Withdraw เด็ดขาด)** และจำกัด IP Whitelist ไว้ที่ `35.198.212.16` (`hbot-sg-01`) — และไม่ใช้เว็บที่ถูก ก.ล.ต./ดีอี สั่งบล็อกในไทย (Bybit, OKX, CoinEx, 1000X, XT.COM)

---

## 2. บทวิเคราะห์ใหม่จากทรัพยากรทั้งหมด (Critical Re-Analysis & Key Upgrades)

### ข้อค้นพบที่ 1 — กับดักค่าธรรมเนียม (Fee Drag Trap) บนทุน \$100
- ที่ Notional **\$200** (Margin \$40 @ Isolated 5x):
  - ถ้ายิง **Market Order (Taker `0.045%`)** ทั้งเข้าและออก ค่า Fee ไป-กลับ = **\$0.18** ซึ่งกินถึง **18% ของความเสี่ยง \$1.00/ไม้** (ไม้แพ้จะติดลบจริง `-\$1.18`)
  - แต่ถ้าเน้น **Maker Limit Order (Post-Only `0.015%`)** ทั้งฝั่งเข้า (สำหรับ Pullback/Sweep) และฝั่ง TP1/TP2 ค่า Fee ไป-กลับเหลือเพียง **\$0.06** (**ถูกกว่า 3 เท่า!**)
- **ปรับสเปกให้ชนะค่าธรรมเนียม**:
  - เน้น **5m Entry + 15m Context** (ถือไม้เฉลี่ย **15–60 นาที**, Time Stop **60 นาที**) แทน 3m ที่ Noise สูง
  - ระยะ **Hard SL ขั้นต่ำ** ไม่แคบเกิน **`0.40%` (BTC/ETH)** และ **`0.60%` (SOL)** กันโดนไส้เทียน Noise กวาด
  - ปรับ **Breakeven** หลังโดน TP1 (60%) เป็น **`Entry + 0.08%`** (คุ้มค่า Fee ไม่ให้ไม้กันทุนติดลบ) และ **TP2 (40%)** ที่ ~`+1.00%–1.50%`

### ข้อค้นพบที่ 2 — อัปเกรดสมอง AI เป็น 3 ชั้น (3-Tier AI Brain จาก Google AI Ultra)
- **Tier 1 (`Gemini Flash`, ~1 วิ — Signal Filter)**: ทำงานเฉพาะโหมด `AI_HYBRID` เมื่อ Rule เจอสัญญาณ เพื่อประเมิน `APPROVE`/`REJECT` + `confidence` + เหตุผลภาษาไทย
- **Tier 2 (`Gemini Pro`, ทุก 2–4 ชม. — Market Regime Detector)** *(อัปเกรดใหม่!)*: อ่านกราฟใหญ่ (`1h / 4h`) + Volatility + Funding Rate แล้วระบุสถานะตลาดลง Supabase (`TRENDING_UP`, `TRENDING_DOWN`, `RANGING`, `HIGH_RISK`):
  - ตลาด **`TRENDING`** → ใช้สูตร **Pullback / Breakout** ตามเทรนด์ (ห้ามสวนเทรนด์)
  - ตลาด **`RANGING`** → ใช้สูตร **Liquidity Sweep (Mean Reversion)**
  - ตลาด **`HIGH_RISK`** (ข่าวแรง/ผันผวนผิดปกติ) → พักบอทหรือลดขนาดอัตโนมัติ
- **Tier 3 (`Gemini Pro` + Antigravity `/schedule` — Daily Analyst & Shadow A/B Auditor)**: สรุปผลทุกเช้า + บันทึก **"What-If Shadow Log"** สำหรับไม้ที่ AI สั่ง `REJECT` เพื่อพิสูจน์ด้วยตัวเลขจริงว่าโหมด `AI_HYBRID` ชนะ `RULE_ONLY` จริงไหม

### ข้อค้นพบที่ 3 — คุมบอท 2 ทาง + กันบอทตายเงียบ (Cloudflare Workers + Supabase)
- ทำ **2-Way Telegram Control** ผ่าน Cloudflare Worker: `/status`, `/pause`, `/resume`, `/mode hybrid`, `/mode rule`, `/kill`
- ทำ **Watchdog Cron** บน Cloudflare Worker เช็ก Heartbeat ใน Supabase ทุก 5 นาที — ถ้าบอทเงียบเกิน 2 นาที แจ้งเตือนด่วนเข้า Telegram ทันที

### ข้อค้นพบที่ 4 — การตรวจสอบความเสี่ยงแบบตรงไปตรงมา (Honest Risk Audit)
- ป้องกัน Overfitting ด้วย **Walk-Forward Backtest (In-Sample vs Out-of-Sample)** รวม Maker/Taker Fee + Slippage จริง + Funding + Partial TP 60/40 + Time Stop
- รัน **Hyperliquid Testnet** อย่างน้อย **1–2 สัปดาห์** ให้เห็นระบบเสถียรและสถิติจริงก่อนโอน \$100
- ตัวบอท Python รันบน Mac ช่วงปรับจูน → ย้าย Docker ขึ้น **GCP VM โซน Singapore (`asia-southeast1`)** ด้วยเครดิต Google AI Ultra ตอนรัน 24/7 *(ไม่รันตัว Execution Engine บน Cloudflare Workers เพื่อหลีกเลี่ยง US Geo-block ของ Hyperliquid และปัญหา WebSocket Python)*

---

## 3. แผนแบ่งงบ 10,000 บาท (3 ขั้น) & กฎเซฟตี้ (Locked Risk Parameters)

- **งบตั้งต้นก้อนแรกรวม**: **10,000 บาท (~\$285–\$300 USD)**
  - **ขั้น 0 — 0 บาท (กำลังทำตอนนี้)**: Backtest ยาว 6 เดือน (180 วัน) ข้ามทุกภาวะตลาด + รัน Testnet ฟรี 2–4 สัปดาห์
  - **ขั้น 1 — Pilot 1/3 (\$100 ≈ 3,400 บาท)**: เทรดจริง 1–2 เดือน (30–50 ไม้) — Risk 1% = **\$1.00/ไม้**, Max Notional **\$250**, Daily Loss Limit 3% = **\$3.00**, Equity Floor **\$80** (เสี่ยงจริงเต็มที่ ~700 บาท)
  - **ขั้น 2 — เติมเต็มงบ 10,000 บาท (\$300 USD)** *(เฉพาะเมื่อขั้น 1 ผ่านเกณฑ์ `PF >= 1.25` และ `MaxDD < 10%`)* — Risk 1% = **\$3.00/ไม้**, Max Notional **\$750**, Daily Loss Limit 3% = **\$9.00**, Equity Floor **\$240**
- **Margin & Leverage**: **Isolated Margin 5x** (Liquidation ห่าง ~18–19% vs Hard SL ~`0.60%–1.60%`)
- **Position Sizing**: `Notional = Risk / SL%`, แบ่งปิด 60%/40% ด้วย `reduce_only=True` + ดึง `szDecimals` สดจาก Hyperliquid `meta` เสมอ
- **Max Open Positions**: **สูงสุด 1 ไม้พร้อมกัน** (สแกน `BTC/ETH/SOL` เลือกสัญญาณคมสุด กันความเสี่ยงซ้ำซ้อนและกัน Margin ตึง)
- **Circuit Breakers**:
  - **Max Daily Loss**: ขาดทุนรวมเกิน **3%/วัน** (\$3 ที่ทุน \$100 / \$9 ที่ทุน \$300) → หยุดเปิดไม้ใหม่ทันที + แจ้งเตือน Telegram
  - **Consecutive Loss Cooldown**: แพ้ติดกัน **3 ไม้** → พักบอทอัตโนมัติ 2 ชม.
  - **Hard Account Equity Floor**: **-20%** (\$80 ที่ทุน \$100 / \$240 ที่ทุน \$300) → ทำงาน Kill Switch หยุดบอทถาวรจนกว่าพี่จะตรวจและปลดล็อก
  - **AI Filter Fail-safe**: ถ้า Gemini API ล่ม/Timeout → Default เป็น `SKIP`
  - **Emergency Kill Switch**: กดหยุด/ปิดโพซิชันฉุกเฉินได้ทั้งจาก Web Dashboard และ Telegram

---

## 4. กลยุทธ์ไม้สั้น 3 สูตร (ผูกกับ Market Regime + Backtest แข่งกัน)

1. **`VWAP + EMA Micro-Pullback (5m / 15m)`** — สำหรับตลาด `TRENDING` (ย่อแตะแนวแล้วดีด เน้น Maker Limit)
2. **`Micro-Breakout + Volume Squeeze (5m)`** — สำหรับตลาด `TRENDING` / บีบตัวพร้อมระเบิด
3. **`Liquidity Sweep Scalp (5m)`** — สำหรับตลาด `RANGING` (ดักตบไส้เทียนกลับกรอบ เน้น Maker Limit)

---

## 5. แผนโครงสร้างระบบที่จะสร้างทีเดียว (Planned Repo Layout)

- **`bot/`** — Python Core Engine, Walk-Forward Backtest Arena (3 สูตรบนทุน \$100), Risk Manager, `PaperAdapter` + `HyperliquidAdapter` (Testnet & Mainnet), 3-Tier Gemini AI Brain + Shadow A/B Logger, Supabase Sync, Telegram Notifier, `Dockerfile` + `docker-compose.yml`
- **`supabase/`** — SQL Schema + RLS Policies + Views + Shadow A/B Analytics
- **`dashboard/`** — Cloudflare Pages Web Dashboard + Cloudflare Worker สำหรับ 2-Way Telegram Webhook & Watchdog Cron

---

## 6. Checklist เตรียมพร้อมก่อนขึ้น Testnet / Live

- [x] ตั้งค่า **Supabase Free Org แยกต่างหาก** (`hbot-trading`, `\$0/เดือน`) + โปรเจกต์ **`hbot-futures-testnet`** โซน Singapore (`ap-southeast-1`, `https://eqorhxgtlvyihhnsutfo.supabase.co`) + รัน SQL Migration ครบ 11 ตาราง + RLS + Realtime
- [x] ตรวจสอบบัญชี **Cloudflare Workers Paid** (`5ee58b6444a5be865c91a05a238eeffd`, `aontopspeed.workers.dev`) พร้อมใช้งานและโควตาเหลือเฟือ
- [x] สร้างไฟล์ตั้งค่าเริ่มต้น [bot/.env](file:///Users/tanapol/Desktop/เทรดหุ้น/bot/.env) (`hyperliquid`, `testnet`, `1h`, `AI_HYBRID`, `APPROVAL_REQUIRED`, `h1_pullback_cta,h1_donchian_48`) และ [dashboard/.env](file:///Users/tanapol/Desktop/เทรดหุ้น/dashboard/.env)
- [x] สร้าง Owner User ใน Supabase `Authentication -> Users`, นำ `User UID` ไปใส่ `BOT_OWNER_ID` ใน `bot/.env` และรัน SQL ใน [seed_owner_example.sql](file:///Users/tanapol/Desktop/เทรดหุ้น/supabase/seed_owner_example.sql)
- [x] วาง `service_role` / `Secret key` ของ Supabase ลงใน `SUPABASE_SERVICE_ROLE_KEY` ใน `bot/.env` *(ทดสอบเชื่อมจริงผ่าน `--mode paper --once` แล้ว: เขียน `bot_heartbeat`, `regime_snapshots`, `equity_snapshots` ได้ HTTP 201)*
- [x] Deploy **Web Dashboard** ขึ้น **Cloudflare Pages**: `https://hbot-dashboard.pages.dev/` (HTTP 200, Supabase Auth login พร้อมใช้งาน, 0 errors)
- [x] สร้างสคริปต์ตรวจความพร้อม [check_setup.py](file:///Users/tanapol/Desktop/เทรดหุ้น/bot/scripts/check_setup.py) (Supabase OK + Hyperliquid Public Live Prices OK)
- [x] เช็กสิทธิ์เครดิตรายเดือน **Google AI Ultra** (Google AI Studio / Developer Program) + สร้าง Gemini API Key ใส่ใน `bot/.env` (บรรทัด 51) *(อัปเกรดเป็น `gemini-3.8-flash` + fallback `gemini-3.5-flash-lite` แล้ว)*
- [x] สร้าง Telegram Bot Token (`@aon_hbot_2027_bot`) + `TELEGRAM_CHAT_ID` ใส่ใน `bot/.env` (บรรทัด 66–67)
- [x] Deploy `worker/` (`hbot-control-worker`) ขึ้น Cloudflare Workers: `https://hbot-control-worker.aontopspeed.workers.dev` (`/health` 200 OK, `/telegram` 403-protected, Secrets 6/6, Webhook & slash commands ลงทะเบียนแล้ว, Watchdog Cron `*/5 * * * *` ทำงานอัตโนมัติ)
- [x] ย้าย Docker Bot ขึ้น **GCP Singapore VM (`hbot-sg-01`, `asia-southeast1-a`, `e2-micro`, `35.198.212.16`)** รัน **Live Paper Mode 24/7** สำเร็จแล้ว (`check_setup.py` ในคอนเทนเนอร์ `[OK]` ครบ 4/4, `restart: unless-stopped`, 1 GB swapfile, ปิดตัวรันบน Mac แล้ว — พี่ปิด Mac ได้เลย! เครดิตฟรี `฿1,361.52/เดือน` + Budget Alert `฿500/เดือน`)
- [x] อัปเกรด [Dockerfile](file:///Users/tanapol/Desktop/เทรดหุ้น/bot/Dockerfile) + [docker-compose.yml](file:///Users/tanapol/Desktop/เทรดหุ้น/bot/docker-compose.yml) (`512m` cap) + สคริปต์ติดตั้งอัตโนมัติ [gcp_vm_bootstrap.sh](file:///Users/tanapol/Desktop/เทรดหุ้น/bot/scripts/gcp_vm_bootstrap.sh) (1 GB swapfile สำหรับ `e2-micro` Singapore) และ Push ขึ้น **GitHub Private Repo**: `https://github.com/aontopspeed-rgb/hbot-futures-trader` (`main`, ผ่านการตรวจไม่หลุด Secret 100%)
