# บันทึกการตรวจ Audit เชิงลึก (Gemini Carbon High Adversarial Audit Log)

> ไฟล์เก็บหลักฐานการตรวจโค้ด ระบบส่งออเดอร์ การคุมความเสี่ยง และสถานะเซิร์ฟเวอร์จริงแบบถาวรใน Git เพื่อให้ทั้ง **Mac Local** และ **Antigravity Cloud (`เทรดหุ้น (Cloud)`)** อ้างอิงประวัติการรับรองชุดเดียวกันได้ตลอดเวลา  
> **นโยบายความปลอดภัย:** ห้ามบันทึก `API Key`, `API Secret`, `SUPABASE_SERVICE_ROLE_KEY`, `TELEGRAM_BOT_TOKEN` หรือ Private Key ลงในไฟล์นี้เด็ดขาด

---

## ตารางสรุปใบรับรอง (Audit Summary)

| Audit ID | วันที่ (ไทย) | ขั้นตอน / ระบบ | โมเดลผู้ตรวจ | Commits ที่ครอบคลุม | ผลการตรวจ |
|---|---|---|---|---|---|
| **`AUDIT-001`** | `2027-01-02` | **Stage 0 — Binance USDⓈ-M Futures Demo** (`U8_NoADA + Top-2 + 1d Macro + M5a`, `RULE_ONLY`, `STATIC`, `EQUITY_CAP_USD=100.0`) | **`Gemini Carbon (High)`** | `6a4d49f` → `aaed3d0` → `d7b0734` | **PASSED 100% (Stage 0 Demo)** |
| **`AUDIT-002`** | `2027-01-02` | **Pre-Stage-1 Independent Adversarial Research & Code Hardening Audit** (`EXP-001`–`EXP-023`, Stage 1/2 `U7_USDC R1.5%`, `BUG-018a..e`, `56/56 pytest`) | **`Gemini Carbon (High)`** | `7447198` → `BUG-018a..e + EXP-023` | **PASSED — Hardened (Stage 1/2 Blueprint Locked)** |
| **`AUDIT-003`** | *รอเปิด Stage 1* | **Final Mainnet Cutover Go/No-Go** (`$100 USDC` บน `binance.bh` หลังครบ `EXP-013` 8–10 ไม้ Demo + 1-min `USDC` order smoke check) | **`Gemini Carbon (High)`** | *ยังไม่ดำเนินการ* | **Pending Gate (`EXP-013` 8–10 Demo Trades)** |

---

## `AUDIT-001` — Stage 0 Binance Demo (`2027-01-02`)

**ผู้ตรวจ:** `Gemini Carbon (High)` (Adversarial Pre-Deploy & Post-Deploy Line-by-Line Audit)  
**สถานะปลายทาง:** **ผ่าน 100% (`PASSED`)** บน commit **`d7b0734`** (`hbot-sg-01` รันสด 24/7, `0` warnings/errors)

### 1. ขอบเขตไฟล์และระบบที่ตรวจทีละบรรทัด (Audited Scope)
- **Execution & Live Loop:** `bot/src/hbot/runner.py`, `bot/src/hbot/adapters/binance.py`, `bot/src/hbot/models.py`
- **Risk & Precision:** `bot/src/hbot/risk.py`, `bot/src/hbot/config.py`
- **Market Data & Indicators:** `bot/src/hbot/data/binance_data.py`, `bot/src/hbot/indicators.py`
- **Strategy & Cross-Sectional Gate:** `bot/src/hbot/strategies/registry.py`, `bot/src/hbot/strategies/h1_pullback_cta.py`, `bot/src/hbot/strategies/h1_donchian_48.py`
- **Backtest Engine & Schema:** `bot/src/hbot/backtest/engine.py`, `supabase/migrations/20270101000000_init_trading_bot.sql`
- **Live Runtime & DB State:** `hbot-sg-01` (`bot/.env` เฉพาะ flag กลยุทธ์ที่ไม่ใช่ secret, `docker logs`, `docker stats`, `check_setup.py`) และ Supabase (`bot_config`, `regime_snapshots`) — **ไม่มีการพิมพ์หรือบันทึก Secret ใดๆ**

---

### 2. ส่วนที่ตรวจผ่านตั้งแต่รอบแรก (Core Math, Causality & Risk Rail Verification)
- **Zero Look-Ahead & Causal Alignment:**
  - `resample_4h_to_1d()` clamp เวลาปิดแท่งรายวันเป็น `23:59:59.999 UTC` ป้องกันแท่งวันปัจจุบันที่ยังไม่ครบ 6 แท่งรั่วเข้าแท่ง `1h`
  - `align_htf_to_1h()` ใช้ `pd.merge_asof(..., direction="backward")` และ `prev_high_48`/`prev_low_48` shift 1 แท่งก่อนคำนวณ
- **Exact Parity 5 ปี (`EXP-011`):**
  - รัน `WalkForwardBacktester` ของโค้ดจริงบน `U8_NoADA` (`ETH,SOL,BNB,AVAX,LINK,DOGE,XRP,DOT`) + `TOP_K_SYMBOLS=2` + `1d Macro Gate` (`ADX>=20`, `|spread|>=1.0%`, `slope` ตรงทิศ) + `M5a` (`DONCHIAN_MIN_ADX_4H=22.0`, `COOLDOWN_MINUTES=1440`) ได้ **`608` ไม้, `+$71.40`, `PF 1.16`, `MaxDD 13.72%`** ตรงกับผลแล็บ `EXP-011` ทุกทศนิยม
- **Risk Sizing & Lot Precision ครบ 8 เหรียญ:**
  - `_FALLBACK_META` และ `RiskManager.compute_position_size()` คุม `min_qty`, `min_notional` (`ETH/LINK $20`, `SOL/BNB/AVAX/DOGE/XRP/DOT $5`), `sz_decimals` (`AVAX/DOGE=0`, `XRP/DOT=1`, `SOL/BNB=2`, `ETH/LINK=3`), `Isolated 5x`, `max_notional_usd=$250`, hard risk clamp `0.3%–1.5%`, และ `EQUITY_CAP_USD=100.0` (Floor `$80`) ถูกต้อง

---

### 3. ช่องโหว่ที่ตรวจพบและปิดครบแล้ว (Adversarial Findings & Fixes)

#### รอบ Pre-Deploy (`6a4d49f`)
| ID | ความรุนแรง | ปัญหาที่ตรวจพบ | การแก้ไข | สถานะ |
|---|---|---|---|---|
| **`BUG-016a`** | High | Log สดบน `hbot-sg-01` เกิด `httpx.ConnectTimeout: _ssl.c:994` เพราะ `BinanceFuturesPublicData._get_json()` สร้าง `httpx.Client` ใหม่ทุก call, ยิง `/fapi/v1/time` ทุกครั้ง และดึง `4h` ซ้ำ 2 รอบ | ใช้ persistent `self._client`, cache server clock offset `60s`, และดึง `4h` รอบเดียว `200d` | **Fixed** |
| **`BUG-016b`** | Medium | Race condition ต้นชั่วโมงตอนสแกน `Top-K` หลายเหรียญ (`iloc[-2]` อาจคนละแท่งปิด) | เพิ่ม `_find_synchronized_closed_indices()` รอจนทุกเหรียญปิดแท่งตรง `close_time_ms` เดียวกัน | **Fixed** |
| **`BUG-016c`** | Medium | โหมด `RULE_ONLY` ยังแอบเรียก Gemini ทุก 120 นาทีและไม่อัปเดต `Regime` ทุกรอบ | แยก path `RULE_ONLY` ให้คำนวณ `detect_rule_regime_from_row()` ทุกรอบแบบไม่เรียก Gemini | **Fixed** |

#### รอบ Post-Deploy (`aaed3d0` & `d7b0734`)
| ID | ความรุนแรง | ปัญหาที่ตรวจพบ | การแก้ไข | สถานะ |
|---|---|---|---|---|
| **Config Drift** | **Critical (Parity)** | บน `hbot-sg-01` (`bot/.env`) และ Supabase `bot_config` ยังค้าง `AI_MODE=AI_HYBRID` ทำให้ Gemini เรียก 8 ครั้ง/รอบ และปัด `AVAX` ใน `TopK=['AVAX', 'DOT']` เป็น `RANGING` (เสียสล็อต `Top-2` ไป 1 ที่นั่งและไม่ตรงกับ `EXP-011`) | ปรับ `AI_MODE=RULE_ONLY` ทั้งใน `bot/.env` (`chmod 600`) และ Supabase `bot_config` (`ai_mode='RULE_ONLY'`, `adaptive_mode='STATIC'`) | **Fixed** |
| **`BUG-017a`** | **High** | `reconcile_position_fills` เสี่ยงพลาดค่า Fee ขาเข้า `GTX` (เกิน `5s` ระหว่างรอ poll 60s), ชนเพดาน `7 วัน (-1127)` ของ Binance `/fapi/v1/userTrades`, ขาด fallback PnL เมื่อ `userTrades` ว่าง (`$0.00` corruption), และติดป้าย `"SL"` เมื่อเหรียญล็อตจำนวนเต็ม (เช่น `AVAX`) ปิดรวบ `100%` ที่ `TP1` | เก็บ `order_created_ms` + `updateTime`, chunk `userTrades <= 6 วัน` พร้อม dedup, retry `1` รอบ (`0.4s`), เพิ่ม fallback PnL/fee ใน `runner.py`, และแยกป้าย `"TP1"` พร้อมตั้ง `tp1_filled=True` | **Fixed** |
| **`BUG-017b`** | **Medium** | `GTX PARTIALLY_FILLED` รอจนหมดอายุ `2 ชม.` โดยส่วนที่แมตช์แล้วยังไม่มี `STOP_MARKET` คุ้มกัน | ยกเลิกเศษที่เหลือทันที (จัดการ `-2011` race ด้วย `get_order`), รับไม้และวาง `STOP_MARKET` + `reduceOnly` TP (guard `min_qty`) ทั้งใน `_process_pending_order` และตอนรับ response แรก | **Fixed** |
| **`BUG-017c`** | **Medium** | ตอน Docker รีสตาร์ต ยังไม่กวาดยกเลิกออเดอร์ค้าง `hbot_ent_*` และกรณีรับไม้ `recovered_live` ยังไม่ได้วาง `STOP_MARKET` จริงบนกระดานหรือ insert Supabase | ขยาย `get_open_orders(symbol=None)` กวาดยกเลิกเฉพาะ `clientOrderId` ขึ้นต้น `hbot_ent_*` ตอน boot + วาง `STOP_MARKET` (`closePosition="true"`) และ `store.insert_position()` สำหรับ `recovered_live` | **Fixed** |
| **`BUG-017d`** | **Low** | `BinanceFuturesAdapter` เปิด `httpx.Client` ใหม่ทุกคำสั่ง + ขาด recovery เมื่อ `TransportError`; จุด trail ใช้ `iloc[-2]` ตรงๆ | ใช้ persistent `self._client` + retry `1` รอบเมื่อ `httpx.TransportError` (ปลอดภัยด้วย `newClientOrderId`) ทั้ง `binance.py` และ `binance_data.py` + ใช้ `_latest_closed_index()` ตอน trailing stop | **Fixed** |
| **`BUG-017e`** | **Low (Caught Live)** | Log สดหลังสลับ `RULE_ONLY` ฟ้อง `record_regime failed: violates check constraint "regime_snapshots_source_check"` เพราะส่ง `source="RULE_ONLY"` แทน `'RULE_PROXY'` | แก้เป็น `RegimeSnapshot(source="RULE_PROXY")` พร้อมแนบ `metrics` (`timeframe`, `spread_1d_pct`, `spread_4h_pct`, `adx4h`, `adx1d`) ให้ตรง schema | **Fixed** |

---

### 4. หลักฐานยืนยันผลหลังแก้ (Verification Evidence)
- **Automated Tests:** `bot/.venv/bin/pytest -q bot/tests` → **`52 passed in 1.52s`** (รวม regression tests สำหรับ `BUG-016` และ `BUG-017a..e` ใน `test_binance_adapter.py`, `test_topk_m5a.py`, `test_logic_audit_fixes.py`)
- **Pre-flight & Readiness:** `open_positions: 0`, `open_orders: 0` | `check_setup.py` → **`5/5 [OK]`** (`virtual_cap=$100.00`)
- **Live Server `hbot-sg-01` (commit `d7b0734`, Auto-Deploy Cron rebuilt & started):**
  - Startup Log: `Starting hbot loop | venue=binance | mode=testnet | tf=1h | ai=RULE_ONLY | adaptive=STATIC | equity=$100.00 (cap=$100.00)`
  - รอบสแกนแรกจบใน **`~10 วินาที`** (`17:35:52` → `17:36:02 UTC`)
  - **`WARNING` / `ERROR`:** **`0` รายการ** | **การเรียก Gemini:** **`0` ครั้ง**
  - **RAM ตอนนิ่งหลัง boot:** **`89.36 MiB / 512 MiB`** *(หมายเหตุ: ช่วงที่รัน `docker exec python` ตรวจ DB ซ้อนขึ้นชั่วคราวเป็น `150.7 MiB`)*
  - **`TopK` และ `Regimes` สด:** `TopK=['AVAX', 'DOT']` — ทั้งคู่เป็น `TRENDING_DOWN` ตรงตามกฎ (ไม่โดน Gemini override แล้ว)
  - **Supabase `regime_snapshots`:** บันทึกแถวใหม่สำเร็จครบ (`source='RULE_PROXY'`, `metrics_json` เช่น `DOT: adx1d=28.5, spread_1d_pct=-12.801`, `XRP: adx1d=24.9`, `DOGE: adx1d=20.2`)

---

### 5. ขอบเขตใบรับรอง & Checklist ก่อนทำ `AUDIT-002` (Stage 1 `$100` Mainnet)
> [!IMPORTANT]
> ใบรับรอง **`AUDIT-001`** ครอบคลุม **Stage 0 (Binance Demo `0฿`)** เท่านั้น **ห้ามข้ามไปเปิดเงินจริงจนกว่าจะครบทุกข้อด้านล่างและผ่าน `AUDIT-002`:**

- [ ] **Stage 0 Demo Gate (`EXP-013`):** รันเก็บไม้จริงบน Demo อย่างน้อย **5–10 ไม้** (`2–4` สัปดาห์) โดยไม่มีบั๊ก lifecycle (`GTX` → `STOP_MARKET` → `TP1` → BE `+0.10%` → Chandelier Trail) และเทียบยอด PnL/Fee ใน Supabase ตรงกับ Binance Demo `/fapi/v1/userTrades`
- [ ] **Risk Adjustment Audit (หากใช้ `Risk 2.0%`):** ตรวจ diff การปลดเพดาน `0.015` ใน `bot/src/hbot/risk.py` (line 96), การปรับ `EQUITY_FLOOR_USD` (`$65–$70`) และ `DAILY_LOSS_LIMIT_PCT=0.06`
- [ ] **Mainnet API Security Check (`binance.bh`):** เปิดเฉพาะ **`Enable Futures`** + IP Whitelist **`35.198.212.16`** (**ห้ามเปิด Withdraw เด็ดขาด**), ตั้ง `EXCHANGE_MODE=mainnet` และ **`EQUITY_CAP_USD=0.0`**
- [ ] **Secondary Known Limitations Check:** ตรวจสถานะ `KNOWN-001` (Lighter skeleton) และ `KNOWN-002` (Hyperliquid Live Sync) — ไม่มีผลต่อ Binance แต่ห้ามสลับ venue โดยไม่ตรวจก่อน
- [x] **Carbon Audit Sign-Off (`AUDIT-002`):** ตรวจงานวิจัย `EXP-001`–`EXP-022` + โค้ดจริง + ปิดช่องโหว่ `BUG-018a..e` และยืนยัน `EXP-023` เสร็จสมบูรณ์แล้ว *(ดูรายละเอียดด้านล่าง — ขั้นสุดท้ายก่อนลงเงินจริงคือ **`AUDIT-003`** หลังครบ `EXP-013` 8–10 ไม้ Demo)*

---

## `AUDIT-002` — Pre-Stage-1 Adversarial Research & Code Hardening Audit (`2027-01-02`)

**ผู้ตรวจ:** `Gemini Carbon (High)` (Independent Adversarial Red-Team Review & Pre-Stage-1 Code Hardening Audit)  
**สถานะปลายทาง:** **ผ่านเกณฑ์และอุดช่องโหว่ครบ (`PASSED — Hardened`)** — **`56/56 pytest`**, **`EXP-023` Production Engine Exact Parity `4/4` (`ΔTrades=0, ΔNet=$0.00`)** + Live Mainnet/Demo `U7_USDC` Smoke Test ผ่าน 100%

### 1. การประเมิน Multiple-Testing / Selection Bias (`EXP-008`–`EXP-022`)
- **Edge เชิงโครงสร้างมีจริง (Not Pure Overfit):** ตารางความไว 36 ช่องข้าม 3 จักรวาล (`U6 / U8 / U10`) ใน `EXP-010` ทำกำไรได้ถึง **`35/36` ช่อง (`97.2%`)** และรอด Floor `$80` ถึง **`31/36` ช่อง** โดยค่า Live (`1.8R / 45% / 2.3x ATR / TS=0h` และ `|Spread|×ADX`) นั่งอยู่กลางที่ราบเสถียร (ไม่ใช่ยอดแหลมเฉพาะจุด)
- **ความเสี่ยงและตัวเลขความจริงที่ต้องหักเผื่อ (Honest Haircut):**
  - **Concentration Risk:** บนกราฟ `USDC` จริง `2.63` ปี (`EXP-017`) เหรียญ `DOGE` แบกกำไร **`46%`** (`DOGE + AVAX + SOL = 77.9%`) และ `U15` (เพิ่มเหรียญรองอีก 7 ตัว) ดรอปเหลือ `PF 0.99` (เตือนเรื่อง Survivorship/Universe Selection)
  - **ความคาดหวังจริงหลังหัก Multiple-Testing Haircut `30%–40%`:** คาดหวัง **`Live PF ~ 1.15–1.22`**, **`MaxDD 15%–25%`**, ระยะเวลาดำน้ำ **`MaxUW ~198 วัน`** และอาจเจอ **ขาดทุนติดกันได้ถึง `5` เดือน** — ต้องไม่ปิดบอทหนีกลางช่วง Sideway และไม่จูนสูตรประวัติศาสตร์เพิ่มอีก (หยุด Data Snooping)

### 2. คำตัดสินแคนดิเดตทั้ง 3 ข้อ (Candidate Verdicts)

| แคนดิเดต | คำตัดสิน | เหตุผลเชิงเทคนิคและความเสี่ยง |
|---|---|---|
| **C1: `U7_USDC` + `R1.5%` + `Floor $70` + `DAILY_LOSS_LIMIT_PCT=0.045`** | **✅ APPROVED (Stage 1 & Stage 2)** | กำไรบนกราฟ `USDC` จริง `2.63` ปี + LiveSlip (`+$152.21, PF 1.31, DD 14.7%`), ตัดโปร `0%` Maker ยังได้ `+$140.38`, รอด `FlashGap 50%` ทุกชุด (ขณะที่ `U8_USDT` ตายชน Floor), ไม่ต้องปลด clamp `0.015` ใน `risk.py` และ `AVAX` (`0.01` step) + `LINK` (`$5` minNotional) แบ่ง TP1/TP2 ได้ครบทั้ง 7 เหรียญ |
| **C2: `TP1 Ratio 0%` (`BE + 100% Trail`)** | **⏸ DEFERRED (คง `45%` ไว้ก่อน)** | โค้ด live ปัจจุบันติด 3 จุด (`config.py` validator `>=0.2`, `binance.py._split_tp_qtys` ปัดเป็นปิด `100%` ที่ TP1, และต้องเปลี่ยน `runner.py` ไปตรวจ BE trigger ด้วย 60s poll แทน `LIMIT reduceOnly` บน exchange ซึ่งเพิ่มความเสี่ยง polling race + ยืด `MaxUW` เกือบสองเท่า `198d → 389d`) — กลับมาพิจารณาหลัง Stage 1 ผ่าน `30–50` ไม้จริง |
| **C3: `M2_BTC_NoDeadChop` (`BTC adx14_1d >= 15`)** | **❌ REJECTED (KISS)** | ตัดไม้แค่ `24` ไม้ใน 5 ปี (`+$1.50/ปี` บน `U8`) ไม่คุ้มกับการเพิ่มการดึงข้อมูล `BTC` เข้า `runner.py` และเสี่ยง Multiple-Testing Bias |

### 3. ช่องโหว่โค้ดและ Config ที่พบและปิดครบแล้ว (`BUG-018a..e`)

| ID | ความรุนแรง | ปัญหาที่ตรวจพบ | การแก้ไขที่ทำและทดสอบแล้ว | สถานะ |
|---|---|---|---|---|
| **`BUG-018a`** | **Critical** | `set_isolated_leverage()` เมื่อเจอ `-4168` (Multi-Assets Mode) แค่ log warning แล้วปล่อยให้บอทเปิดออเดอร์บน **Cross Margin** เงียบๆ (เสี่ยงล้างพอร์ตเกิน Margin ของไม้เดียว โดยเฉพาะเมื่อใช้ `USDC`!) | เพิ่ม `ensure_single_asset_mode()` (`GET/POST /fapi/v1/multiAssetsMargin`) เรียกก่อนเปิดออเดอร์ทั้ง `MAKER_LIMIT` และ `MARKET` + เมื่อเจอ `-4168` บังคับสลับเป็น Single-Asset Mode และ retry `ISOLATED` แบบ **fail-closed** (raise error ถ้าสลับไม่ได้ ห้ามรัน Cross เด็ดขาด) | **Fixed** |
| **`BUG-018b`** | **High** | `reconcile_position_fills()` ไม่เคยดึง `/fapi/v1/income` (`incomeType=FUNDING_FEE`) ทำให้ `funding_usd` ของทุกไม้บน Binance เป็น `0.0` ตลอดกาล (ยอด `net_pnl` ใน Supabase เพี้ยนจากยอดจริงบน Exchange) | เพิ่ม `_fetch_funding_income()` แบ่ง chunk `<= 6` วัน, dedup ด้วย `tranId`, กรอง `time >= opened_ms` แปลง BNB เป็น quote และคำนวณ `position.funding_paid_usd = -sum_inc` เข้า `TradeRecord.funding_usd` / `net_pnl` | **Fixed** |
| **`BUG-018c`** | **High** | การย้าย Stage 0 Demo (`$5,000` / `$100` cap) → Stage 1 Mainnet (`$100`) → Stage 2 (`$300`) ใช้ `owner_id` เดิมใน Supabase ทำให้ `_restore_state_from_store()` ดึง `peak_equity` เก่า (`$5,000`) หรือ streak แพ้เก่ามาปนกับพอร์ตใหม่ | เพิ่ม `STATS_EPOCH_UTC` ใน `config.py` & `.env.example`, รองรับ `since_iso` (`gte`) ใน `SupabaseStore.fetch_recent_trades()` & `fetch_peak_equity()`, และส่งต่อจาก `runner._restore_state_from_store()` | **Fixed** |
| **`BUG-018d`** | **Medium** | `_FALLBACK_META` (กรณี `HTTP 451`) มีเฉพาะสเปก `USDT` (ยังใส่ `DOT`, `AVAX` step `1`, `LINK` min `$20`); `check_setup.py` ไม่แจ้ง error ถ้าใส่เหรียญที่ไม่มีบนกระดาน (เช่น `DOTUSDC`); และช่วง lookback `userTrades` หลัง restart (`order_created_ms==0`) กว้างแค่ `5s` | เพิ่ม `_FALLBACK_META_USDC` ใน `binance_data.py` (ตัด `DOT`, `AVAX 0.01`, `LINK $5`), เพิ่มเช็ก `missing_syms` ใน `check_setup.py`, และขยาย restart lookback เป็น `90_000 ms` (`90s`) ใน `binance.py` | **Fixed** |
| **`BUG-018e`** | **Medium (Config)** | ชุด Stage 1 `R1.5%` ถ้าใช้ `DAILY_LOSS_LIMIT_PCT=0.03` จะติดเบรกหยุดเทรดรายวันตั้งแต่โดน SL แค่ `2` ไม้ (ไม่ตรงกับ `EXP-016/017` ที่ใช้ `0.045`) | ล็อกพิมพ์เขียว Stage 1/2 เป็น **`DAILY_LOSS_LIMIT_PCT=0.045`** (`3x` ของ `1.5%`) + แยก `BOT_INSTANCE=mainnet_s1` / `mainnet_s2` + ตั้ง `STATS_EPOCH_UTC` ทุกครั้งที่สลับขั้น | **Fixed** |

### 4. พิมพ์เขียว Stage 1 (`$100 USDC`) & Stage 2 (`$300 USDC`) ที่อนุมัติแล้ว + หลักฐาน `EXP-023`
- **Stage 1 (`$100 USDC`):** `EXCHANGE_MODE=mainnet`, `BINANCE_QUOTE_ASSET=USDC` (Single-Asset Mode + โอน `$100 USDC`), `SYMBOLS=ETH,SOL,BNB,AVAX,LINK,DOGE,XRP` (`U7_USDC`), `TOP_K_SYMBOLS=2`, `MACRO_MIN_ADX_1D=20.0`, `MACRO_MIN_SPREAD_1D=0.010`, `MACRO_REQUIRE_1D_SLOPE=true`, `DONCHIAN_MIN_ADX_4H=22.0`, `COOLDOWN_MINUTES=1440`, `ADAPTIVE_MODE=STATIC`, `AI_MODE=RULE_ONLY`, `INITIAL_CAPITAL=100.0`, `EQUITY_CAP_USD=0.0`, `RISK_PER_TRADE_PCT=0.015`, `MAX_NOTIONAL_USD=250.0`, `DAILY_LOSS_LIMIT_PCT=0.045`, `EQUITY_FLOOR_USD=70.0`, `MAX_OPEN_POSITIONS=1`, `TP1_CLOSE_RATIO=0.45`, `RUNNER_TRAIL_ATR_MULT=2.3`, `TIME_STOP_MINUTES=0`, `BOT_INSTANCE=mainnet_s1`, `STATS_EPOCH_UTC=<เวลา UTC ตอนเริ่ม Stage 1>`
- **Stage 2 (`$300 USDC`):** ชุดเหรียญ `U7_USDC` เดิม (`1-Slot`, **ห้ามใส่ `BTC`**), `INITIAL_CAPITAL=300.0`, `MAX_NOTIONAL_USD=750.0`, `EQUITY_FLOOR_USD=210.0`, `BOT_INSTANCE=mainnet_s2`, `STATS_EPOCH_UTC=<เวลา UTC ตอนเริ่ม Stage 2>` *(ขึ้นได้เฉพาะเมื่อ Stage 1 ผ่าน `30–50` ไม้จริงโดย `PF >= 1.25` และ `MaxDD < 10%`)*
- **หลักฐานยืนยัน (`56/56 pytest` + `EXP-023`):**
  - `bot/.venv/bin/pytest -q bot/tests` → **`56 passed in 1.56s`** (เพิ่ม 4 regression tests ใน `test_binance_adapter.py` ครอบคลุม `BUG-018a..d`)
  - **`EXP-023` ([exp023_audit_verification_summary.json](lab/results/exp023_audit_verification_summary.json)):**
    - Production `WalkForwardBacktester` + `RiskManager` + `Settings` ได้ **`EXACT_MATCH` (`ΔTrades=0, ΔNet=$0.00`) ครบ 4/4 ชุด**: `5Y fapi $100` (`605t, +$216.36, PF 1.24, DD 19.57%`), `5Y fapi $300` (`605t, +$647.94, PF 1.24, DD 19.59%`), `2.63Y Real USDC $100` (`310t, +$156.66, PF 1.32, DD 14.63%`), `2.63Y Real USDC $300` (`310t, +$470.95, PF 1.32, DD 14.59%`)
    - Live Read-Only Public Smoke Test ผ่านทั้ง **Mainnet (`39` USDC perps)** และ **Demo (`37` USDC perps)**: ครบ 7 เหรียญ `U7_USDC`, ไม่มี `DOT`, `AVAX step=0.01`, `LINK min=$5`, synchronized live bar + `Top-2` gate ทำงานปกติ, และ `RiskManager` แบ่ง `TP1/TP2` ได้ครบ `7/7` เหรียญที่ `$100 R1.5%`

### 5. Checklist ก่อนทำ **`AUDIT-003`** (Final Mainnet Cutover Go/No-Go)
> [!IMPORTANT]
> **ไม่ต้องรันวิจัยจูนสูตรบนข้อมูลย้อนหลังเพิ่มแล้ว** (กัน Data Snooping) — เหลือเฉพาะด่านพิสูจน์หน้างานจริง 2 ข้อก่อนเรียก **`Gemini Carbon (High)`** ทำ **`AUDIT-003`** เพื่อเปิด `$100 USDC` Mainnet:

- [ ] **ด่านที่ 1 — Stage 0 Demo Gate (`EXP-013`):** เก็บไม้จริงบน Stage 0 Demo อย่างน้อย **`8–10` ไม้** (`2–4` สัปดาห์) ตรวจอัตราแมตช์ `GTX >= 70%`, lifecycle ครบ (`GTX` → `STOP_MARKET` → `TP1` → BE `+0.10%` → Chandelier Trail), และเทียบยอด `userTrades` + `FUNDING_FEE` ใน Supabase ตรงกับ Binance Demo `100%`
- [ ] **ด่านที่ 2 — 1-Minute Live `USDC` Order Lifecycle Smoke Check:** ก่อนสลับขึ้นเงินจริง ทดสอบยิงออเดอร์จริง 1 รอบเล็กบน `USDC` (ตรวจ Single-Asset Mode, `ISOLATED 5x`, `GTX`, `STOP_MARKET` `/fapi/v1/algoOrder`, `reduceOnly` TP1/TP2, และ `userTrades + FUNDING_FEE` reconcile)
- [ ] **Mainnet Cutover Security & Env Check (`binance.bh`):** เปิด Single-Asset Mode + โอน `$100 USDC` เข้า Futures wallet + สร้าง API Key สิทธิ์ **`Enable Futures` เท่านั้น** (**ห้ามเปิด Withdraw**), IP Whitelist **`35.198.212.16`**, ตั้ง `EXCHANGE_MODE=mainnet`, `BINANCE_QUOTE_ASSET=USDC`, `EQUITY_CAP_USD=0.0`, `DAILY_LOSS_LIMIT_PCT=0.045`, `EQUITY_FLOOR_USD=70.0`, `BOT_INSTANCE=mainnet_s1`, และ `STATS_EPOCH_UTC=<UTC ISO ตอนเปิด>`
- [ ] **Final `AUDIT-003` Sign-Off:** สลับเป็น **`Gemini Carbon (High)`** ตรวจผล `EXP-013` + ผล `USDC` smoke check + สถานะ `hbot-sg-01` ก่อนกดเปิด Mainnet จริง
