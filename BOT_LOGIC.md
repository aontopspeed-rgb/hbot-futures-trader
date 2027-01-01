# สรุปลอจิกการเทรดบอท HBot Futures (One-Page Bot Logic)

> **สถานะที่รันจริงตอนนี้ (Stage 0 — Binance Demo `testnet` @ `https://demo-fapi.binance.com`):**  
> `SYMBOLS=ETH,SOL,BNB,AVAX,LINK,DOGE,XRP,DOT` (`U8_NoADA`) | **`TOP_K_SYMBOLS=2`** + **`1d Macro Gate`** (`ADX_1d >= 20`, `|spread_1d| >= 1.0%`, `EMA50_1d slope` aligned) | **`M5a`** (`Donchian ADX >= 22`, `COOLDOWN_MINUTES=1440` = `24 ชม.`) | `TIMEFRAME=1h` (+ เทรนด์ `4h/1d`) | `ADAPTIVE_MODE=STATIC` | `AI_MODE=RULE_ONLY` *(สลับ `AI_HYBRID` ได้)* | `EQUITY_CAP_USD=100.0` | `RISK=1.0%` | `5x` Isolated  
> **เอกสารที่เกี่ยวข้อง:** [PROJECT_NOTES.md](PROJECT_NOTES.md) | [EXPERIMENTS.md](EXPERIMENTS.md) | [CARBON_AUDIT_LOG.md](CARBON_AUDIT_LOG.md) | [SYSTEM_FLOW.md](SYSTEM_FLOW.md) | [BUG_LOG.md](BUG_LOG.md) | [AGENTS.md](AGENTS.md)

---

## 1. คัดสภาวะตลาด (Regime Filter)

อ้างอิง: [indicators.py](bot/src/hbot/indicators.py) และ [registry.py](bot/src/hbot/strategies/registry.py) — คำนวณจากแท่งเทียนที่ **ปิดแล้วเท่านั้น** (Zero Look-Ahead)

- `spread_1d = (EMA20 - EMA50) / EMA50` (จากแท่ง `1d` ที่ปิดแล้ว)
- `spread_4h = (EMA21 - EMA50) / EMA50` (จากแท่ง `4h` ที่ปิดแล้ว)

| Regime | เงื่อนไข | การทำงาน |
|---|---|---|
| **`HIGH_RISK`** | `atr_pct_rank_4h >= 0.98` และ `atr_pct_4h >= 3.5%` | **งดเทรดทุกสูตร** |
| **`TRENDING_UP`** | `spread_1d >= +0.3%` และ `spread_4h >= +0.2%` | เปิดรับเฉพาะฝั่ง **`LONG`** |
| **`TRENDING_DOWN`** | `spread_1d <= -0.3%` และ `spread_4h <= -0.2%` | เปิดรับเฉพาะฝั่ง **`SHORT`** |
| **`RANGING`** | นอกเหนือเงื่อนไขด้านบน | **งดเทรดทุกสูตร** (กันตลาดไซด์เวย์) |

- **ตัวคัด `Top-2 Daily Trend Scanner` & `1d Macro Gate` (`EXP-009`–`EXP-011`, [registry.py](bot/src/hbot/strategies/registry.py)):**
  - รอให้ทุกเหรียญใน `U8_NoADA` (`ETH,SOL,BNB,AVAX,LINK,DOGE,XRP,DOT`) ปิดแท่ง `1h` **ตรงกันทุกตัว** (`_find_synchronized_closed_indices`)
  - กรองเฉพาะเหรียญที่ผ่าน `ADX14_1d >= 20.0`, `|spread_1d| >= 1.0%`, และ `EMA50_slope5d_1d` ชี้ทางเดียวกับ `spread_1d` / `Regime`
  - จัดอันดับด้วย `trend_strength_1d = |spread_1d| × ADX14_1d` (tie-break ตามลำดับรายชื่อใน `SYMBOLS`) แล้วคัดเข้าสแกนเฉพาะ **`Top-2`** ตัวนำเทรนด์
  - ในโหมด `RULE_ONLY` บอทคำนวณ `Regime` จากแท่งปิดแบบ Deterministic ทุกรอบ (**ไม่เรียก Gemini**) ให้ตรงกับ Backtest 100%

---

## 2. เงื่อนไขเข้าเทรด 2 กลยุทธ์ (กราฟ `1h`, ระยะ SL `0.8%–6.0%`)

ทั้ง 2 กลยุทธ์ต้องมีระยะ SL อยู่ในกรอบ **`0.8% <= SL% <= 6.0%`** ของราคาเข้า และผ่านตัวกรองเทรนด์ใหญ่เข้มขึ้น (`|spread_1d| > 0.5%`, `|spread_4h| > 0.3%`)

| หัวข้อ | สูตร 1: **`h1_pullback_cta`** (ย่อรับตามเทรนด์) | สูตร 2: **`h1_donchian_48`** (ทะลุกรอบ 48 ชม.) |
|---|---|---|
| ไฟล์โค้ด | [h1_pullback_cta.py](bot/src/hbot/strategies/h1_pullback_cta.py) | [h1_donchian_48.py](bot/src/hbot/strategies/h1_donchian_48.py) |
| ตัวกรองหลัก | **`ADX14 (4h) >= 22`** *(ไม่คลายลง `18`)* | **`ADX14 (4h) >= 22`** (`DONCHIAN_MIN_ADX_4H=22.0`) + **`vol_ratio >= 1.20`** (โวลุ่ม ≥ ค่าเฉลี่ย 24 ชม. +20%) |
| เงื่อนไข `LONG` | `spread_1d > +0.5%`, `spread_4h > +0.3%`, `low <= EMA50 × 1.003`, `close > EMA21`, `close > open` (แท่งเขียว), `RSI14` ช่วง `38–56` | `spread_1d > +0.5%`, `spread_4h > +0.3%`, `close > prev_high_48`, `close > open` (แท่งเขียว) |
| เงื่อนไข `SHORT` | `spread_1d < -0.5%`, `spread_4h < -0.3%`, `high >= EMA50 × 0.997`, `close < EMA21`, `close < open` (แท่งแดง), `RSI14` ช่วง `44–62` | `spread_1d < -0.5%`, `spread_4h < -0.3%`, `close < prev_low_48`, `close < open` (แท่งแดง) |
| วิธีเข้าออเดอร์ | **Post-Only Maker Limit (`GTX`)** ที่ `close ∓ 0.08 × ATR14` (TTL `2` แท่ง = `2 ชม.`, ไม่แมตช์ยกเลิกเอง) | **`MARKET` Order** เข้าทันทีตอนแท่ง `1h` ปิด |
| SL / TP1 / TP2 | `SL = 1.8 × ATR14` \| `TP1 = 1.8R` \| `TP2 = 8.0R` | `SL = 2.2 × ATR14` \| `TP1 = 1.8R` \| `TP2 = 8.0R` |

- **กติกาคัดไม้เมื่อมีหลายสัญญาณพร้อมกัน:** จากเหรียญ `Top-2` ที่ผ่าน `1d Macro Gate` และทั้ง 2 กลยุทธ์ เลือก **เพียง 1 ไม้ที่มี `score` สูงสุด**

---

## 3. คำนวณขนาดไม้ & ด่านตัดไฟ 4 ชั้น

อ้างอิง: [risk.py](bot/src/hbot/risk.py) และ [config.py](bot/src/hbot/config.py)

- **สูตรขนาดออเดอร์:**
  `Notional = min((Equity × Risk%) ÷ SL%, MAX_NOTIONAL_USD, Equity × Leverage × 0.65)`
  - ตรวจ `Margin <= Equity × 70%` และตรวจขั้นต่ำ `minQty` / `minNotional` ของ Binance ครบทั้ง 8 เหรียญ `U8_NoADA` (`ETH/LINK: $20`, `SOL/BNB/AVAX/DOGE/XRP/DOT: $5`)
- **โหมด AI:** ตอนนี้ตั้ง `RULE_ONLY` (เข้าตามสูตรล้วน) — หากสลับเป็น `AI_HYBRID` จะส่งให้ Gemini Flash ตรวจซ้ำ (`ENTER` / `SKIP`) ก่อนเปิดออเดอร์
- **ด่านตัดไฟ 4 ชั้น:**
  1. **`MAX_OPEN_POSITIONS=1`**: ถือสูงสุด 1 ไม้พร้อมกัน
  2. **Daily Loss Limit `-3%`**: ขาดทุนสะสมวันนี้ถึง `-$3` (บนพอร์ต `$100`) → หยุดเปิดไม้ใหม่ทั้งวัน (UTC)
  3. **Consecutive Loss Cooldown (`M5a`)**: แพ้ติดกัน `3 ไม้` → พักเครื่องทั้งพอร์ต **`1440 นาที` (`24 ชม.`)**
  4. **Equity Floor `-20%`**: พอร์ตลดต่ำกว่า `$80` → หยุดบอทอัตโนมัติ

> **หมายเหตุสำคัญก่อนขยับ `Risk` เกิน `1.5%` (สำหรับ Stage 1 `$100`):**  
> บรรทัด `96` ใน [risk.py](bot/src/hbot/risk.py) ล็อกเพดานแข็งไว้ที่ **`0.015` (`1.5%`)** หากจะปรับใช้สูตรสายลุย **`Risk 2.0%`** (เพดานสุด `2.5%`) ต้องปลดเพดานนี้ + ปรับ `EQUITY_FLOOR_USD` เป็น `$65–$70` + `DAILY_LOSS_LIMIT_PCT=0.06` และ **สลับเป็น `Gemini Carbon (High)` Audit ก่อนเปิดเงินจริง**

---

## 4. การคุมออเดอร์ & ปิดทำกำไรบน Binance

อ้างอิง: [runner.py](bot/src/hbot/runner.py) และ [binance.py](bot/src/hbot/adapters/binance.py)

1. **เปิดไม้สำเร็จ → วางออเดอร์ป้องกันจริง 3 ตัวทันที:**
   - `STOP_MARKET` (`/fapi/v1/algoOrder`, `closePosition="true"`) ปิด 100% ที่จุด SL
   - `TP1 Limit` (`reduceOnly`) แบ่งปิด **`45%`** ที่ **`1.8R`**
   - `TP2 Limit` (`reduceOnly`) วางดัก **`55%`** ที่ **`8.0R`**
2. **เมื่อ `TP1 (45%)` แมตช์แล้ว:**
   - ย้าย `STOP_MARKET` มากันทุน + ค่าธรรมเนียมที่ **`Entry ± 0.10%`** (`BE_FEE_BUFFER_PCT=0.0010`)
   - ทุกครั้งที่แท่ง `1h` ปิด คำนวณ **Chandelier ATR Trail (`2.3 × ATR14`)** แล้วเลื่อน SL ขึ้นทางได้เปรียบเท่านั้น (One-way ratchet, ไม่จำกัดเวลาถือ)
   - มี safety guard ดักรหัส `-2021` (ถ้าตลาดข้าม SL ไปแล้วจะปิดด้วย Market ทันที)
3. **เมื่อไม้ปิดจบ:** ดึงข้อมูล **`/fapi/v1/userTrades`** จริงจาก Binance มาคิด `Net PnL` + `Fee` จริง (รวมแปลงค่า Fee ที่จ่ายด้วย BNB), บันทึกลง Supabase และส่งแจ้งเตือนเข้า Telegram

---

## 5. ตารางลัด: อยากปรับจุดไหน แก้ไฟล์ไหน

| สิ่งที่อยากปรับ | แก้ที่ไฟล์ / ตัวแปร | หมายเหตุ |
|---|---|---|
| เพิ่ม/ลดเหรียญ, `Risk%`, `Leverage`, `Floor` | `bot/.env` บน VM `hbot-sg-01` (`SYMBOLS`, `RISK_PER_TRADE_PCT`, `EQUITY_FLOOR_USD`) | **ห้าม Commit `bot/.env` ขึ้น Git** |
| เกณฑ์ `ADX 22`, `SL/TP/Trail` mult | [playbook.py](bot/src/hbot/adaptive/playbook.py) / [h1_pullback_cta.py](bot/src/hbot/strategies/h1_pullback_cta.py) / [h1_donchian_48.py](bot/src/hbot/strategies/h1_donchian_48.py) | Push เข้า `main` → Auto-Deploy รีสตาร์ตใน 5 นาที |
| เพดานแข็ง `Risk 1.5%` / `Margin 70%` | [risk.py](bot/src/hbot/risk.py) (บรรทัด `96`, `127`) | ต้องทำ **Carbon Audit** ก่อนขึ้นเงินจริง |
| สูตรอินดิเคเตอร์ (`EMA`, `RSI`, `ATR`, `Donchian`) | [indicators.py](bot/src/hbot/indicators.py) | ระวัง Look-Ahead และรัน `pytest` หลังแก้ |
| เกณฑ์แยก Regime 4 แบบ | [registry.py](bot/src/hbot/strategies/registry.py) (`detect_rule_regime_from_row`) | ใช้เฉพาะแท่ง `4h/1d` ที่ปิดแล้ว |
| สลับ `RULE_ONLY` ↔ `AI_HYBRID` / พักบอท | Telegram `/mode rule`, `/mode hybrid`, `/pause` หรือแถบบน Dashboard | มีผลใน ~1 นาที ไม่ต้องรีสตาร์ต |
