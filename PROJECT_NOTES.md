# สมุดจดโปรเจกต์ & คู่มือรันบอทเทรด Futures (Master Project Notes & Runbook)

> **สถานะล่าสุด (2027-01-02):** **รันจริง 24/7 ในขั้น Stage 0 — Binance USDⓈ-M Futures Demo (อัปเกรดสูตร `U8_NoADA + Top-2 + M5a` ผ่าน Carbon Audit + Parity 100% กับ `EXP-011`)** บน GCP Singapore (`hbot-sg-01`, `35.198.212.16`, Docker `hyperliquid-hbot`)
> - **กระดาน & โหมดปัจจุบัน:** `EXCHANGE_VENUE=binance` | `EXCHANGE_MODE=testnet` → `https://demo-fapi.binance.com` (`check_setup.py` เขียวครบ **`5/5 [OK]`**, ยอดเงินจำลองตั้งต้น **`$5,000.00` USDT**, คีย์ชื่อ `hbot-demo`)
> - **พารามิเตอร์ที่รันอยู่:** `TIMEFRAME=1h` | `SYMBOLS=ETH,SOL,BNB,AVAX,LINK,DOGE,XRP,DOT` (`U8_NoADA`) | **`TOP_K_SYMBOLS=2`** + **`MACRO_MIN_ADX_1D=20.0`** + **`MACRO_MIN_SPREAD_1D=0.010`** + **`MACRO_REQUIRE_1D_SLOPE=true`** | **`DONCHIAN_MIN_ADX_4H=22.0`** | **`COOLDOWN_MINUTES=1440` (`24 ชม.`)** | `ADAPTIVE_MODE=STATIC` | `AI_MODE=RULE_ONLY` *(สลับ `AI_HYBRID` ได้ตลอดผ่าน Telegram `/mode` หรือ Dashboard)* | `ACTIVE_STRATEGIES=h1_pullback_cta,h1_donchian_48` | `EQUITY_CAP_USD=100.0` *(จำลองพอร์ต `$100` แบบ 1:1 บนยอด Demo `$5,000`)* | `MAX_NOTIONAL_USD=250` (`5x` Isolated)
> - **Auto-Deploy:** GitHub `main` → Read-Only Deploy Key `hbot-sg-01-readonly` (ID `175173438`) → Cron ทุก 5 นาที (`bot/scripts/auto_update_gcp.sh`)
> - **Antigravity Cloud Project:** `เทรดหุ้น (Cloud)` (ID: `18117ff7-ccbb-470c-9738-20a418dfa464`)
> - **เอกสารที่เกี่ยวข้อง:** [AGENTS.md](AGENTS.md) | [BOT_LOGIC.md](BOT_LOGIC.md) | [EXPERIMENTS.md](EXPERIMENTS.md) | [CARBON_AUDIT_LOG.md](CARBON_AUDIT_LOG.md) | [README.md](README.md) | [SYSTEM_FLOW.md](SYSTEM_FLOW.md) | [BUG_LOG.md](BUG_LOG.md) | [bot/.env.example](bot/.env.example)

> [!CAUTION]
> **กฎความปลอดภัย:** ห้ามบันทึก `API Key`, `API Secret`, `SUPABASE_SERVICE_ROLE_KEY`, `TELEGRAM_BOT_TOKEN`, หรือ Private Key ลงไฟล์ใน Git เด็ดขาด คีย์จริงทั้งหมดเก็บอยู่ใน `/home/tanapol/hbot-futures-trader/bot/.env` (`chmod 600`) บน VM เท่านั้น

---

## 1. คลังทรัพยากร & ลิงก์ด่วนทั้งหมด (Complete Resource Inventory)

| ทรัพยากร | รายละเอียด / URL / ID สำคัญ | สถานะ |
|---|---|---|
| **1. ทุนเทรดทั้งหมด** | **10,000 บาท (~\$285–\$300 USD)** แบ่งปล่อย 3 ขั้น (`Stage 0` `0฿` Demo → `Stage 1` `$100` Pilot → `Stage 2` `$300` เต็มงบ) | กำลังรัน **Stage 0 (`0฿`)** |
| **2. Binance Demo Trading (Stage 0)** | หน้าเทรด: `https://demo.binance.com/en/futures/ETHUSDT` \| สร้าง/จัดการคีย์: `https://demo.binance.com/en/my/settings/api-management` \| REST API: `https://demo-fapi.binance.com` (`HTTP 200` จากสิงคโปร์) \| ชื่อคีย์: **`hbot-demo`** \| เงินจำลอง: **`$5,000.00` USDT** | **เชื่อมต่อสดแล้ว (`[OK]`)** |
| **3. Binance Live Portal (Stage 1+)** | พอร์ทัลหลัก: `https://www.binance.bh/en/my/dashboard` \| REST API: `https://fapi.binance.com` (`HTTP 200` จากสิงคโปร์, US Devbox ติด `HTTP 451`) \| สิทธิ์ API Key จริง: **ติ๊กเฉพาะ `Enable Futures` (ห้ามเปิด Withdraw เด็ดขาด)** + IP Whitelist: **`35.198.212.16`** | รอผ่าน Stage 0 (2–4 สัปดาห์) |
| **4. GCP Singapore VM (`24/7`)** | โปรเจกต์: **`hbot-trading-sg`** (`indigo-almanac-519506-s0`) \| VM: **`hbot-sg-01`** \| Zone: `asia-southeast1-a` \| สเปก: `e2-micro` + 1 GB swapfile \| IP: **`35.198.212.16`** \| User: `tanapol` \| Repo: `/home/tanapol/hbot-futures-trader` \| Container: `hyperliquid-hbot` (`mem_limit: 512m`, `restart: unless-stopped`) \| ไฟล์สำรอง `.env`: `bot/.env.bak` | **รันจริง 24/7 แล้ว** *(เครดิตฟรี `฿1,361.52/เดือน` + Budget Alert `฿500/เดือน`, หมดอายุ `1 ม.ค. 2571`)* |
| **5. GitHub Private Repo** | `https://github.com/aontopspeed-rgb/hbot-futures-trader` (branch `main`) \| Deploy Key: **`hbot-sg-01-readonly`** (ID `175173438`, Read-Only) \| Cron: `*/5 * * * *` log ที่ `/home/tanapol/hbot_auto_update.log` | **Auto-Deploy ทำงานแล้ว** |
| **6. Supabase (Singapore)** | Free Org: **`hbot-trading`** (`$0/เดือน`, Slug `lalqegsczidbflzafoui`) \| Project: **`hbot-futures-testnet`** (`ap-southeast-1`) \| URL: `https://eqorhxgtlvyihhnsutfo.supabase.co` \| Owner UID: `ceae0cd2-98bd-4b05-82d7-077485612ff9` \| 11 ตาราง + RLS + Realtime *(ไม่แตะโปรเจกต์ Pro เดิม `ojcxvhpdtezbtuclwydx`)* | **เชื่อมต่อสดแล้ว (`[OK]`)** |
| **7. Cloudflare Pages & Worker** | Dashboard: **`https://hbot-dashboard.pages.dev/`** \| Worker: **`https://hbot-control-worker.aontopspeed.workers.dev`** (`*/5 * * * *` Watchdog ออฟไลน์เกิน `240s` + `/telegram` webhook) \| Account ID: `5ee58b6444a5be865c91a05a238eeffd` | **Live & ทำงานอัตโนมัติ** |
| **8. Gemini AI (Google AI Ultra)** | Primary: `gemini-3.5-flash-lite` → Fallback: `gemini-3.8-flash` \| `AI_TIMEOUT_SEC=6.0` \| `AI_TIMEOUT_ACTION=SKIP` \| `REGIME_REFRESH_MINUTES=120` | **เชื่อมต่อสดแล้ว (`[OK]`)** |
| **9. Telegram Bot (2-Way Control)** | Bot: **`@aon_hbot_2027_bot`** \| คำสั่ง: `/status`, `/pause`, `/resume`, `/mode hybrid`, `/mode rule`, `/kill` \| **ช่องทางส่งข่าวข้ามแชต Mac ↔ Cloud** (ดู `AGENTS.md` Sec 6.5) | **เชื่อมต่อสดแล้ว (`[OK]`)** |
| **10. กระดานสำรองในโค้ด** | `Hyperliquid` (`adapters/hyperliquid.py` — ยังขาด Live Sync loop ดู `KNOWN-002`) และ `Lighter 0% Fee` (`adapters/lighter.py` — skeleton ดู `KNOWN-001`) | คงโค้ดไว้เลือกสลับได้ |
| **11. Weekly Macro & Bot Brief** | Cron บน `hbot-sg-01`: `0 1 * * 1` UTC (= **ทุกวันจันทร์ 08:00 น. เวลาไทย**) \| สคริปต์: [weekly_macro_brief.py](bot/scripts/weekly_macro_brief.py) \| Log: `/home/tanapol/hbot_macro_brief.log` \| ส่งเข้า **`@aon_hbot_2027_bot`** *(ไม่ใช้โควตา Antigravity, ปิด Mac ไม่มีผล)* | **เปิดใช้งานแล้ว** |

---

## 2. ผลจำลองจริง 365 วันบน Binance USDⓈ-M Futures (2026-01-01 → 2027-01-01)

> **สมุดแล็บฉบับเต็มทุกรอบ (`EXP-001`–`EXP-023` + ใบรับรอง `AUDIT-001`/`AUDIT-002`):** ดู **[EXPERIMENTS.md](EXPERIMENTS.md)**, **[CARBON_AUDIT_LOG.md](CARBON_AUDIT_LOG.md)** และ **[lab/CARBON_REVIEW_PACKAGE.md](lab/CARBON_REVIEW_PACKAGE.md)**

จำลองด้วย `round3_combined` (`h1_pullback_cta` + `h1_donchian_48`), สเปกเหรียญจริงจาก `fapi.binance.com` (`BTC: stepSize 0.001 / minNotional $50`, `ETH: 0.001 / $20`, `SOL: 0.01 / $5`), และค่า Fee `USDT-M` (หักส่วนลด BNB `10%`: **`0.018%` Maker / `0.045%` Taker**):

| ทุนเริ่มต้น / ชุดเหรียญ | โหมด | กำไรสุทธิ (1 ปี) | Profit Factor | MaxDD | Untouched OOS | ข้อสังเกตสำคัญ |
|---|---|---:|---:|---:|---:|---|
| **`$100` — `ETH,SOL`** | **`STATIC`** | **`+$38.20 (+38.20%)`** | **`1.47`** | `10.14%` | **`+6.17%` (PF `1.25`)** | **คุ้มสุดสำหรับทุน `$100`** — ไม่ติดขั้นต่ำ BTC |
| `$100` — `BTC,ETH,SOL` | `STATIC` | `+$28.52 (+28.52%)` | — | — | — | BTC โดนปัดตก **35 สัญญาณ** และแบ่ง TP1/Runner ไม่ได้ **43/43 ไม้** |
| `$150–$200` — `BTC,ETH,SOL` | `STATIC` | `+17.4%` ถึง `+23.6%` | — | — | — | โซนก้ำกึ่ง ปัดไซส์ BTC ลงบ่อย |
| **`$300` — `BTC,ETH,SOL`** | **`STATIC`** | **`+$102.13 (+34.04%)`** | **`1.33`** | `12.69%` | **`+10.49%` (PF `1.37`)** | **BTC skip = `0`** ปลดล็อกครบ 3 เหรียญ |
| `$300` — `BTC,ETH,SOL` | `ADAPTIVE` | `+$21.67 (+7.22%)` | — | — | — | หลังแก้ Bandit look-ahead (`BUG-011`) **แพ้ `STATIC` ชัดเจน** จึงล็อก `STATIC` |

**หมายเหตุค่า Fee:**
- `USDT-M` ปกติ: `0.020%` Maker / `0.050%` Taker (ใช้ BNB จ่าย Fee ลด 10% เหลือ `0.018% / 0.045%`)
- `USDC-M` (โปรโมชัน): `0.000%` Maker / `0.040%` Taker — สลับได้ง่ายๆ แค่แก้ `BINANCE_QUOTE_ASSET=USDC`

**บทเรียนความเสี่ยงแบบตรงไปตรงมา:**
- แพ้ติดต่อกันสูงสุดใน 1 ปีอยู่ที่ **8 ไม้** และบางเดือน (ก.ค./ก.ย./ต.ค.) มีขาดทุนติดกัน (`-5%` ถึง `-12.8% DD`) ต้องรับแรงเหวี่ยงได้จริงโดยไม่แทรกแซงระบบกลางคัน

### ผลจำลอง 365 วัน: ตัวเลือกเพิ่มจำนวนไม้ต่อสัปดาห์ (`$100`, `STATIC`, `1h CTA`, `MAX_OPEN_POSITIONS=1`)

| ตัวเลือก | ชุดเหรียญ / เงื่อนไข | จำนวนไม้ (เฉลี่ย/สัปดาห์) | กำไรสุทธิ (1 ปี) | Profit Factor | MaxDD | Untouched OOS | ข้อสังเกต |
|---|---|---:|---:|---:|---:|---:|---|
| Baseline *(ค่าเดิม)* | `ETH,SOL` (`ADX 22`) | `115` (`2.2/สัปดาห์`) | `+$37.22` | `1.46` | `10.17%` | `+$5.22` (`PF 1.21`) | ค่าตั้งต้นเดิมก่อนเพิ่ม BNB |
| **ตัวเลือก 1 *(ค่าเดิมก่อนอัปเกรด `U8_NoADA`)*** | **`ETH,SOL,BNB`** (`ADX 22`) | `130` (`2.5/สัปดาห์`) | `+$54.02` | `1.57` | **`8.86%`** | `+$11.11` (`PF 1.41`) | **ผล 1 ปี 2026 ดี** *(แต่ผล 4Y–5Y ชน Floor ตาม `EXP-008`)* |
| **ตัวเลือก 2** | `ETH,SOL,BNB,AVAX` (`ADX 22`) | `139` (`2.6/สัปดาห์`) | `+$64.87` | `1.62` | `9.36%` | `+$16.15` (`PF 1.53`) | ระวัง **selection bias** จากการคัดเหรียญ |
| **ตัวเลือก 3** | `ETH,SOL,BNB,AVAX` + `ADX 18` | `154` (`2.9/สัปดาห์`) | `+$82.41` | `1.68` | `12.55%` | `+$25.18` (`PF 1.83`) | DD สูงขึ้น (`ADX 16` พุ่ง `17.65% DD` ไม่แนะนำ) |

> **หมายเหตุประวัติการอัปเกรด:** เดิมเคยเปิดใช้ **ตัวเลือก 1 (`ETH,SOL,BNB`, `ADX 22`)** เป็น Stage 0 Baseline รอบแรก ต่อมาหลังผลวิจัย 5 ปี `fapi` (`EXP-008`–`EXP-011`) จึงอัปเกรด Stage 0 Demo ขึ้นเป็นสูตรปัจจุบัน **`U8_NoADA + Top-2 + 1d Macro Gate + M5a`** (`ETH,SOL,BNB,AVAX,LINK,DOGE,XRP,DOT`, `DONCHIAN_MIN_ADX_4H=22.0`, `COOLDOWN_MINUTES=1440`) ซึ่งคุมความเสี่ยงและผ่าน `5/5` ปีบวกได้ดีกว่าการถือรายตัวเดิม *(ในชุด `U8_NoADA` ตัว `XRP`/`DOGE` ถูกคัดผ่าน `Top-2 + 1d Macro Gate` ไม่ได้เปิดเทรดทุกจังหวะ)*

### ผลจำลอง 365 วัน + Monte Carlo 2,000 รอบ: เปรียบเทียบ Risk ต่อไม้ (`1.0%`–`10.0%`, `ETH,SOL,BNB`, เริ่ม `$100`)

| Risk/ไม้ (`Lev`) | ปี 2026 (`PF 1.57`) | ปีฝืด (`PF 1.33`) ค่ากลาง | Worst 5% DD (ปีฝืด) | `P(DD>=50%)` (ปีฝืด) | ปีไซด์เวย์ (`PF 1.00`) | ข้อสรุปตรงๆ |
|---:|---:|---:|---:|---:|---:|---|
| `1.0%` (`5x`) | `$154.02` (`DD 8.9%`) | `$128.45` | `17.8%` | `0.0%` | `$98.26` | เซฟสุด *(ค่าปัจจุบัน Stage 0)* |
| `1.5%` (`5x`) | `$186.37` (`DD 13.2%`) | `$143.68` | `25.3%` | `0.0%` | `$96.14` | ขยับได้ทันทีไม่ชนเพดานโค้ด |
| **`2.0%` (`5x`)** | **`$225.90` (`DD 17.2%`)** | **`$159.36`** | `32.1%` | **`0.0%`** | **`$93.27`** | **แนะนำสุดสำหรับสายลุย** (ไม่เพิ่ม Lev) |
| **`2.5%` (`10x`)** | **`$270.98` (`DD 21.1%`)** | **`$175.27`** | `38.7%` | `0.1%` | **`$89.72`** | **เพดานสุดสำหรับสายซิ่ง** |
| `5.0%` (`10x`) | `$598.60` (`DD 38.4%`) | `$249.83` | `64.5%` | **`39.8%`** | `$65.27` | อันตราย — โซนพนัน |
| `10.0%` (`20x`) | `$1,654.46` (`DD 63.5%`) | `$287.07` | `89.8%` | **`100.0%`** | **`$18.92`** | ห้ามใช้ — ล้างพอร์ตจาก Volatility Drag! |

- **แผนจริตพี่ (กล้าได้กล้าเสียคุมกรอบ — ล็อกพิมพ์เขียวแล้วตาม **`AUDIT-002`** + `EXP-023`):** Stage 0 Demo คง `1.0%` จนผ่าน **`8–10` ไม้จริง (`EXP-013`)** เพื่อเช็กความนิ่งโค้ดและการ reconcile `userTrades + FUNDING_FEE` → พอขึ้น **Stage 1 (`$100` เงินจริง)** ใช้สูตรที่ **`Gemini Carbon (High)` อนุมัติแล้ว**:
  1. **พิมพ์เขียวหลัก Stage 1 (`AUDIT-002` APPROVED):** **`U7_USDC`** (`ETH,SOL,BNB,AVAX,LINK,DOGE,XRP`, ไม่มี `DOTUSDC`) + **`Risk 1.5%`** + **`DAILY_LOSS_LIMIT_PCT=0.045`** + **`Floor $70`** + **`TP1 45%`** (`5Y Production Parity: +$216.36, PF 1.24, DD 19.57%` | `2.63Y กราฟ USDC จริง: +$156.66 / LiveSlip +$152.21, PF 1.31, DD 14.7%`) — **ไม่ต้องแก้ `risk.py`**, โค้ดบังคับ **Single-Asset Mode + `ISOLATED 5x`** แบบ fail-closed แล้ว (`BUG-018a`) และแยกสถิติรอบใหม่ด้วย `STATS_EPOCH_UTC` (`BUG-018c`)
  2. **หมายเหตุความจริงหลังหัก Haircut (`AUDIT-002`):** คาดหวัง `Live PF ~ 1.15–1.22`, `MaxDD 15%–25%`, `MaxUW ~198d`, แพ้ติดได้ถึง `5` เดือน — ส่วน `TP1 Ratio 0%` (`C2`) พักไว้หลัง Stage 1 ผ่าน `30–50` ไม้ และ `M2_BTC` (`C3`) ตัดทิ้งถาวร *(ไม่ใช้ `Risk >= 2.5%` และห้ามแตะ `5%–10%` เด็ดขาด)*
- **กฎแยกกระเป๋า:** หากอยากเทรดมือซิ่ง `20x`–`50x` ให้แยกบัญชีต่างหาก ห้ามกดแทรกในบัญชีที่บอทรันอยู่

### ผล Stress Test ข้ามรอบ `1Y → 2Y → 3Y → 4Y → 5Y` (`2022–2026`, `fapi` Futures จริง — รายละเอียดเต็มดู [EXP-008 ใน EXPERIMENTS.md](EXPERIMENTS.md))

| ช่วง (`$100`, `ETH,SOL,BNB`, `Risk 1.0%`) | `Trades` | `End($)` | `Net($)` | `PF` | `MaxDD%` | `LStr` | `Floor $80?` | Spot Vision (`Net$`) |
|---|---:|---:|---:|---:|---:|---:|:---:|---:|
| **`1Y`** (`2026`) | `128` | `$135.97` | `+$35.97` | `1.40` | `9.34%` | `8` | ไม่ชน | `+$54.02` |
| **`2Y`** (`2025–2026`) | `317` | `$116.35` | `+$16.35` | `1.08` | `22.96%` | `10` | ไม่ชน | `+$42.36` |
| **`3Y`** (`2024–2026`) | `492` | `$111.45` | `+$11.45` | `1.04` | `33.96%` | `10` | ไม่ชน | `+$33.44` |
| **`4Y`** (`2023–2026`) | `424` | `$79.80` | `-$20.20` | `0.92` | `29.13%` | `10` | **ชน** | `-$20.27` |
| **`5Y`** (`2022–2026`) | `511` | `$79.32` | `-$20.68` | `0.93` | `29.21%` | `10` | **ชน** | `-$20.11` |

> [!WARNING]
> **ข้อค้นพบสำคัญจากงานวิจัย `EXP-008`–`EXP-023` & ใบรับรอง `AUDIT-002` (เก็บผลถาวรครบใน [lab/results/](lab/README.md) & [CARBON_AUDIT_LOG.md](CARBON_AUDIT_LOG.md)):**
> - **คริปโต 5 ปี (`2022–2026`, `fapi`):** ผลสวยของ `ETH,SOL,BNB` มาจากปี `2026` ปีเดียว (`4Y/5Y` ชน Floor ทุกความเสี่ยง!) แต่ **`U8_NoADA_K2 + M5a` (`Donchian ADX>=22` + `PortCD 24h`)** ทำกำไร **`5/5` ปีบวก** และ **`U7_USDC R1.5%`** ผ่าน `EXACT_MATCH` บน Production `WalkForwardBacktester` ครบ 4/4 ชุด (`EXP-023`: `5Y +$216.36 / +$647.94`, `2.63Y Real USDC +$156.66 / +$470.95`)
> - **ตัดทิ้งถาวร (ไม่คุ้ม — `EXP-010/011/014/019/020/021` & `AUDIT-002`):** `PAXGUSDT`, Per-Symbol / Post-SL Cooldown, Macro Blackout, `2-Slot FREE`, ใส่ `BTC` ใน Stage 2 `$300`, Anti-DD Risk Throttles ทั้ง 6 แบบ, Crowded Funding Filter, `BTC DirAlign`, **`M2_BTC_NoDeadChop` (`AUDIT-002` Rejected)**, สูตรจัดอันดับอื่น (Live `|Spread|×ADX` ชนะ `~2x`), และการบล็อก Session
> - **คำตัดสิน `AUDIT-002` (`2027-01-02`):** อนุมัติ **`U7_USDC R1.5%`** (`Floor $70/$210`, `DAILY_LOSS_LIMIT_PCT=0.045`), พัก **`TP1 Ratio 0%`** (`C2` คง `45%` ไว้ก่อน), อุดช่องโหว่โค้ด **`BUG-018a..e`** (`ensure_single_asset_mode` + `-4168` fail-closed, `FUNDING_FEE` reconcile, `STATS_EPOCH_UTC`, `_FALLBACK_META_USDC`, `90s` restart pad) + **`56/56 pytest`** + Live Mainnet/Demo `USDC` Smoke Test ผ่าน 100%
> - **`TradFi` (`EXP-012`, `2026` `7–12 เดือน`):** `G1_NoSatSun` ชนะชัดเจน, สหสัมพันธ์รายเดือนกับคริปโตต่ำมาก (**`corr = +0.145`**), ตัวเด่นคือ **`XAG (+$15.62)` / `NVDA (+$18.41)` / `CL (+$14.46 G2)`** — *ยังเป็น Watchlist รอประวัติ `>= 18 เดือน` (`EXP-024`)*
> - **สถานะ Stage 0 Demo (`hbot-sg-01`):** รันสด 24/7 ด้วย **`U8_NoADA + Top-2 + M5a`** (`Risk 1.0%`, `AI_MODE=RULE_ONLY`, `STATIC`) พร้อมรับโค้ดอัปเกรด `BUG-018a..d` อัตโนมัติผ่าน Auto-Deploy 5 นาที เพื่อเก็บ **`8–10` ไม้จริง (`EXP-013`)** และตรวจ `userTrades + FUNDING_FEE` ก่อนทำ **`AUDIT-003`** ขึ้น Stage 1!

---

## 3. แผนปล่อยทุน 3 ขั้น & ชุดค่า `.env` พร้อมใช้ (3-Stage Deployment & `.env` Presets)

| ตัวแปร `.env` | **Stage 0: Demo (`0฿`, รันอยู่ตอนนี้)** | **Stage 1: Pilot (`$100` ≈ 3,400฿)** | **Stage 2: เต็มงบ (`$300` = 10,000฿)** |
|---|---|---|---|
| `EXCHANGE_VENUE` | `binance` | `binance` | `binance` |
| `EXCHANGE_MODE` | `testnet` | `mainnet` | `mainnet` |
| `BINANCE_TESTNET_URL` | `https://demo-fapi.binance.com` | *(ไม่ถูกใช้ใน mainnet)* | *(ไม่ถูกใช้ใน mainnet)* |
| `BINANCE_QUOTE_ASSET` | `USDT` | **`USDC`** *(Single-Asset Mode + โอน `USDC`)* | **`USDC`** *(Single-Asset Mode + โอน `USDC`)* |
| `SYMBOLS` | **`ETH,SOL,BNB,AVAX,LINK,DOGE,XRP,DOT`** (`U8_NoADA`) | **`ETH,SOL,BNB,AVAX,LINK,DOGE,XRP`** (`U7_USDC`, ตัด `DOT`) | **`ETH,SOL,BNB,AVAX,LINK,DOGE,XRP`** (`U7_USDC` — **ไม่ใส่ `BTC`** ตาม `EXP-014`!) |
| `TOP_K_SYMBOLS` / `MACRO_MIN_ADX_1D` / `MACRO_MIN_SPREAD_1D` / `MACRO_REQUIRE_1D_SLOPE` | **`2` / `20.0` / `0.010` / `true`** | **`2` / `20.0` / `0.010` / `true`** | **`2` / `20.0` / `0.010` / `true`** |
| `DONCHIAN_MIN_ADX_4H` | **`22.0`** (`M5a`) | **`22.0`** (`M5a`) | **`22.0`** (`M5a`) |
| `ADAPTIVE_MODE` | **`STATIC`** | **`STATIC`** | **`STATIC`** |
| `AI_MODE` | **`RULE_ONLY`** | **`RULE_ONLY`** | **`RULE_ONLY`** |
| `TIMEFRAME` | `1h` | `1h` | `1h` |
| `INITIAL_CAPITAL` | `100.0` | `100.0` | **`300.0`** |
| `RISK_PER_TRADE_PCT` | `0.01` (`$1`/ไม้) | **`0.015`** (`$1.50`/ไม้, ไม่ชน clamp `risk.py`) | **`0.015`** (`$4.50`/ไม้, ไม่ชน clamp `risk.py`) |
| `LEVERAGE` | `5` (Isolated) | `5` (Isolated + Single-Asset Enforced) | `5` (Isolated + Single-Asset Enforced) |
| `MAX_NOTIONAL_USD` | `250.0` | `250.0` | **`750.0`** |
| `DAILY_LOSS_LIMIT_PCT` | `0.03` | **`0.045`** (`3x` Risk — ล็อกตาม `BUG-018e`) | **`0.045`** (`3x` Risk — `-$13.50`/วัน) |
| `EQUITY_FLOOR_USD` | `80.0` | **`70.0`** (`-30%`) | **`210.0`** (`-30%`) |
| `EQUITY_CAP_USD` | **`100.0`** *(จำลองทุน `$100` บน Demo `$5,000`)* | **`0.0`** *(ใช้ทุนจริง)* | **`0.0`** *(ใช้ทุนจริง)* |
| `MAX_OPEN_POSITIONS` | `1` | `1` | **`1`** *(คง `1-Slot` ตาม `EXP-014`!)* |
| `MAX_CONSEC_LOSSES` / `COOLDOWN_MINUTES` | **`3` / `1440` (`24 ชม.`)** | **`3` / `1440` (`24 ชม.`)** | **`3` / `1440` (`24 ชม.`)** |
| `TP1_CLOSE_RATIO` / `BE_FEE_BUFFER_PCT` / `RUNNER_TRAIL_ATR_MULT` | `0.45` / `0.0010` / `2.3` | **`0.45` / `0.0010` / `2.3`** *(คง `45%` ตาม `AUDIT-002`)* | **`0.45` / `0.0010` / `2.3`** |
| `BOT_INSTANCE` / `STATS_EPOCH_UTC` | `primary` / *(ว่าง)* | **`mainnet_s1` / `<UTC ISO ตอนเปิด Stage 1>`** | **`mainnet_s2` / `<UTC ISO ตอนเปิด Stage 2>`** |

**เกณฑ์สอบผ่านก่อนขยับขั้น:**
- **Stage 0 → Stage 1 (`$100 USDC`):** รัน **2–4 สัปดาห์ (`8–10` ไม้จริง — `EXP-013`)** `GTX >= 70%`, ไม่มีบั๊ก lifecycle, ยอด `userTrades + FUNDING_FEE` ใน Supabase ตรงกับ Binance Demo + 1-min live `USDC` order smoke check + **`AUDIT-003`**
- **Stage 1 → Stage 2 (`$300 USDC`):** เทรดจริงครบ **30–50 ไม้** โดย **`PF >= 1.25`** และ **`MaxDD < 10%`** (ห้ามเติมทุนเพิ่มถ้ายังไม่ผ่านเกณฑ์)

---

## 4. กลยุทธ์ที่ใช้งานจริง vs ของเก่า (Strategies Summary)

- **เปิดใช้งานจริง (Round 3 — `1h` Entry + `4h/1d` Macro Context CTA):**
  1. `h1_pullback_cta` (`bot/src/hbot/strategies/h1_pullback_cta.py`) — ย่อแตะ `EMA50` ในเทรนด์ `1d+4h` เข้าด้วย Post-Only **`GTX` Maker Limit**, `SL 1.8x ATR`, `TP1 1.8R` (`45%`), เลื่อนกันทุน `Entry ± 0.10%` แล้วรัน Chandelier Trail
  2. `h1_donchian_48` (`bot/src/hbot/strategies/h1_donchian_48.py`) — ทะลุกรอบ Donchian 48 ชม. พร้อมโวลุ่ม เข้าด้วย `MARKET`, `SL 2.2x ATR`, `TP1 1.8R` (`45%`), เลื่อนกันทุน `Entry ± 0.10%` + Chandelier Trail
- **เก็บไว้อ้างอิงเท่านั้น (ไม่ผ่าน Backtest — ดู `BUG_LOG.md`):**
  - Round 1 (`5m/15m`): `vwap_pullback`, `micro_breakout`, `liquidity_sweep`
  - Round 2 (`15m+1h/4h`): `htf_deep_pullback`, `htf_donchian_runner`

---

## 5. สูตรเลือกโมเดล Antigravity & ระบบกันลืม

| สัดส่วนการใช้งาน | โมเดลที่แนะนำ | งานที่เหมาะ | ข้อดี / ข้อควรระวัง |
|---|---|---|---|
| **80% (ใช้งานประจำ)** | **`Orchestrator (Neon)`** หรือ **`Gemini Neon (High)`** *(ปรับ **`Extra`** เมื่อวิเคราะห์เชิงลึก)* | วิเคราะห์ Backtest, ดูสถิติ, ปรับจูนพารามิเตอร์, แก้บั๊กทั่วไป, คุยถาม-ตอบทุกวัน | มั่ว/หลอนตัวเลขต่ำที่สุด (lowest fabrication rate), เร็วกว่า, **ประหยัดโควตากว่า Carbon ~32%** |
| **20% (ตรวจเข้มก่อนลงเงินจริง)** | **`Gemini Carbon (High)`** | Audit ลอจิกและความปลอดภัยก่อนขยับขั้น **Stage 1 (`$100`) / Stage 2 (`$300`)**, หาบั๊กซ่อนข้ามหลายไฟล์ (`adapters/`, `runner.py`, `risk.py`) | ขุดละเอียดกว่าและตรวจ Edge Case ได้ลึก แต่กินโควตาและช้ากว่า |

**ระบบกันลืม 2 ชั้นที่เปิดใช้งานแล้ว:**
1. **[AGENTS.md](AGENTS.md) (Auto-Load ทุกแชตใหม่):** Antigravity จะอ่านไฟล์นี้ให้อัตโนมัติทุกครั้งที่เปิดแชตในโปรเจกต์ `hbot-futures-trader` (Cloud / Mobile / App / CLI) เพื่อยึดสไตล์การคุย `พี่/ผม`, เกณฑ์ Stage Gate, สูตรเลือก **Neon vs Carbon**, และ **เตือนให้สลับไปใช้ `Gemini Carbon (High)` อัตโนมัติ** ก่อนเปิดเงินจริงหรือแก้โค้ดระบบส่งออเดอร์/ความเสี่ยง
2. **[PROJECT_NOTES.md](PROJECT_NOTES.md) (สมุดจดหลักฉบับนี้):** รวมสถานะสด, ชุดค่า `.env`, ตัวเลือกเพิ่มจำนวนไม้ และ Checklist ตรวจก่อนขยับขั้น

---

## 6. คำสั่งดูแลเซิร์ฟเวอร์ด่วน (Ops Cheat Sheet on `hbot-sg-01`)

```bash
# ดู Log สดของบอท
sudo docker logs -f --tail 50 hyperliquid-hbot

# ตรวจความพร้อม 5/5 (ไม่พิมพ์ Secret)
sudo docker exec hyperliquid-hbot python scripts/check_setup.py

# ดูประวัติ Auto-Deploy จาก GitHub Cron
tail -n 30 /home/tanapol/hbot_auto_update.log

# รีสตาร์ตหลังแก้ bot/.env ด้วยมือ
cd /home/tanapol/hbot-futures-trader/bot && sudo docker compose up -d

# Rollback ไฟล์ .env กลับค่าก่อนหน้า (กรณีฉุกเฉิน)
cp /home/tanapol/hbot-futures-trader/bot/.env.bak /home/tanapol/hbot-futures-trader/bot/.env
cd /home/tanapol/hbot-futures-trader/bot && sudo docker compose up -d
```

**ข้อควรจำเรื่อง Auto-Deploy:** แก้โค้ดใต้ `bot/src/`, `bot/scripts/`, `pyproject.toml`, `Dockerfile`, `docker-compose.yml` แล้ว `git push origin main` → VM อัปเดตเองใน 5 นาที | แก้เฉพาะ `.md` → ดึงไฟล์อย่างเดียว **ไม่รีสตาร์ตบอท** | แก้ `bot/.env` → ทำบน VM โดยตรงเท่านั้น

---

## 7. Checklist รวม (เสร็จแล้ว vs งานถัดไป)

### เสร็จสมบูรณ์แล้ว
- [x] ตั้งค่า Supabase Free Org (`hbot-futures-testnet`, Singapore, 11 ตาราง + RLS + Realtime) และ Seed owner UID
- [x] Deploy Web Dashboard (`https://hbot-dashboard.pages.dev/`) และ Cloudflare Worker (`https://hbot-control-worker.aontopspeed.workers.dev`, Watchdog Cron + Telegram Webhook)
- [x] เชื่อม Telegram Bot (`@aon_hbot_2027_bot`) และ Gemini AI (`gemini-3.5-flash-lite` → fallback `gemini-3.8-flash`)
- [x] เปิด GCP Singapore VM `hbot-sg-01` (`35.198.212.16`, `e2-micro`, 1 GB swapfile, เครดิตฟรี + Budget Alert `฿500/เดือน`)
- [x] ผูก GitHub Read-Only Deploy Key (`hbot-sg-01-readonly`) + Auto-Deploy Cron ทุก 5 นาที
- [x] จัดทำแผนผังระบบ [SYSTEM_FLOW.md](SYSTEM_FLOW.md) และตรวจแก้ลอจิกรอบที่ 1 (`BUG-009`..`BUG-014`) + รอบที่ 2 (`BUG-015` circular import)
- [x] พัฒนา `BinanceFuturesPublicData` ([binance_data.py](bot/src/hbot/data/binance_data.py)) + `BinanceFuturesAdapter` ([binance.py](bot/src/hbot/adapters/binance.py)) + Live Sync Loop ใน [runner.py](bot/src/hbot/runner.py) (`GTX`, `/fapi/v1/algoOrder` `STOP_MARKET`, `reduceOnly` TP1/TP2, `-2021` safety guard, `userTrades` reconcile, tick/minNotional guards)
- [x] อัปเดต Testnet endpoint ให้ตรงกับ Unified Demo Trading ใหม่ (`https://demo-fapi.binance.com`)
- [x] รัน Unit Tests ผ่านครบ **`56/56 passed`** *(ขยายจาก `42` → `52` → **`56/56 passed`** หลังเพิ่ม 4 regression tests สำหรับ `BUG-018a..d` ใน [test_binance_adapter.py](bot/tests/test_binance_adapter.py))*
- [x] สร้างคีย์ Binance Demo (`hbot-demo`), ผูกเข้า `bot/.env` บน `hbot-sg-01` อย่างปลอดภัย (ลบไฟล์ชั่วคราวแล้ว), ซิงก์ Supabase `bot_config` (`testnet`, `STATIC`), สตาร์ตบอท **Stage 0 Live Demo 24/7** สำเร็จ (`check_setup.py` **`5/5 [OK]`**, ยอด **`$5,000.00` USDT**)
- [x] รัน Live Binance Demo Smoke Test ([smoke_test_binance_demo.py](bot/scripts/smoke_test_binance_demo.py)) ผ่านครบทุกขั้นตอน (`GTX`, `MARKET` + `/fapi/v1/algoOrder` `STOP_MARKET` + `reduceOnly` TP1/TP2, `move_stop_loss` และ `userTrades` PnL/Fee reconcile)
- [x] เพิ่ม `EQUITY_CAP_USD=100.0` (Virtual Sub-Account) ให้บอทเทรด/คำนวณ `1%` Risk, `-3%` Daily Loss, `-20%` Floor และกราฟ Dashboard ตรงกับพอร์ต `$100` แบบ 1:1 บน Binance Demo `$5,000` (เพราะ `demo.binance.com` ไม่มีปุ่ม `Transfer`)
- [x] Deploy Cloudflare Pages Dashboard เวอร์ชันล่าสุด (`https://hbot-dashboard.pages.dev/`, `HBot Futures Terminal ($100 Pilot)`, ปรับป้าย Round 3 `TP1 45%` / `TP2 55%` / `BE+0.10%` / `Trail`)
- [x] รัน Supabase SQL Migration [20270101000200_add_binance_venue.sql](supabase/migrations/20270101000200_add_binance_venue.sql), ซิงก์ `bot_config` / `bot_heartbeat` (`exchange_venue='binance'`, `symbols=['ETH','SOL']`), และล้าง snapshot `$5,000` เก่าออกแล้ว
- [x] สร้างไฟล์กฎอัตโนมัติ [AGENTS.md](AGENTS.md) (Auto-Load ทุกแชตใหม่) + บันทึกสูตรเลือกโมเดล **Neon vs Carbon** และระบบแจ้งเตือนทำ Audit ก่อนลงเงินจริง
- [x] ขยายคู่เทรด Stage 0 (Demo) เป็น `SYMBOLS=ETH,SOL,BNB` (ตัวเลือก 1, คง `ADX 22` เดิม) บน `hbot-sg-01` และซิงก์ Supabase `bot_config.symbols` แล้ว (`ENV/DB=['ETH','SOL','BNB']`, รอบแรก `Cycle clean` ครบ 3 เหรียญ)
- [x] สร้าง [weekly_macro_brief.py](bot/scripts/weekly_macro_brief.py) + ผูก Cron ส่งสรุปข่าวตลาดโลก & พอร์ตรายสัปดาห์เข้า Telegram `@aon_hbot_2027_bot` ทุกวันจันทร์ `08:00 น.` เวลาไทย (`0 1 * * 1` UTC) บน `hbot-sg-01` *(ยิงทดสอบสดสำเร็จแล้ว: `Telegram sent: True`, `headlines=12`, `source=GEMINI`, `check_setup.py 5/5 [OK]`)*

- [x] อัปเกรดโค้ดและ Stage 0 Demo เป็น **`U8_NoADA` (`ETH,SOL,BNB,AVAX,LINK,DOGE,XRP,DOT`) + `TOP_K_SYMBOLS=2` + `1d Macro Gate` + `M5a` (`Donchian ADX>=22` + `COOLDOWN_MINUTES=1440`)** พร้อมผ่าน **`AUDIT-001`** (`BUG-016`, `BUG-017a..f`) และ **`AUDIT-002`** (`2027-01-02`: อนุมัติ `U7_USDC R1.5%` Stage 1/2, พัก `TP1 Ratio 0%`, ตัด `M2_BTC`, ปิดช่องโหว่ **`BUG-018a..e`**, ผ่าน **`56/56 pytest`**, และยืนยัน **`EXP-023` Production Engine `4/4 EXACT_MATCH`** + Live Mainnet/Demo `U7_USDC` Smoke Test ผ่าน 100%)

### ขั้นตอนถัดไปที่รอทำ
- [ ] เฝ้าสังเกต **Stage 0 (Binance Demo — `U8_NoADA + Top-2 + M5a`)** `2–4` สัปดาห์ *(เป้าขั้นต่ำ **`8–10` ไม้จริง — `EXP-013`**)* — ตรวจอัตราแมตช์ `GTX >= 70%`, lifecycle (`GTX` → `STOP_MARKET` → `TP1` → BE `+0.10%` → Chandelier Trail), และยอด `userTrades` + `FUNDING_FEE` ตรงกับ Binance Demo `100%`
- [x] ทดสอบ **Macro Calendar Blackout + Per-Symbol Cooldown + Multi-Slot + Exit Plateau + Real `USDC` Klines + 5Y Real Funding + Black-Swan Forensic + Production `USDC` Parity (`EXP-011`–`EXP-023`)** และผ่าน **`AUDIT-002`** เรียบร้อยแล้ว *(ไม่ต้องรัน backtest จูนสูตรเพิ่มแล้ว — กัน Data Snooping)*
- [ ] **Stage 1 (`$100 USDC` เงินจริงบน `binance.bh`):** หลังผ่าน `EXP-013` (`8–10` ไม้ Demo) + 1-min live `USDC` order smoke check → **สลับเป็น `Gemini Carbon (High)` ทำ `AUDIT-003` (Final Cutover Go/No-Go)** → โอน `$100 USDC` (Single-Asset Mode), สร้าง API Key สิทธิ์ `Enable Futures` เท่านั้น (**ห้ามเปิด Withdraw**, IP Whitelist `35.198.212.16`), สลับ `.env` เป็นพิมพ์เขียว Stage 1 (`EXCHANGE_MODE=mainnet`, `BINANCE_QUOTE_ASSET=USDC`, `SYMBOLS=ETH,SOL,BNB,AVAX,LINK,DOGE,XRP`, `RISK_PER_TRADE_PCT=0.015`, `DAILY_LOSS_LIMIT_PCT=0.045`, `EQUITY_FLOOR_USD=70.0`, `EQUITY_CAP_USD=0.0`, `BOT_INSTANCE=mainnet_s1`, `STATS_EPOCH_UTC=<UTC ISO>`)
- [ ] **Stage 2 (`$300 USDC` เต็มงบ 10,000฿):** **สลับเป็น `Gemini Carbon (High)` ทำ Audit อีกรอบก่อนเติมทุน** → **คง `U7_USDC` + `MAX_OPEN_POSITIONS=1` (ห้ามใส่ `BTC` ตาม `EXP-014`!)**, `INITIAL_CAPITAL=300.0`, `MAX_NOTIONAL_USD=750.0`, `RISK_PER_TRADE_PCT=0.015`, `DAILY_LOSS_LIMIT_PCT=0.045`, `EQUITY_FLOOR_USD=210.0`, `BOT_INSTANCE=mainnet_s2`, `STATS_EPOCH_UTC=<UTC ISO>` เฉพาะเมื่อ Stage 1 ผ่าน `PF >= 1.25` และ `MaxDD < 10%` (`30–50` ไม้)
