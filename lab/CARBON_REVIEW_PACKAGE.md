# Carbon Investment Committee & Pre-Stage-1 Review Package (`AUDIT-002` Brief)

> **วัตถุประสงค์:** แฟ้มสรุปรวมหลักฐานเชิงประจักษ์ทั้งหมดจาก Quant Research Lab (**`EXP-001`–`EXP-022`**, ข้อมูล Binance Futures จริง `5` ปี `2022–2026` + กราฟ `USDC-M` จริง `2.63` ปี + Funding จริง `44,043` รอบ + Black-Swan Crisis Forensic) เพื่อให้ **`Gemini Carbon (High)`** ทำ **Independent Adversarial Review (`AUDIT-002`)** จับผิดหา Selection Bias, Multiple-Testing Bias, Edge Cases และความเสี่ยงฝั่งโค้ด **ก่อนแก้โค้ดแม้แต่บรรทัดเดียวหรือขยับขึ้น Stage 1 (`\$100` เงินจริง)**
>
> **สถานะระบบสดปัจจุบัน (`hbot-sg-01`):** Stage 0 Binance Demo (`0฿`), `U8_NoADA + Top-2 + 1d Macro Gate + M5a`, `STATIC`, `RULE_ONLY`, `EQUITY_CAP_USD=100.0`, `Risk 1.0%`, `52/52 pytest`, ผ่าน `AUDIT-001` (`CARBON_AUDIT_LOG.md`) — โค้ดใต้ `bot/` **ไม่ถูกแตะเลย** ระหว่างงานวิจัย `EXP-014`–`EXP-022`

---

## 1. สิ่งที่พิสูจน์แล้วว่า "แข็งแรง" (Core Architecture — LOCKED)

ทุกการทดสอบใต้ `EXP-011`–`EXP-021` ผ่าน **`PARITY CHECK: EXACT_MATCH`** กับ Production `WalkForwardBacktester` (`608` ไม้, `+$71.40`, `PF 1.16`, `MaxDD 13.72%`, `5/5` ปีบวก):

| องค์ประกอบ | ค่าที่ล็อกไว้ | หลักฐานยืนยัน (`lab/results/*.json`) |
|---|---|---|
| **Strategy Mix** | **`Combined`** (`h1_pullback_cta` + `h1_donchian_48`) + `M5a` (`Donchian ADX>=22`, `PortCD 24h`) | **`EXP-010`, `EXP-011`, `EXP-015`**: `Combined` (`+$71.40 / +$229.67 / +$275.46`) ชนะ `PullbackOnly` (`+$36.7 / +$55.4 / +$94.5`) `2x–4x` และ `LONG`/`SHORT` ทำกำไรทั้ง 2 ขา |
| **Slots & Capital Scaling** | **`MAX_OPEN_POSITIONS = 1`** (`1-Slot`) + **ห้ามใส่ `BTC` ใน Stage 2 `$300`** | **`EXP-014`**: `1-Slot` ชนะ `2-Slot FREE` (`27–49` same-bar double SL); ที่ `$300` ชุด `U8_NoADA` (`+$275.46, 5/5 yrs`) ชนะ `+BTC` (`+$132.27, HIT Floor`) กว่า `2x` |
| **Top-2 Ranking & Macro Gate** | `trend_strength_1d = \|Spread\| × ADX` + `1d ADX>=20, Spread>=1%, Slope Aligned` | **`EXP-021`**: `\|Spread\| × ADX` ชนะสูตรอื่น (`ADX` เดี่ยว, `Spread` เดี่ยว, `Spread/Vol`, `VolAdj Mom14d`) กว่า `2x` ทั้งบน `U8` และ `U7_USDC` |
| **Exit Plateau (Locked)** | `Chandelier Trail = 2.3x ATR`, `Time Stop = 0h` (ปิด), `BE +0.10%` | **`EXP-015`**: `2.3x ATR` และ `TS=0h` ชนะทุกค่าข้างเคียงข้าม `U8 R1.0/2.0` และ `U6` (ไม่ Overfit) |
| **Risk Sizing & Execution** | **Flat Risk** (ห้ามลดไซส์กลาง DD!), **รัน 24/7**, `SymSL Cooldown = 0h`, `Hard Cap <= 2.0%` | **`EXP-016`**, **`EXP-019`**, **`EXP-021`**: รอดทุก Friction Shock (แม้ Slip `8 bps` หรือ `NoBNB+3bps+Pen0.05%`); ทุก Session (`Asia/EU/US/LateUS`) บวกหมด (`PF 1.07–1.36`); Flat Risk ชนะ Throttle ทุกแบบ |
| **Real Funding Cushion** | สมมติฐาน `-1.0 bps/8h` แพงกว่าความจริง **`2x`** | **`EXP-020`** (`44,043` รอบจริง `2022–2026`): Funding จริงลดลงครึ่งหนึ่ง (`U7_USDC R1.5%`: `+$216.36 → +$232.76, PF 1.26`; `$300`: `+$647.94 → +$694.61`) |
| **Crisis Alpha & Flash-Gap Survival** | ทำเงินในวิกฤตเทรนด์ & รอด Flash-Gap `50%` บน `U7_USDC` | **`EXP-022`**: `LUNA +21.9%–24.6%`, `YenCrash +4.3%–4.6%`, `Q1-25 +20.9%–22.3%`, `FTX -9.7%` คุมได้; `Roll12M` บวก **`91.8%` (`R45`) / `98.0%` (`R00`)**; รอด `FlashGap 50%` ทุกชุด (ขณะที่ `U8_USDT` ชน Floor!) แต่ต้องทน `MaxUW 198–389d` และแพ้ติด `5` เดือนได้ |

---

## 2. แคนดิเดตอัปเกรด 3 รายการ — ส่งให้ **`Gemini Carbon (High)`** วิจารณ์ & ชี้ขาด (`AUDIT-002`)

| # | แคนดิเดตอัปเกรด | ผลลัพธ์เชิงประจักษ์ | จุดเสี่ยง / คำถามที่ต้องการให้ Carbon ถล่มจับผิด! |
|---|---|---|---|
| **C1** | **สลับไป `U7_USDC` (`ETH,SOL,BNB,AVAX,LINK,DOGE,XRP`) + `Risk 1.5%` (`Floor $70`) ใน Stage 1** (`EXP-016`, `EXP-017`, `EXP-020`) | • **5Y `fapi` (Flat Fund):** `+$216.36 (PF 1.24, DD 19.6%)` vs `U8_USDT R2.0%` (`+$229.67, DD 29.0%`)<br>• **5Y Real Signed Funding:** **`+$232.76 (PF 1.26, DD 19.2%)`**<br>• **2.63Y กราฟ `USDC` จริง `100%` + LiveSlip:** **`+$152.21 (PF 1.31, DD 14.7%, LStr 7)`** (ตัดโปร `0%` Maker ยังได้ `+$140.38`)<br>• **Orderbook สด:** Depth `±5 bps` `$729–$29,773` (เกิน `$250` ถึง `3x–120x`)<br>• **ไม่ต้องปลดเพดาน `0.015` ใน `risk.py`!** | 1. การที่ Binance ไม่มี `DOTUSDC` ทำให้เราตัด `DOT` (ซึ่งขาดทุนบน `USDT`) ออกโดยปริยาย — Carbon มองว่ามี **Selection Bias** แค่ไหน? *(Note: Apples-to-Apples `U7_USDC` ยังชนะ `U7_USDT` ถึง `+$91` บน `$100 R1.5%`!)*<br>2. ตรวจโค้ด [binance.py](file:///Users/tanapol/Desktop/เทรดหุ้น/bot/src/hbot/adapters/binance.py) ครบทุกจุดสำหรับ `BINANCE_QUOTE_ASSET=USDC` (`Single-Asset Mode`, `ISOLATED 5x`, `get_equity`, `reconcile_position_fills`, `commissionAsset`)<br>3. `LINKUSDC` Depth `±5bps = $729` พอสำหรับ Stage 1 (`$250`) แต่พอสำหรับ Stage 2 (`$750`) ตอน Flash Crash ไหม? |
| **C2** | **เปลี่ยนจุดออกเป็น `TP1 Ratio 0%` (`BE + 100% Trail` ที่ `1.8R` ไม่แบ่งขาย `45%`)** (`EXP-015`, `EXP-018`) | • ชนะ `Ratio 45%` ครบ **`15/15` ชุด** (`U8/U7_USDC/U6/U12/REAL_USDC`)<br>• ชนะแม้ตัด **Top-5 ไม้ฟลุก (`Ex-Top-5`)** และชนะในปีฝืด **`2023/2025`**<br>• `U7_USDC $100 R1.5%`: `5Y +$265.74 (PF 1.27)` / `2.63Y Real USDC +$199.02 (PF 1.38)`<br>• Round-Trip `<0.5R` แค่ `6–9` ไม้ใน 5 ปี; ตัดออเดอร์ `TP1 reduceOnly` ลดความซับซ้อน! | 1. `MC P95 DD` เพิ่ม `+1.0%–2.4%` (`30.3% → 31.7%`) และโอกาสชน Floor `$70` ในปีไซด์เวย์เพิ่ม `9.9% → 12.5%` — คุ้มกับกำไรที่เพิ่มขึ้นไหม?<br>2. **บั๊กสำคัญในโค้ดปัจจุบัน:** [binance.py](file:///Users/tanapol/Desktop/เทรดหุ้น/bot/src/hbot/adapters/binance.py#L180-L185) คืน `(qty_total, 0.0)` เมื่อ `qty_tp1 <= 0` (= ปิดหมด `100%` ที่ TP1!) ถ้าจะใช้ต้องแก้ `binance.py` + `runner.py` (ตรวจ BE trigger ใน live loop แทนการรอ `TP1` fill!) — เสี่ยง Race Condition ตอนเปลี่ยนลอจิก `runner.py` แค่ไหน? |
| **C3** | **`M2_BTC_NoDeadChop` (บล็อกเข้า Altcoin เมื่อ `BTC adx14_1d < 15`)** (`EXP-021`) | • `U8 R1.0%`: `+$71.40 → +$78.93` (`PF 1.16→1.18`, `DD 13.7→13.3%`, ลดแค่ `24` ไม้)<br>• `U7_USDC R1.5%`: `+$216.36 → +$244.43` (`PF 1.24→1.27`, `DD 19.6→19.4%`) | 1. **KISS vs Complexity:** การเพิ่ม `BTC` read-only data fetch เข้า `runner.py` เพื่อกันแค่ `~24` ไม้ใน 5 ปี คุ้มกับความเสี่ยง Multiple-Testing / Code Complexity หรือควร **REJECT** ไว้ก่อน? |

---

## 3. สุสานไอเดียที่พิสูจน์แล้วว่า "แพ้ / ไม่คุ้ม" (Graveyard — ห้ามเสียเวลากลับไปลองซ้ำ!)

1. **Short-TF Scalp (`5m/15m`) & Intraday (`15m+1h/4h`)** (`EXP-001`, `EXP-002`) — ค่า Fee และ Noise กินหมด
2. **`ADAPTIVE` Bandit Mode** (`EXP-004`) — แพ้ `STATIC` ขาดหลังแก้ look-ahead (`BUG-011`)
3. **Adaptive Entry Gears 10 แบบ (`EMA21`, `Early 4h`, `Trail 2.8x`)** (`EXP-007`) — แพ้ Baseline ทุกตัว
4. **3 เหรียญเดิม (`ETH,SOL,BNB`) ระยะยาว** (`EXP-008`) — ชน Floor `-20%` ใน 4Y/5Y
5. **`PAXGUSDT` ทองคำ** (`EXP-010`) — 5Y ติดลบ `-$22.92` (`PF 0.73`)
6. **Per-Symbol Cooldown (`24h/48h`) & Post-SL Cooldown (`4h/8h/12h`)** (`EXP-011`, `EXP-021`) — แย่ลงทุกช่วง DD พุ่ง
7. **Macro Calendar Blackout (`FOMC/CPI/NFP` ทางการ `2022–2026`)** (`EXP-011`) — ลดกำไร/เป็น noise
8. **`2-Slot FREE` Multi-Position** (`EXP-014`) — `96%–98%` เปิดทิศเดียวกัน เกิด `same-bar double SL` `27–49` ครั้ง แพ้ `1-Slot` ขาด
9. **ใส่ `BTC` กลับเข้า Stage 2 `$300`** (`EXP-014`) — `BTC` ขาดทุนเองและแย่งสล็อต `SOL/DOGE` จนชน Floor (`+$132.3` vs `+$275.5`)
10. **ตัด `h1_donchian_48` ทิ้ง / เทรดขาเดียว (`LongOnly`/`ShortOnly`) / `TimeStop 48–72h` / `Trail != 2.3x`** (`EXP-015`) — ทำลาย Scheduling Synergy
11. **`Risk >= 2.5%` (และ `5%–10%`)** (`EXP-006`, `EXP-016`) — `2.5%` ได้ `P95 DD 45.4%–54.5%` แต่ Median เพิ่มแค่ `+$2.41`
12. **Anti-DD Risk Throttles & Vol Targeting ทั้ง 6 แบบ** (`EXP-019`) — ติด "Recovery Trap" ทำลาย `Ret/DD`
13. **Crowded-Trade Funding Filter (`1.5–8 bps`)** (`EXP-020`) — `1.5–3 bps` ลดกำไร, `5 bps` `n=11` เล็กเกิน
14. **สูตรจัดอันดับ `Top-2` อื่นๆ, `BTC DirAlign`, `BTC PanicHalf`, การบล็อกชั่วโมง Session** (`EXP-021`) — แพ้สูตร Live ทุกตัว

---

## 4. คลังไฟล์หลักฐานดิบทั้งหมดสำหรับ Carbon ตรวจสอบ (`lab/results/`)

- `lab/results/exp009_summary.json` — ขยายจักรวาล `3→6→12` + `Top-K` + `1d` Anti-Chop
- `lab/results/exp010_summary.json` — Leave-One-Out (`U8_NoADA`), 48-Cell Grid, `LStr=17` Forensic (`M5a`), `PAXG`
- `lab/results/exp011_summary.json` — `U8_NoADA_K2 + M5a` (`5/5` yrs), Per-Symbol CD, Official `FOMC/CPI/NFP` Blackout
- `lab/results/exp012_tradfi_summary.json` — Binance `TradFi` Perpetuals (Watchlist รอประวัติ `>= 18m`)
- `lab/results/exp014_multislot_summary.json` — `1-Slot` vs `2-Slot` & Stage 2 `$300` (`U8_NoADA` vs `+BTC`)
- `lab/results/exp015_summary.json` — Strategy/Side Anatomy, Exit Parameter Plateau, Integer-Lot Split
- `lab/results/exp016_summary.json` — 5,000-Run Monte Carlo (`R1.0–2.5%`), Friction Shocks, `USDC-M` vs `USDT-M`
- `lab/results/exp017_usdc_real_summary.json` — Live Orderbook Depth, 167d Real Funding, **2.63Y REAL `USDC` Klines**
- `lab/results/exp018_exit_ratio0_summary.json` — `TP1 Ratio 0%` vs `45%` (`15` ชุด, Jackknife `Ex-Top-5`, MC 5,000, Friction)
- `lab/results/exp019_risk_throttle_summary.json` — `6` Anti-DD Risk Throttles vs `Flat Risk`
- `lab/results/exp020_real_funding_summary.json` — **44,043 Real 5Y 8h Funding Settlements** & Crowded Filter
- `lab/results/exp021_ranking_btc_hygiene_summary.json` — `6` Ranking Formulas, `BTC` Overlay, Post-SL CD, Session Anatomy
- `lab/results/exp022_blackswan_rolling_summary.json` — Black-Swan Crisis Forensic (`LUNA/FTX/2023 Chop/YenCrash/Q1-25`), Flash-Gap `25%/50%` SL Shock, Rolling `6M/12M` & `MaxUW`

---

## 5. คำสั่งพร้อมก๊อปส่งให้ **`Gemini Carbon (High)`** เมื่อพร้อมทำ `AUDIT-002`

> สลับโมเดลเป็น **`Gemini Carbon (High)`** แล้วส่งข้อความนี้ได้เลยครับ:
>
> ```text
> ช่วยทำ Independent Adversarial Review & Pre-Stage-1 Audit (AUDIT-002) จากแฟ้ม lab/CARBON_REVIEW_PACKAGE.md, EXPERIMENTS.md, CARBON_AUDIT_LOG.md, และไฟล์ JSON ใน lab/results/ (exp014..exp022) พร้อมตรวจโค้ดจริงใน bot/src/hbot/adapters/binance.py, bot/src/hbot/runner.py และ bot/src/hbot/risk.py (แบบ read-only ห้ามแก้โค้ดหรือแตะ .env ก่อนผมอนุมัติ)
>
> ขอให้ช่วยถล่มจับผิดอย่างตรงไปตรงมา 5 เรื่อง:
> 1. ประเมิน Multiple-Testing / Selection Bias ของภาพรวม EXP-008..EXP-022 ว่าสูตรไหนแข็งแรงจริง และสูตรไหนเสี่ยง Overfit
> 2. ชี้ขาดแคนดิเดตทั้ง 3 ข้อ (C1: U7_USDC R1.5% Floor $70, C2: TP1 Ratio 0% BE+100% Trail, C3: M2_BTC_NoDeadChop) — ควร "อนุมัติ / รอก่อน / ตัดทิ้ง" ตัวไหนบ้าง เพราะอะไร
> 3. ตรวจความพร้อมโค้ด binance.py / runner.py / risk.py สำหรับ Stage 1 ($100 เงินจริง) โดยเฉพาะกรณีใช้ USDC-M (Single-Asset Mode, ISOLATED 5x, balance/fee reconcile, LINKUSDC/AVAXUSDC liquidity risk ตอน Flash-Gap) และกรณีจะทำ TP1 Ratio 0%
> 4. สรุปพิมพ์เขียว Stage 1 ($100) และ Stage 2 ($300) สุดท้ายที่ปลอดภัยและคมที่สุด พร้อมเกณฑ์ผ่าน Stage 0 Demo (EXP-013)
> 5. บันทึกคำตัดสินลง CARBON_AUDIT_LOG.md เป็นรหัส AUDIT-002 (หลังผมเห็นชอบ)
> ```
