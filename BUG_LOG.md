# บันทึกบั๊ก ปัญหาที่พบ และบทเรียนการทดสอบกลยุทธ์ (Bug & Audit Log)

> ไฟล์ติดตามบั๊กโค้ด ข้อจำกัดที่ยังไม่ปิด และประวัติกลยุทธ์ที่ทดสอบไม่ผ่าน เพื่อไม่ให้พลาดซ้ำ  
> อัปเดตล่าสุด: 2027-01-01

---

## 1. บั๊กโค้ดที่เจอและแก้ไขแล้ว (Fixed Bugs)

| ID | ไฟล์ / โมดูล | อาการ & ผลกระทบ | สาเหตุ | การแก้ไข & ตัวกันซ้ำ | สถานะ |
|---|---|---|---|---|---|
| **`BUG-001`** | `bot/src/hbot/backtest/engine.py` | ผล `IN_SAMPLE` (180d) ของ `htf_donchian_runner` พองเกินจริงไป **+\$37.29** (`IS + OOS != FULL`) | เมื่อมีโพซิชันค้างตอนตัดจบหน้าต่าง `IN_SAMPLE` โค้ดใช้ `df.iloc[-1]` (ราคาวันสุดท้ายของทั้ง dataset `2027-01-01`) แทนราคาแท่งสุดท้าย `<= end_ms` (`2026-11-08`) | แก้ให้เลือก `max(sym_map.keys())` จากแท่งในหน้าต่างที่ระบุเท่านั้น + เพิ่ม Unit Test `test_end_of_test_uses_last_bar_in_window_not_future_df_tail` | **Fixed** |
| **`BUG-002`** | `dashboard/src/App.tsx` | TypeScript build แดง (`TS18047: 'supabase' is possibly 'null'`) | เรียกใช้ `supabase` ตรง ๆ ใน Closure ของ `async loadAll()` หลัง Narrow อยู่นอก Closure | เก็บใส่ตัวแปร `const sb = supabase;` ก่อนสร้าง `loadAll()` และป้องกัน `onSignOut` ด้วย optional chaining | **Fixed** |
| **`BUG-003`** | `bot/tests/test_risk.py`, `test_backtest.py` | Test ตก 4 ข้อหลังอัปเกรด Default `timeframe="15m"` และ Banker's rounding | `round_price_sigfigs(59.6815, 2)` ได้ `59.681` ตาม IEEE-754 float และ `min_sl_pct` ของ `15m` ขึ้นเป็น `0.60%` ทำให้เทสเก่าที่ใช้ `0.50%` โดนบล็อก | ปรับเทส `5m` ให้ระบุ `Settings(timeframe="5m")` ชัดเจน และอัปเดตเทส `15m` Lighter เป็น `sl_pct=0.008` | **Fixed** |
| **`BUG-004`** | `dashboard/public/` | คำสั่ง `cp reports/backtest_arena_latest.json ../dashboard/public/` ล้มเหลว | ยังไม่ได้สร้างโฟลเดอร์ `dashboard/public/` | `mkdir -p dashboard/public` ก่อนคัดลอกรายงาน | **Fixed** |
| **`BUG-005`** | `bot/pyproject.toml` | `pytest-asyncio` แจ้ง DeprecationWarning เรื่อง `asyncio_default_fixture_loop_scope` | ยังไม่ได้ระบุค่า default loop scope ใน `[tool.pytest.ini_options]` | เพิ่ม `asyncio_default_fixture_loop_scope = "function"` | **Fixed** |
| **`BUG-006`** | `bot/src/hbot/config.py`, `bot/.env.example`, `supabase/`, `worker/src/index.ts` | ตัวแปร `.env` `SYMBOLS` และ `ACTIVE_STRATEGIES` ไม่ถูกอ่าน (ถูกข้ามเงียบ ๆ เพราะชื่อฟิลด์เป็น `symbols_raw` / `active_strategies_raw` ร่วมกับ `extra="ignore"`), ค่า default ใน `.env.example` / SQL ยังค้างเป็น Round 1/2, และ `supabaseHeaders` ใน Worker ส่ง `Authorization: Bearer sb_secret_...` ซึ่ง PostgREST ไม่รองรับ | ไม่ได้กำหนด `AliasChoices` และ `populate_by_name=True` ใน `Settings`, และไม่ได้อัปเดต default SQL/example หลัง Round 3/4 | เพิ่ม `AliasChoices` + `populate_by_name=True`, อัปเดต default เป็น `1h` / `APPROVAL_REQUIRED` / `h1_pullback_cta,h1_donchian_48`, ข้าม header `Authorization: Bearer` เมื่อคีย์ขึ้นต้นด้วย `sb_secret_` + เพิ่ม Unit Test `test_env_aliases_bind_symbols_and_active_strategies` | **Fixed** |
| **`BUG-007`** | `bot/src/hbot/config.py`, `bot/src/hbot/ai/gemini_client.py`, `bot/.env`, `bot/.env.example` | Google API ตอบ `404 NOT_FOUND` สำหรับทั้ง `gemini-2.5-flash` และ `gemini-2.5-pro` (เลิกให้บริการสำหรับคีย์ผู้ใช้ใหม่) และโมเดลตระกูล `gemini-3.x-flash` อาจมี `503 UNAVAILABLE` เป็นช่วง ๆ | ค่าโมเดลเริ่มต้นยังเป็น `gemini-2.5-*`, ไม่มี fallback chain และไม่มีตัวตัด markdown fence ` ```json ... ``` ` ก่อน `json.loads` | อัปเกรดเป็น `gemini-3.8-flash` (Tier 2/3) + `gemini-3.5-flash-lite` (Tier 1 & fallback), เพิ่ม `AI_TIMEOUT_SEC=6.0`, เพิ่ม `_parse_json_text()` + fallback chain ใน `_call_json()` + Unit Test `test_call_json_falls_back_and_strips_markdown_fence` | **Fixed** |
| **`BUG-008`** | `bot/src/hbot/ai/gemini_client.py`, `bot/src/hbot/runner.py`, `bot/src/hbot/config.py`, `bot/.env` | บอทส่ง Heartbeat รอบแรกช้า (~60–90 วิ) ทำให้ `/status` ใน Telegram แจ้ง `🔴 OFFLINE` ช่วงเริ่มรัน | `google-genai` retry อัตโนมัติเมื่อเจอ `503` บน `gemini-3.8-flash`, `with ThreadPoolExecutor(...)` รอ `shutdown(wait=True)` ทำให้บล็อกแม้เกิน timeout, และ `upsert_heartbeat` ถูกเรียกเฉพาะท้าย `run_cycle` | ตั้ง `HttpOptions(timeout=..., retry_options=HttpRetryOptions(attempts=1))`, ใช้ `pool.shutdown(wait=False, cancel_futures=True)`, สลับ primary เป็น `gemini-3.5-flash-lite` (fallback `gemini-3.8-flash`), ส่ง startup heartbeat ทันทีก่อนรีเฟรช Regime + Unit Test `test_call_json_timeout_returns_promptly_without_blocking` | **Fixed** |

---

## 2. ข้อจำกัดที่ยังเปิดอยู่ (Open Known Limitations)

| ID | ไฟล์ / โมดูล | รายละเอียด | แผนแก้ไข | สถานะ |
|---|---|---|---|---|
| **`KNOWN-001`** | `bot/src/hbot/adapters/lighter.py` | Adapter ของ **Lighter 0% Fee** ยังเป็นโครงสร้างเชื่อมต่อ (skeleton) — ยังไม่ได้ผูก `market_index` จริงและทดสอบเซ็นด้วย `SignerClient` บน Lighter Testnet | เมื่อพี่สร้าง Lighter Testnet Wallet + API Key แล้ว ค่อยติดตั้ง `.[lighter]` ผูก `market_index` และทดสอบยิงออเดอร์จริงบน Testnet | **Open** |

---

## 3. บันทึกผลการทดสอบกลยุทธ์แบบตรงไปตรงมา (Empirical Strategy Audit Log)

| รอบ | กลยุทธ์ / Timeframe | ช่วงข้อมูล | ผลจริง (Hyperliquid vs Lighter 0%) | สรุปบทเรียน |
|---|---|---|---|---|
| **`STRAT-R1`** | `5m / 15m` Scalp (`vwap_pullback`, `micro_breakout`, `liquidity_sweep`) | 17 วัน (`2026-12-15` → `2027-01-01`) | `combined`: **-\$20.21** (Fee **\$16.56** = ~82% ของยอดขาดทุน, PF `0.72`, ชน Floor \$80) | **ไม่ผ่าน** — เทรดถี่เกิน (~9 ไม้/วัน) โดนค่า Fee + Noise 5m + Time Stop 60m ตัดจบไว |
| **`STRAT-R2`** | `15m + 1h/4h` Intraday (`htf_donchian_runner`, `htf_deep_pullback`) | 52 วัน (ดูดี) → **ขยายเป็น 180 วัน (6 เดือน)** (`2026-07-05` → `2027-01-01`) | หลังแก้ `BUG-001`: `htf_donchian_runner` 180d **-\$9.55 HL** (Fee \$16.42, PF `0.91`) / **+\$1.92 Lighter** (PF `1.02`), แพ้ติดสุด 8 ไม้; `htf_deep_pullback` ชน Floor -20% ใน ก.ค. 2026 | **ไม่ผ่าน Stage 0** — 52 วันบังเอิญเข้าทางเทรนด์ ก.ค./ก.ย./พ.ย. Sideway โดนแกว่ง + ค่า Fee กิน; บน \$300 (10,000฿) จ่ายค่า Fee ถึง \$49.33/6 เดือน |
| **`STRAT-R3`** | `1h + 4h/1d` CTA Trend (`h1_pullback_cta`, `h1_donchian_48` + Chandelier Trail) | **365 วัน (1 ปีเต็ม)** (`2026-01-01` → `2027-01-01`, `255d IS` / `110d UNTOUCHED OOS`) | **`h1_pullback_cta`**: HL **+\$24.53 (+24.53%, PF 1.35, OOS +8.23% PF 1.38, 8/12 เดือนบวก)** / Lighter 0% **+\$28.24 (+28.24%, PF 1.41, OOS +9.28% PF 1.44, 8/12 เดือนบวก)**; **`round3_combined`**: HL **+\$36.98 (+36.98%, PF 1.36, OOS +8.71% PF 1.29)** / Lighter **+\$42.83 (+42.83%, PF 1.42, OOS +10.09% PF 1.35)**; *Stage 2 (\$300 / 10,000฿)* `h1_pullback_cta`: HL **+\$74.03** / Lighter **+\$85.23** (ไม่ชน Floor -20% ทั้งปี) | **ผ่าน Stage 0 รอบ Backtest!** — ลดค่า Fee เหลือแค่ **\$4.38/ปี** (ทุน \$100) จากเดิม \$16.56/17 วัน; พร้อมขึ้นทดสอบ **Hyperliquid Testnet** (2–4 สัปดาห์) ควบคู่ Gemini AI Filter — ข้อควรระวัง: ช่วงแพ้ติดสุดยังอยู่ที่ **8 ไม้** และ ก.ค./ก.ย./ต.ค. มีขาดทุนติดกัน (-5% ถึง -12.8% DD) |
