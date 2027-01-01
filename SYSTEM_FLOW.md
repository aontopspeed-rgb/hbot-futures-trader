# แผนผังการทำงานและคู่มือปรับจูนระบบ (System Flow & Tuning Guide)

> **อัปเดตล่าสุด:** 2027-01-02  
> **Baseline ปัจจุบัน:** Round 3 CTA + **`U8_NoADA` (`ETH,SOL,BNB,AVAX,LINK,DOGE,XRP,DOT`) + `Top-2 Daily Trend Scanner` + `M5a` (`Donchian ADX>=22`, `COOLDOWN_MINUTES=1440`)** — รัน 24/7 บน GCP Singapore (`hbot-sg-01`, **Stage 0 — Binance Demo Futures `testnet` @ `https://demo-fapi.binance.com`, `ADAPTIVE_MODE=STATIC`, `AI_MODE=RULE_ONLY` *(สลับ `AI_HYBRID` ได้)*, `EQUITY_CAP_USD=100.0`**)

เอกสารนี้สรุปโฟลว์การทำงานจริงจากโค้ดปัจจุบัน แผนผังไฟล์ที่ใช้งานจริง vs ของเก่า ตารางปรับจูนระบบแบบเร็ว และข้อสังเกตที่ควรรู้ก่อนแก้โค้ดหรือขึ้นเงินจริง *(ถ้าอยากอ่านเฉพาะเงื่อนไขเข้า-ออกไม้แบบจบในหน้าเดียว ดู [BOT_LOGIC.md](BOT_LOGIC.md))*

---

## 1. ภาพรวมสถาปัตยกรรมทั้งระบบ (End-to-End Architecture)

```mermaid
flowchart TD
    subgraph User["ผู้ใช้และหน้าควบคุม"]
        TG["Telegram (@aon_hbot_2027_bot)"]
        DASH["Cloudflare Pages Dashboard (hbot-dashboard.pages.dev)"]
    end

    subgraph Edge["Cloudflare Edge"]
        WORKER["Cloudflare Worker (hbot-control-worker) - Webhook /telegram และ Watchdog Cron ทุก 5 นาที"]
    end

    subgraph Data["ฐานข้อมูลกลาง"]
        SB["Supabase Free Org Singapore (hbot-futures-testnet) - 11 ตาราง, RLS, Realtime"]
    end

    subgraph VM["GCP Singapore VM (hbot-sg-01 / asia-southeast1-a)"]
        BOT["Docker hyperliquid-hbot (bot/src/hbot/runner.py ลูป 60 วิ)"]
        CRON["Cron ทุก 5 นาที (bot/scripts/auto_update_gcp.sh)"]
    end

    subgraph External["บริการภายนอก"]
        HL["Binance Demo/Mainnet USD-M Futures (หลัก) + Hyperliquid/Lighter (สำรอง)"]
        AI["Gemini API (gemini-3.5-flash-lite, fallback gemini-3.8-flash)"]
        GH["GitHub Private Repo (Read-Only Deploy Key: hbot-sg-01-readonly)"]
    end

    DEV["Antigravity (Cloud หรือ Mac)"] -->|"git push origin main"| GH
    GH -->|"git fetch / merge --ff-only"| CRON
    CRON -->|"rebuild + check_setup.py (เฉพาะเมื่อ bot/ เปลี่ยน)"| BOT

    TG -->|"POST /telegram"| WORKER
    WORKER -->|"คิวคำสั่ง bot_commands / อ่าน bot_heartbeat"| SB
    WORKER -->|"แจ้งเตือน Watchdog (ออฟไลน์เกิน 240 วิ, คูลดาวน์ 15 นาที)"| TG
    DASH <-->|"Supabase Auth + RLS + Realtime"| SB

    BOT <-->|"อ่าน bot_config, bot_commands และบันทึกข้อมูล"| SB
    BOT <-->|"ดึงแท่งเทียน / ราคาสด / Funding / ส่งออเดอร์"| HL
    BOT <-->|"Regime Detection และ Tactical AI Plan"| AI
    BOT -->|"แจ้งเตือนเข้า-ออกไม้และ Auto-Deploy"| TG
```

**โฟลว์ Auto-Deploy ขึ้น GCP Singapore:**
1. แก้โค้ดจาก Antigravity (Cloud หรือ Mac) แล้ว `git push origin main`
2. Cron บน `hbot-sg-01` รัน `bot/scripts/auto_update_gcp.sh` ทุก 5 นาที (`*/5 * * * *`) ผ่าน Read-Only Deploy Key `hbot-sg-01-readonly`
3. สคริปต์รัน `git merge --ff-only origin/main` โดยไม่แตะ `bot/.env`, `bot/data/` และ `bot/reports/`
4. ถ้าไฟล์ที่เปลี่ยนตรงเงื่อนไข `bot/(src/|scripts/|pyproject.toml|Dockerfile|docker-compose.yml)` จะรัน `sudo docker compose up -d --build`, เช็ก `scripts/check_setup.py` และยิงแจ้งเตือน Telegram
5. ถ้าแก้เฉพาะเอกสาร (`.md`), `dashboard/`, `worker/` หรือ `supabase/` จะดึงไฟล์อย่างเดียว **ไม่ rebuild / ไม่รีสตาร์ตบอท**

**Cron สรุปข่าว & พอร์ตรายสัปดาห์ (Read-Only):**
- รันทุกวันจันทร์ `08:00 น.` เวลาไทย (`0 1 * * 1` UTC) บน `hbot-sg-01`: `bot/scripts/weekly_macro_brief.py` (log `/home/tanapol/hbot_macro_brief.log`)
- ดึงปฏิทินข่าวแดงสหรัฐฯ (`FOMC`/`CPI`/`NFP`), Crypto Fear & Greed, พาดหัว Cointelegraph + Google News RSS (สรุปภาษาไทยผ่าน Gemini พร้อม Fallback), และสรุปพอร์ตจาก Supabase ส่งตรงเข้า Telegram **`@aon_hbot_2027_bot`** โดยไม่แตะลอจิกเทรดและไม่ใช้โควตา Antigravity

---

## 2. โฟลว์ลูปหลักของบอททุก 60 วินาที (`bot/src/hbot/runner.py` → `run_cycle`)

```mermaid
flowchart TD
    S0["เริ่มรอบ (poll-sec = 60 วิ)"] --> S1["1. Rollover รายวัน UTC และคำนวณ Drawdown (dd_pct)"]
    S1 --> S2["2. sync_config_and_commands (อ่าน bot_config และคำสั่ง PENDING)"]
    S2 --> S3["3. Startup Heartbeat ทันทีในรอบแรก (กันสถานะ OFFLINE)"]
    S3 --> S4["4. ดึงราคา mids, Funding และแท่งเทียน 1h / 4h / 1d"]
    S4 --> S5["5. อัปเดต Market Regime (RULE_ONLY คำนวณจากกฎทุกรอบ / AI_HYBRID เรียก Gemini ทุก 120 นาที)"]
    S5 --> S6["6. จัดการโพซิชันที่เปิดอยู่ (Binance/Paper: SL/BE, TP1 45%, TP2, TimeStop, ATR Trail)"]
    S6 --> S7["7. ประเมินไม้ Shadow ที่ครบ 12 แท่ง (shadow_evaluations)"]
    S7 --> S8["8. บันทึก bot_heartbeat และ equity_snapshots ลง Supabase"]
    S8 --> S9{"9. มีแท่ง 1h ปิดใหม่หรือไม่?"}
    S9 -->|"ไม่มี"| END_SKIP["จบกรอบ รอรอบ 60 วิถัดไป"]
    S9 -->|"มีแท่งใหม่"| S10{"10. RiskManager.check_can_open"}
    S10 -->|"ไม่ผ่าน (Pause/Kill/Floor/DailyLoss/Cooldown/มีไม้ค้าง)"| END_SKIP
    S10 -->|"ผ่าน"| S11["11. กรอง 1d Macro Gate แล้วคัด Top-2 จาก U8_NoADA สแกนด้วยกลยุทธ์ที่ตรง Regime"]
    S11 --> S12{"พบสัญญาณหรือไม่?"}
    S12 -->|"ไม่พบ"| END_SKIP
    S12 -->|"เลือกตัว score สูงสุด"| S13["12. AdaptiveScaler (ปรับ risk_mult, sl_mult_adj, trail_mult_adj)"]
    S13 --> S14{"13. ai_mode == AI_HYBRID?"}
    S14 -->|"RULE_ONLY"| S16["14. RiskManager.compute_position_size"]
    S14 -->|"AI_HYBRID"| S15["TacticalAiTrader (Gemini ตัดสิน ENTER หรือ SKIP)"]
    S15 -->|"SKIP / Timeout fail-safe"| LOG_SH["บันทึก ai_decisions + คิว ShadowTracker + แจ้ง Telegram"]
    S15 -->|"ENTER (clamp risk และ trail)"| S16
    S16 -->|"ไม่ผ่านเกณฑ์ SL / Notional / Margin"| END_SKIP
    S16 -->|"ผ่าน"| S17["15. adapter.open_position + บันทึก positions และ ai_decisions + แจ้ง Telegram"]
```

**สรุปลำดับขั้นตอนสำคัญใน `runner.py`:**
1. **UTC daily rollover & Drawdown**: รีเซ็ต `day_start_equity` / `daily_pnl` เมื่อข้ามวัน UTC และอัปเดต `peak_equity` / `dd_pct`
2. **`sync_config_and_commands()`**: ดึง `ai_mode`, `adaptive_mode`, `is_paused`, `kill_switch` จาก `bot_config` และเคลียร์คิว `bot_commands` ที่เป็น `PENDING` (`PAUSE`, `RESUME`, `KILL`, `MODE_HYBRID`, `MODE_RULE`)
3. **Startup heartbeat**: ส่ง heartbeat ทันทีตั้งแต่รอบแรก (`last_regime_refresh_ts == 0.0`) ตามการแก้ `BUG-008`
4. **`_fetch_datasets()`**: ดึงราคาสด `mids`, `asset_ctxs` (`funding`) ผ่าน persistent keep-alive `httpx.Client` (cache server time offset `60s`, แก้ `BUG-016a`) และแท่งเทียน `1h` (`14` วัน) + **`4h` รอบเดียว (`200` วัน = `1,200` แท่ง)** เพื่อสร้าง `4h` context และ resample เป็น `1d` พร้อม `adx14_1d`, `ema50_slope5d_1d`, `trend_strength_1d`
5. **Refresh Market Regime**: ในโหมด `RULE_ONLY` คำนวณ `detect_rule_regime_from_row()` ทุกรอบ (**ไม่เรียก Gemini**, บันทึก `RegimeSnapshot(source="RULE_PROXY")` ลง Supabase ทุก `120` นาที); ในโหมด `AI_HYBRID` ใช้ `GeminiBrain.detect_regime()` ทุก `120` นาที
6. **จัดการโพซิชันค้าง**: `BinanceFuturesAdapter` / `PaperAdapter` จัดการ SL/BE → TP1 (`45%`, เลื่อน SL กันทุน `Entry ± 0.10%`) → TP2 → Time Stop (ปิดไว้เมื่อค่าเป็น `0`) → Chandelier ATR Trailing Stop (`2.3x ATR`)
7. **ประเมิน Shadow Trades**: `ShadowTracker.evaluate_due()` เช็กสัญญาณที่ AI เคยปัดทิ้งเมื่อผ่านไปครบ 12 แท่ง แล้วบันทึกลง `shadow_evaluations`
8. **ส่ง Telemetry**: อัปเดต `bot_heartbeat` และเพิ่มแถว `equity_snapshots`
9. **Synchronized New-Bar Gate (`BUG-016b`)**: `_find_synchronized_closed_indices()` ยืนยันว่าทุกเหรียญใน `U8_NoADA` ปิดแท่ง `1h` ตรง `close_time_ms` เดียวกันก่อน (กันการเทียบข้ามชั่วโมง) หากยังไม่ครบจะรอ poll ถัดไป
10. **Pre-trade Risk Gate (`RiskManager.check_can_open`)**: กัน Kill Switch, Paused, Equity Floor (`$80`), Max Open Positions (`1`), Daily Loss Limit (`-3%`), และ Consecutive Loss Cooldown (แพ้ติด `3` ไม้ พัก **`1440` นาที = `24 ชม.`**)
11. **`Top-2` Daily Scanner + สแกนสัญญาณ**: `filter_eligible_symbols_at_rows()` กรอง `ADX14_1d >= 20`, `|spread_1d| >= 1.0%`, `EMA50_slope5d_1d` ตรงทิศ และจัดอันดับ `trend_strength_1d` คัด **`Top-2`** ตัวนำเทรนด์ แล้วสแกนด้วย `h1_pullback_cta` & `h1_donchian_48` (`DONCHIAN_MIN_ADX_4H=22.0`) หาก `adaptive_mode != "STATIC"` คูณน้ำหนัก Bandit แล้วเลือกสัญญาณ `score` สูงสุด
12. **Adaptive Layer 1–2 (`AdaptiveScaler`)**: ปรับ `risk_mult` (`0.35–1.25`), `sl_mult_adj` (`0.92–1.15`), `trail_mult_adj` (`0.92–1.15`) จาก Drawdown, สถิติแพ้ติด, Recent Win Rate และ `atr_pct_rank_4h`
13. **Adaptive Layer 3 (`TacticalAiTrader`, เฉพาะ `AI_HYBRID`)**: Gemini ประเมิน `ENTER`/`SKIP` พร้อมค่าที่ clamp ในกรอบปลอดภัย (`risk_multiplier` `0.50–1.25`, `trail_atr_mult` `1.8–3.2`) ถ้า `SKIP` จะบันทึก `ai_decisions`, ส่งเข้า `ShadowTracker`, แจ้ง Telegram แล้วจบกรอบ
14. **Position Sizing (`RiskManager.compute_position_size`)**: บังคับกรอบ SL ของ `1h` (`0.8%–6.0%`), risk clamp แข็ง (`0.3%–1.5%`), Notional ไม่เกิน `min(raw, $250, equity * leverage * 0.65)`, Margin ไม่เกิน `70%` ของ Equity, ปัดทศนิยมตาม `szDecimals`, แบ่ง TP1 (`45%`) / TP2 (`55%`)
15. **ส่งออเดอร์ (`adapter.open_position`)**: บันทึก `positions` และ `ai_decisions` (`executed=True`) พร้อมแจ้งเตือน Telegram
16. **ตอนปิดไม้ (`_close_active_position`)**: อัปเดต `positions` เป็น `CLOSED`, บันทึก `trades`, อัปเดต `daily_pnl`, `recent_outcomes`, `bandit.record_live()`, `consec_losses`/`cooldown_until` และแจ้ง Telegram

---

## 3. แผนผังไฟล์โค้ดทั้งหมด — ใช้งานจริง vs ของเก่า (Code Map: Active vs Legacy)

### 3.1 Active Bot Engine (`bot/src/hbot/`)

| ไฟล์ | หน้าที่หลัก |
|---|---|
| `bot/src/hbot/runner.py` | ลูปหลัก `TradingBotRunner`, คำสั่งจาก Supabase, จัดการโพซิชัน Paper และเชื่อมต่อทุกโมดูล |
| `bot/src/hbot/config.py` | ค่าคอนฟิก `Settings` (Env + Defaults), กรอบทุน/ความเสี่ยง, Fee Profile และชื่อโมเดล Gemini |
| `bot/src/hbot/risk.py` | `RiskManager` คุมทุน, Circuit Breakers, ปัดราคา/ไซส์ตาม `szDecimals`, แบ่งไม้ TP1/TP2 |
| `bot/src/hbot/models.py` | Dataclasses / Enums กลาง (`Regime`, `Side`, `Signal`, `Position`, `TradeRecord`, `AIDecision`, `ShadowEval`) |
| `bot/src/hbot/indicators.py` | คำนวณ EMA/ATR/ADX/RSI, Resample `4h -> 1d` และ Alignment ข้าม Timeframe |
| `bot/src/hbot/strategies/registry.py` | ทะเบียนกลยุทธ์ `ALL_STRATEGIES` และฟังก์ชัน `detect_rule_regime_from_row()` |
| `bot/src/hbot/strategies/h1_pullback_cta.py` | **[ใช้งานจริง R3]** ย่อแตะ EMA50 ในเทรนด์ `1d+4h` (`MAKER_LIMIT`, TP1 `1.8R`, `SL 1.8x ATR`) |
| `bot/src/hbot/strategies/h1_donchian_48.py` | **[ใช้งานจริง R3]** ทะลุกรอบ Donchian 48h พร้อมโวลุ่ม (`TAKER_MARKET`, TP1 `1.8R`, `SL 2.2x ATR`) |
| `bot/src/hbot/adaptive/playbook.py` | `DynamicPlaybook` (กรอบแข็ง Pydantic) + `AdaptiveScaler` (ปรับเสี่ยง/SL/Trail ตาม DD และ Vol) |
| `bot/src/hbot/adaptive/bandit.py` | `StrategyBanditAllocator` ปรับน้ำหนักกลยุทธ์จาก rolling PF (พัก shadow-only หรือบูสต์ `1.25x`) |
| `bot/src/hbot/adaptive/tactical_ai.py` | `TacticalAiTrader` เรียก Gemini ตัดสิน `ENTER`/`SKIP` และ clamp พารามิเตอร์รายไม้ |
| `bot/src/hbot/adaptive/meta_coach.py` | `MetaCoach` เสนอ Playbook ใหม่และตรวจผ่าน Walk-Forward Backtest Gate |
| `bot/src/hbot/ai/gemini_client.py` | `GeminiBrain` ตัวเชื่อม Google GenAI, JSON parser, fallback chain และ timeout ไม่บล็อก |
| `bot/src/hbot/ai/shadow_tracker.py` | `ShadowTracker` จำลอง What-If ไม้ที่ AI สั่ง `SKIP` เพื่อเทียบผลย้อนหลัง |
| `bot/src/hbot/adapters/base.py` | Interface กลางสำหรับ Exchange Adapter |
| `bot/src/hbot/adapters/paper.py` | **[โหมดจำลอง Paper / Backtest]** จำลองเทรดบนราคาสด + Fee/Slippage จริง |
| `bot/src/hbot/adapters/binance.py` | **[ใช้งานจริง Stage 0 Demo / พร้อมขึ้น Mainnet]** Adapter สำหรับ Binance USDⓈ-M Futures (`GTX` Post-Only, `/fapi/v1/algoOrder` `STOP_MARKET`, TP1/TP2 `reduceOnly`, BE + Chandelier Trail, `userTrades` reconcile, `-2021` safety guard) |
| `bot/src/hbot/adapters/hyperliquid.py` | Adapter สำหรับ Hyperliquid Testnet / Mainnet (ยังไม่มี Live Sync loop — ดู `KNOWN-002`) |
| `bot/src/hbot/adapters/lighter.py` | โครง skeleton สำหรับ Lighter 0% Fee (ดู `KNOWN-001` ใน `BUG_LOG.md`) |
| `bot/src/hbot/data/binance_data.py` | ดึง `exchangeInfo`, `premiumIndex` (Mark/Funding), และ `klines` สดจาก Binance USDⓈ-M Futures (พร้อม fallback `data-api.binance.vision` เมื่อติด HTTP 451) |
| `bot/src/hbot/data/hyperliquid_data.py` | ดึงแท่งเทียน, `allMids`, และ Funding/Context สดจาก Hyperliquid Public API |
| `bot/src/hbot/data/historical_data.py` | โหลด/แคชข้อมูลย้อนหลังสำหรับ Backtest |
| `bot/src/hbot/integrations/supabase_store.py` | ซิงก์ config, commands, heartbeat, equity, regime, positions, trades, ai_decisions, shadow |
| `bot/src/hbot/integrations/telegram_notify.py` | ยิงแจ้งเตือนเข้า Telegram โดยตรงจากฝั่ง Python Bot |

### 3.2 Legacy Strategies (Round 1–2 — ไม่ได้เปิดใช้งานปัจจุบัน อย่าเผลอไปแก้ผิดไฟล์)

| ไฟล์ | รอบเดิม / Timeframe | หมายเหตุ |
|---|---|---|
| `bot/src/hbot/strategies/vwap_pullback.py` | R1 (`5m/15m`) | ไม่ผ่านทดสอบ (ค่า Fee สูง) — เก็บไว้เป็นอ้างอิง |
| `bot/src/hbot/strategies/micro_breakout.py` | R1 (`5m/15m`) | ไม่ผ่านทดสอบ — เก็บไว้เป็นอ้างอิง |
| `bot/src/hbot/strategies/liquidity_sweep.py` | R1 (`5m/15m`) | ไม่ผ่านทดสอบ — เก็บไว้เป็นอ้างอิง |
| `bot/src/hbot/strategies/htf_deep_pullback.py` | R2 (`15m + 1h/4h`) | ไม่ผ่าน 180d Stress Test — เก็บไว้เป็นอ้างอิง |
| `bot/src/hbot/strategies/htf_donchian_runner.py` | R2 (`15m + 1h/4h`) | ไม่ผ่าน 180d Stress Test — เก็บไว้เป็นอ้างอิง |

### 3.3 Backtest, Tests & Ops Scripts

| โฟลเดอร์ / ไฟล์ | หน้าที่ |
|---|---|
| `bot/src/hbot/backtest/engine.py` | `WalkForwardBacktester` (รวม Fee, Slippage, Funding, Partial TP, Chandelier Trail) |
| `bot/src/hbot/backtest/arena.py` | เทียบผล Dual-Venue (`Hyperliquid` vs `Lighter 0%`) |
| `bot/src/hbot/backtest/stress_180d.py` | Stress Test 180 วัน (Round 2) |
| `bot/src/hbot/backtest/stress_365d.py` | Stress Test 365 วัน (`255d IS` / `110d OOS`) สำหรับ Round 3 CTA |
| `bot/src/hbot/backtest/compare_adaptive.py` | เปรียบเทียบโหมด Static vs Adaptive |
| `bot/tests/test_adaptive.py` | เทสต์ Playbook bounds, AdaptiveScaler, Bandit, MetaCoach Gate |
| `bot/tests/test_backtest.py` | เทสต์ Backtest engine และกัน look-ahead bias (`BUG-001`) |
| `bot/tests/test_gemini_client.py` | เทสต์ fallback chain, markdown fence stripping, timeout ไม่บล็อก |
| `bot/tests/test_historical_data.py` | เทสต์การดึง/แคชข้อมูลย้อนหลัง |
| `bot/tests/test_indicators.py` | เทสต์อินดิเคเตอร์และการ align ข้าม TF |
| `bot/tests/test_risk.py` | เทสต์ RiskManager, SL floors, `.env` alias (`BUG-006`) |
| `bot/tests/test_strategies.py` | เทสต์สัญญาณกลยุทธ์ |
| `bot/scripts/check_setup.py` | ตรวจความพร้อม Environment (Supabase, Hyperliquid, Gemini, Telegram) |
| `bot/scripts/gcp_vm_bootstrap.sh` | สคริปต์ตั้งค่า VM GCP ครั้งแรก (1 GB swapfile + Docker + start) |
| `bot/scripts/auto_update_gcp.sh` | สคริปต์ Auto-Deploy ผ่าน Cron ทุก 5 นาทีบน `hbot-sg-01` |
| `bot/Dockerfile`, `bot/docker-compose.yml` | กำหนด image, `mem_limit: 512m`, bind-mount `./data` และ `./reports` |

### 3.4 ส่วนประกอบภายนอก & Supabase 11 ตาราง

| ส่วนประกอบ / ไฟล์ | หน้าที่ |
|---|---|
| `worker/src/index.ts` | Cloudflare Worker: Webhook `/telegram`, Watchdog Cron `*/5 * * * *`, endpoint `/health` |
| `worker/wrangler.toml` | คอนฟิก Cloudflare Worker และ Cron trigger |
| `dashboard/src/App.tsx` | หน้าหลัก Web Dashboard (Supabase Auth + Realtime + โหมดดูรายงานย้อนหลัง) |
| `dashboard/src/components/` | `HeaderBar`, `KpiCards`, `EquityChart`, `OpenPositionCard`, `TradeHistoryTable`, `AiDecisionFeed`, `AdaptiveBrainPanel`, `BacktestArenaPanel`, `AuthGate` |
| `dashboard/public/*.json` | ไฟล์ JSON ผล Backtest / Stress Test / Adaptive ล่าสุดสำหรับแสดงบนเว็บ |
| `supabase/migrations/20270101000000_init_trading_bot.sql` | สร้าง 10 ตารางหลัก + RLS + Indexes + Trigger `updated_at` |
| `supabase/migrations/20270101000100_adaptive_brain.sql` | อัปเกรด `bot_config`/`ai_decisions` และเพิ่มตารางที่ 11 `strategy_playbooks` |
| `supabase/migrations/20270101000200_add_binance_venue.sql` | ขยาย `exchange_venue` check constraint ให้รองรับ `'binance'` ใน `bot_config` และ `bot_heartbeat` |

**รายชื่อตาราง Supabase ทั้ง 11 ตาราง:**  
`bot_config`, `bot_heartbeat`, `regime_snapshots`, `positions`, `trades`, `ai_decisions`, `shadow_evaluations`, `equity_snapshots`, `daily_reports`, `bot_commands`, `strategy_playbooks`

---

## 4. คู่มือปรับจูนระบบแบบเร็ว (Tuning Cheat Sheet)

| อยากปรับจูนเรื่องนี้ | ไฟล์ / ตัวแปร | ค่าตั้งต้นปัจจุบัน / กรอบปลอดภัย | วิธี Deploy |
|---|---|---|---|
| ทุน, Risk/ไม้, Leverage, Notional, Daily Loss, Cooldown, Equity Floor, TP1 Ratio, BE Buffer, Trail ATR | `bot/src/hbot/config.py` (และ `bot/.env` บน VM ถ้า override ไว้) | ทุน `$100`, Risk `1%` (clamp `0.3%–1.5%`), Lev `5x`, Max Notional `$250`, Floor `$80`, Daily Loss `3%`, แพ้ติด `3` ไม้พัก `1440` นาที (`24 ชม.`), TP1 `45%`, BE `+0.10%`, Trail `2.3x ATR` | Push `main` → Auto-deploy ใน 5 นาที (ถ้าแก้ `.env` บน VM ต้องรีสตาร์ต container เอง) |
| เงื่อนไขเข้าไม้ `h1_pullback_cta` | `bot/src/hbot/strategies/h1_pullback_cta.py` + `bot/src/hbot/adaptive/playbook.py` | `adx4h >= 22`, `sp1d > 0.005`, `sp4h > 0.003`, ย่อแตะ `EMA50`, ปิดพ้น `EMA21`, `RSI` (`38–56` Long / `44–62` Short), `SL 1.8x ATR`, `TP1 1.8R`, `MAKER_LIMIT` | รัน `pytest` + `stress_365d` → Push `main` |
| เงื่อนไขเข้าไม้ `h1_donchian_48` | `bot/src/hbot/strategies/h1_donchian_48.py` + `bot/src/hbot/adaptive/playbook.py` | `DONCHIAN_MIN_ADX_4H=22.0` (`M5a`), `vol_ratio >= 1.20`, ปิดทะลุกรอบ 48h, `sp1d > 0.005`, `sp4h > 0.003`, `SL 2.2x ATR`, `TP1 1.8R`, `TAKER_MARKET` | รัน `pytest` + `stress_365d` → Push `main` |
| เกณฑ์ตัดสิน Market Regime | `bot/src/hbot/strategies/registry.py` (`detect_rule_regime_from_row`) | `TRENDING` เมื่อ `|sp1d| >= 0.003` และ `|sp4h| >= 0.002`; `HIGH_RISK` เมื่อ `atr_pct_rank_4h >= 0.98` และ `atr_pct_4h >= 3.5%` | รัน `pytest` → Push `main` |
| กฎ `AdaptiveScaler` และเพดานแข็ง `DynamicPlaybook` | `bot/src/hbot/adaptive/playbook.py` | DD `>= 4%` หรือแพ้ติด `2` → `0.70x`; DD `>= 8%` หรือแพ้ติด `3` → `0.50x`; `LOW_VOL < 0.30` กระชับ `0.92x`; `HIGH_VOL > 0.85` เผื่อ `1.15x` และลดไซส์ `0.75x`; `base_risk_pct` เพดานแข็ง `0.5%–1.5%` | รัน `pytest` + `compare_adaptive` → Push `main` |
| กฎสลับน้ำหนัก `StrategyBanditAllocator` | `bot/src/hbot/adaptive/bandit.py` | `window=12`, `min_samples=6`, ลดเป็น shadow-only ที่ `PF < 0.75`, โปรโมตกลับที่ `shadow PF >= 1.05` (ครบ `>= 4` ไม้), บูสต์ `1.25x` ที่ `PF >= 1.35` | รัน `pytest` → Push `main` |
| โมเดล Gemini, Timeout และ Prompt | `bot/src/hbot/config.py`, `bot/src/hbot/ai/gemini_client.py`, `bot/src/hbot/adaptive/tactical_ai.py` | Primary `gemini-3.5-flash-lite`, Fallback `gemini-3.8-flash`, `ai_timeout_sec=6.0`, `ai_timeout_action=SKIP`, `regime_refresh_minutes=120` | รัน `pytest` → Push `main` |
| กฎเหล็ก `RiskManager` (Hard Guardrails) | `bot/src/hbot/risk.py` | SL `1h`: `0.8%–6.0%`, risk clamp `0.3%–1.5%`, equity cap `equity * lev * 0.65`, margin cap `<= 70%` | รัน `pytest` → Push `main` |
| คำสั่ง Telegram & Watchdog Threshold | `worker/src/index.ts` | `/status`, `/pause`, `/resume`, `/mode hybrid`, `/mode rule`, `/kill`; ออฟไลน์เตือนที่ `240` วิ, re-alert cooldown `15` นาที | Deploy เองด้วย `npx wrangler deploy` ใน `worker/` |
| หน้าจอ Web Dashboard | `dashboard/src/` | React + Vite + Tailwind | Deploy ขึ้น Cloudflare Pages เอง |
| GCP Auto-Deploy Cron & Log | `bot/scripts/auto_update_gcp.sh` | Cron `*/5 * * * *`, log ที่ `/home/tanapol/hbot_auto_update.log` บน VM | Push `main` (ไฟล์นี้เปลี่ยนจะ trigger rebuild ด้วย) |

---

## 5. ขั้นตอนปลอดภัยเวลาแก้โค้ด & ปรับจูน (Safe Tuning & Deploy Workflow)

1. **แก้เฉพาะจุด** — ตรวจตารางข้อ 3 ให้แน่ใจว่าไม่ได้ไปแก้ไฟล์ R1/R2 เก่า
2. **รัน Unit Test ก่อนทุกครั้งที่แตะ `bot/`:**
   ```bash
   cd bot
   pytest -v
   ```
3. **ถ้าแก้กลยุทธ์, กฎความเสี่ยง, หรือ Playbook** — ให้รัน Backtest 365 วันและเทียบ Static vs Adaptive เพื่อเช็ก Out-of-Sample (`stress_365d` / `compare_adaptive`) ก่อนนำไปรันจริง อย่าจูนจากไม้ล่าสุดแค่ไม่กี่ไม้
4. **Push เข้า `main` และเช็กขอบเขตผลกระทบ:**
   - เปลี่ยนใต้ `bot/src/`, `bot/scripts/`, `bot/pyproject.toml`, `bot/Dockerfile`, `bot/docker-compose.yml` → `hbot-sg-01` auto-pull + rebuild + รัน `check_setup.py` + แจ้ง Telegram ภายใน **5 นาที**
   - เปลี่ยนเฉพาะไฟล์ `.md` / เอกสาร → `hbot-sg-01` auto-pull โดย **ไม่รีสตาร์ตบอท**
   - เปลี่ยน `worker/` → ต้องรัน `npx wrangler deploy` เอง
   - เปลี่ยน `dashboard/` → ต้อง build/deploy ขึ้น Cloudflare Pages เอง
   - เปลี่ยน `bot/.env` → ต้องเข้าไปแก้บน `hbot-sg-01` โดยตรงและรีสตาร์ต container (`.env` ไม่อยู่ใน Git)

---

## 6. สถานะการตรวจลอจิกและจุดที่ต้องทำก่อนขึ้นเงินจริง (Audit Status)

- **แก้ไขครบแล้วในรอบที่ 1–3 (`BUG-009` ถึง `BUG-017` — ดูรายละเอียดใน `BUG_LOG.md`):**
  1. `runner.py` รองรับคิว `PendingMakerOrder` สำหรับ `MAKER_LIMIT` ในโหมด Paper (รอราคาแตะ/ยกเลิกเมื่อครบ `ttl_bars`), กู้คืน Equity / Open Position / `daily_pnl` / `consec_losses` / `peak_equity` / `Bandit` จาก Supabase ตอนรีสตาร์ต, และเลื่อน Paper Chandelier Trail เฉพาะตอนปิดแท่ง `1h` พร้อม sync ลงฐานข้อมูล
  2. `AdaptiveScaler` และ `TacticalAiTrader` ปรับ SL ในกรอบ `[min_sl, max_sl]` พร้อมขยับ `tp1_price` รักษา R:R, ส่งค่า default ตรงตามกลยุทธ์ (`pullback` vs `donchian`), และนำ `sl_atr_mult` / `tp1_rr` ที่ AI เสนอไปใช้จริงเมื่ออยู่ในกรอบปลอดภัย
  3. `StrategyBanditAllocator` ส่งสัญญาณที่โดนพักเข้า `ShadowTracker` (`source="BANDIT_DEMOTED"`) เพื่อให้ฟื้นกลับมาเทรดเองได้โดยไม่ปนตาราง `shadow_evaluations` และฝั่ง Backtest เปลี่ยนเป็นคิวรอเวลาจริง (ไม่มี look-ahead)
  4. `ShadowTracker` ใช้ horizon ตาม TF (`24` แท่งบน `1h`), คิด fee/slippage/ATR trail จริง, และข้ามออเดอร์ `UNFILLED`; `TelegramNotifier` escape HTML + fallback plain-text เมื่อเจอ `HTTP 400`; `resample_4h_to_1d()` clamp เวลาปิดสิ้นวัน UTC; และ Dashboard ดึง `equity_snapshots` 100 จุดล่าสุด, `trades` 200 ไม้, ตัดวัน UTC และปรับเกณฑ์ `ONLINE` เป็น `240s` ตรงกับ Watchdog
  5. **`BinanceFuturesAdapter` + Live Sync (`BUG-015`–`BUG-017` + Stage 0–2)**: แก้ circular import ใน `meta_coach.py`, เพิ่ม persistent keep-alive `httpx.Client` + `TransportError` 1-retry ทั้ง public data และ order adapter, `_find_synchronized_closed_indices()` + `_latest_closed_index()` ปิดช่อง race condition ต้นชั่วโมง, `GTX PARTIALLY_FILLED` ยกเลิกเศษและวาง `STOP_MARKET` ทันที, Startup กวาด `hbot_ent_*` ที่ค้าง + วาง SL ให้ `recovered_live`, และ `reconcile_position_fills` เก็บ `order_created_ms` + chunk `<= 6d` + dedup + retry 1 รอบ + fallback PnL + ติดป้าย `"TP1"` (ผ่าน `Gemini Carbon (High)` Post-Deploy Audit, `52/52 pytest`, บังคับ `AI_MODE=RULE_ONLY`)
- **ข้อจำกัดที่ยังเปิดอยู่:**
  1. **`KNOWN-002` — `HyperliquidAdapter` Live Sync**: ฝั่ง **Binance พร้อมเชื่อม Testnet/Mainnet แล้ว** แต่ `HyperliquidAdapter` ยังไม่มี Live Sync loop แบบเดียวกัน
  2. **`KNOWN-001` — `LighterAdapter`**: ยังเป็นโครง skeleton รอเชื่อมและทดสอบบน Lighter Testnet
  3. **In-memory queues & `MetaCoach`**: คิว `ShadowTracker.pending` ยังอยู่ใน RAM (รีสตาร์ตแล้วคิวรอประเมินหาย) และ `MetaCoach` Backtest Gate พร้อมใช้แบบ manual/scheduled ไม่ได้รันอยู่ในลูป 60 วิ
