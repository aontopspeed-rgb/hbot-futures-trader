# บันทึกการตรวจ Audit เชิงลึก (Gemini Carbon High Adversarial Audit Log)

> ไฟล์เก็บหลักฐานการตรวจโค้ด ระบบส่งออเดอร์ การคุมความเสี่ยง และสถานะเซิร์ฟเวอร์จริงแบบถาวรใน Git เพื่อให้ทั้ง **Mac Local** และ **Antigravity Cloud (`เทรดหุ้น (Cloud)`)** อ้างอิงประวัติการรับรองชุดเดียวกันได้ตลอดเวลา  
> **นโยบายความปลอดภัย:** ห้ามบันทึก `API Key`, `API Secret`, `SUPABASE_SERVICE_ROLE_KEY`, `TELEGRAM_BOT_TOKEN` หรือ Private Key ลงในไฟล์นี้เด็ดขาด

---

## ตารางสรุปใบรับรอง (Audit Summary)

| Audit ID | วันที่ (ไทย) | ขั้นตอน / ระบบ | โมเดลผู้ตรวจ | Commits ที่ครอบคลุม | ผลการตรวจ |
|---|---|---|---|---|---|
| **`AUDIT-001`** | `2027-01-02` | **Stage 0 — Binance USDⓈ-M Futures Demo** (`U8_NoADA + Top-2 + 1d Macro + M5a`, `RULE_ONLY`, `STATIC`, `EQUITY_CAP_USD=100.0`) | **`Gemini Carbon (High)`** | `6a4d49f` → `aaed3d0` → `d7b0734` | **PASSED 100% (Stage 0 Demo)** |
| **`AUDIT-002`** | *รอเปิด Stage 1* | **Stage 1 — `\$100` เงินจริง (`binance.bh` Mainnet)** | **`Gemini Carbon (High)`** | *ยังไม่ดำเนินการ* | **Pending Gate (`5–10` ไม้ Demo + `EXP-013`)** |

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
  - รัน `WalkForwardBacktester` ของโค้ดจริงบน `U8_NoADA` (`ETH,SOL,BNB,AVAX,LINK,DOGE,XRP,DOT`) + `TOP_K_SYMBOLS=2` + `1d Macro Gate` (`ADX>=20`, `|spread|>=1.0%`, `slope` ตรงทิศ) + `M5a` (`DONCHIAN_MIN_ADX_4H=22.0`, `COOLDOWN_MINUTES=1440`) ได้ **`608` ไม้, `+\$71.40`, `PF 1.16`, `MaxDD 13.72%`** ตรงกับผลแล็บ `EXP-011` ทุกทศนิยม
- **Risk Sizing & Lot Precision ครบ 8 เหรียญ:**
  - `_FALLBACK_META` และ `RiskManager.compute_position_size()` คุม `min_qty`, `min_notional` (`ETH/LINK \$20`, `SOL/BNB/AVAX/DOGE/XRP/DOT \$5`), `sz_decimals` (`AVAX/DOGE=0`, `XRP/DOT=1`, `SOL/BNB=2`, `ETH/LINK=3`), `Isolated 5x`, `max_notional_usd=\$250`, hard risk clamp `0.3%–1.5%`, และ `EQUITY_CAP_USD=100.0` (Floor `\$80`) ถูกต้อง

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
| **`BUG-017a`** | **High** | `reconcile_position_fills` เสี่ยงพลาดค่า Fee ขาเข้า `GTX` (เกิน `5s` ระหว่างรอ poll 60s), ชนเพดาน `7 วัน (-1127)` ของ Binance `/fapi/v1/userTrades`, ขาด fallback PnL เมื่อ `userTrades` ว่าง (`\$0.00` corruption), และติดป้าย `"SL"` เมื่อเหรียญล็อตจำนวนเต็ม (เช่น `AVAX`) ปิดรวบ `100%` ที่ `TP1` | เก็บ `order_created_ms` + `updateTime`, chunk `userTrades <= 6 วัน` พร้อม dedup, retry `1` รอบ (`0.4s`), เพิ่ม fallback PnL/fee ใน `runner.py`, และแยกป้าย `"TP1"` พร้อมตั้ง `tp1_filled=True` | **Fixed** |
| **`BUG-017b`** | **Medium** | `GTX PARTIALLY_FILLED` รอจนหมดอายุ `2 ชม.` โดยส่วนที่แมตช์แล้วยังไม่มี `STOP_MARKET` คุ้มกัน | ยกเลิกเศษที่เหลือทันที (จัดการ `-2011` race ด้วย `get_order`), รับไม้และวาง `STOP_MARKET` + `reduceOnly` TP (guard `min_qty`) ทั้งใน `_process_pending_order` และตอนรับ response แรก | **Fixed** |
| **`BUG-017c`** | **Medium** | ตอน Docker รีสตาร์ต ยังไม่กวาดยกเลิกออเดอร์ค้าง `hbot_ent_*` และกรณีรับไม้ `recovered_live` ยังไม่ได้วาง `STOP_MARKET` จริงบนกระดานหรือ insert Supabase | ขยาย `get_open_orders(symbol=None)` กวาดยกเลิกเฉพาะ `clientOrderId` ขึ้นต้น `hbot_ent_*` ตอน boot + วาง `STOP_MARKET` (`closePosition="true"`) และ `store.insert_position()` สำหรับ `recovered_live` | **Fixed** |
| **`BUG-017d`** | **Low** | `BinanceFuturesAdapter` เปิด `httpx.Client` ใหม่ทุกคำสั่ง + ขาด recovery เมื่อ `TransportError`; จุด trail ใช้ `iloc[-2]` ตรงๆ | ใช้ persistent `self._client` + retry `1` รอบเมื่อ `httpx.TransportError` (ปลอดภัยด้วย `newClientOrderId`) ทั้ง `binance.py` และ `binance_data.py` + ใช้ `_latest_closed_index()` ตอน trailing stop | **Fixed** |
| **`BUG-017e`** | **Low (Caught Live)** | Log สดหลังสลับ `RULE_ONLY` ฟ้อง `record_regime failed: violates check constraint "regime_snapshots_source_check"` เพราะส่ง `source="RULE_ONLY"` แทน `'RULE_PROXY'` | แก้เป็น `RegimeSnapshot(source="RULE_PROXY")` พร้อมแนบ `metrics` (`timeframe`, `spread_1d_pct`, `spread_4h_pct`, `adx4h`, `adx1d`) ให้ตรง schema | **Fixed** |

---

### 4. หลักฐานยืนยันผลหลังแก้ (Verification Evidence)
- **Automated Tests:** `bot/.venv/bin/pytest -q bot/tests` → **`52 passed in 1.52s`** (รวม regression tests สำหรับ `BUG-016` และ `BUG-017a..e` ใน `test_binance_adapter.py`, `test_topk_m5a.py`, `test_logic_audit_fixes.py`)
- **Pre-flight & Readiness:** `open_positions: 0`, `open_orders: 0` | `check_setup.py` → **`5/5 [OK]`** (`virtual_cap=\$100.00`)
- **Live Server `hbot-sg-01` (commit `d7b0734`, Auto-Deploy Cron rebuilt & started):**
  - Startup Log: `Starting hbot loop | venue=binance | mode=testnet | tf=1h | ai=RULE_ONLY | adaptive=STATIC | equity=\$100.00 (cap=\$100.00)`
  - รอบสแกนแรกจบใน **`~10 วินาที`** (`17:35:52` → `17:36:02 UTC`)
  - **`WARNING` / `ERROR`:** **`0` รายการ** | **การเรียก Gemini:** **`0` ครั้ง**
  - **RAM ตอนนิ่งหลัง boot:** **`89.36 MiB / 512 MiB`** *(หมายเหตุ: ช่วงที่รัน `docker exec python` ตรวจ DB ซ้อนขึ้นชั่วคราวเป็น `150.7 MiB`)*
  - **`TopK` และ `Regimes` สด:** `TopK=['AVAX', 'DOT']` — ทั้งคู่เป็น `TRENDING_DOWN` ตรงตามกฎ (ไม่โดน Gemini override แล้ว)
  - **Supabase `regime_snapshots`:** บันทึกแถวใหม่สำเร็จครบ (`source='RULE_PROXY'`, `metrics_json` เช่น `DOT: adx1d=28.5, spread_1d_pct=-12.801`, `XRP: adx1d=24.9`, `DOGE: adx1d=20.2`)

---

### 5. ขอบเขตใบรับรอง & Checklist ก่อนทำ `AUDIT-002` (Stage 1 `\$100` Mainnet)
> [!IMPORTANT]
> ใบรับรอง **`AUDIT-001`** ครอบคลุม **Stage 0 (Binance Demo `0฿`)** เท่านั้น **ห้ามข้ามไปเปิดเงินจริงจนกว่าจะครบทุกข้อด้านล่างและผ่าน `AUDIT-002`:**

- [ ] **Stage 0 Demo Gate (`EXP-013`):** รันเก็บไม้จริงบน Demo อย่างน้อย **5–10 ไม้** (`2–4` สัปดาห์) โดยไม่มีบั๊ก lifecycle (`GTX` → `STOP_MARKET` → `TP1` → BE `+0.10%` → Chandelier Trail) และเทียบยอด PnL/Fee ใน Supabase ตรงกับ Binance Demo `/fapi/v1/userTrades`
- [ ] **Risk Adjustment Audit (หากใช้ `Risk 2.0%`):** ตรวจ diff การปลดเพดาน `0.015` ใน `bot/src/hbot/risk.py` (line 96), การปรับ `EQUITY_FLOOR_USD` (`\$65–\$70`) และ `DAILY_LOSS_LIMIT_PCT=0.06`
- [ ] **Mainnet API Security Check (`binance.bh`):** เปิดเฉพาะ **`Enable Futures`** + IP Whitelist **`35.198.212.16`** (**ห้ามเปิด Withdraw เด็ดขาด**), ตั้ง `EXCHANGE_MODE=mainnet` และ **`EQUITY_CAP_USD=0.0`**
- [ ] **Secondary Known Limitations Check:** ตรวจสถานะ `KNOWN-001` (Lighter skeleton) และ `KNOWN-002` (Hyperliquid Live Sync) — ไม่มีผลต่อ Binance แต่ห้ามสลับ venue โดยไม่ตรวจก่อน
- [ ] **Carbon Audit Sign-Off:** สลับโมเดลเป็น **`Gemini Carbon (High)`** ตรวจซ้ำก่อนใส่คีย์ Mainnet และบันทึกผลเป็น `AUDIT-002` ในไฟล์นี้
