# HBot Quant Research Lab (`lab/`)

โฟลเดอร์เครื่องมือทดสอบย้อนหลัง (`1–5 ปี`) แบบถาวร ใช้เครื่องยนต์เทรดตัวเดียวกับบอทจริง (`bot/src/hbot/backtest/engine.py`) และ **แยกอยู่นอก `bot/src/` / `bot/scripts/`** เพื่อให้ Push ขึ้น GitHub ใช้ร่วมกันได้ทั้ง Mac Local และ Cloud (`เทรดหุ้น (Cloud)`) **โดยไม่กระตุ้น Auto-Deploy รีสตาร์ตบอทบน `hbot-sg-01`**

## โครงสร้างไฟล์
- `data_loader.py` — ดึงและแคชแท่งเทียน 5 ปีจาก Binance Futures จริง (`fapi.binance.com`) หรือ `data-api.binance.vision` (fallback อัตโนมัติเมื่อเจอ `HTTP 451`), เติมอินดิเคเตอร์ด้วย `hbot.indicators` + ฟีเจอร์ `1d` แบบไม่มองอนาคต (`adx14_1d`, `ema50_slope5d_1d`, `trend_strength_1d`)
- `multi_year_cli.py` — CLI กลางสำหรับเทส `1→5 ปี` + รายปี `2022–2026` + `70/30 IS/OOS` + `Top-K` และตัวกรอง `1d`
- `exp009_universe_scanner.py` — สคริปต์วิจัย `EXP-009` เทียบ 3 เหรียญ vs 6/12 เหรียญ (เปิดเทรดตั้งแต่ก่อนปี 2021) + Dynamic Top-K Scanner + Daily Anti-Chop Filter
- `exp010_topk_robustness.py` — สคริปต์วิจัย `EXP-010` 4 ส่วน: Leave-One-Out (`No_ADA`), Sensitivity Grid 48 ช่อง, ผ่าตัด `LStr=17` + ตัวลดความเสี่ยง, และทดสอบทองคำ `PAXGUSDT` (`fapi` + `Vision` 5Y)
- `macro_calendar.py` — ดึงและแคชปฏิทินข่าวแดงสหรัฐฯ ทางการ `2022–2026` จาก `federalreserve.gov` (`FOMC: 40`) และ `bls.gov` (`CPI: 59`, `NFP: 59`)
- `exp011_symbol_cooldown_macro_blackout.py` — สคริปต์วิจัย `EXP-011` พร้อม `LabFastBacktester` (ตรวจ `EXACT_MATCH` กับ `WalkForwardBacktester` 100%) ทดสอบ Per-Symbol Cooldown, Macro Calendar Blackout, และ Stress Test `Risk 1.0%/1.5%/2.0%`
- `exp012_tradfi_study.py` — สคริปต์วิจัย `EXP-012` ทดสอบ Binance `TradFi` Perpetuals (`TRADIFI_PERPETUAL` 10 สัญญา), Weekend/US Session Guards (`G0/G1/G2`), และพอร์ตผสม `Crypto + TradFi`
- `exp014_multislot_study.py` — สคริปต์วิจัย `EXP-014` (`MultiSlotFastBacktester` ตรวจ `EXACT_MATCH` กับ `WalkForwardBacktester` 100%) ทดสอบ `1-Slot` vs `2-Slot` (`FREE`, `RUNNER_UNLOCK`, `OPPOSITE_OR_BE`) และ Stage 2 `$300` (`U8_NoADA` vs `+BTC`) บน `5Y fapi`
- `exp015_anatomy_and_exit_plateau.py` — สคริปต์วิจัย `EXP-015` ผ่าตัดไส้ใน `Combined` vs `PullbackOnly`/`DonchianOnly`, `LONG` vs `SHORT`, Exit Reason, กวาด Plateau จุดออก (`TP1 R:R`, `TP1 Ratio`, `Trail ATR`, `Time Stop`) และเคส Integer-Lot `2→1+1` บน `5Y fapi`
- `exp016_r20_live_stress_and_usdc.py` — สคริปต์วิจัย `EXP-016` รัน 5,000-run Monte Carlo Bootstrap (`R1.0%–2.5%`, `$100/$300`), Execution Friction Shocks (NoBNB, Slip `3–8 bps`, `GTX` Penetration & Random Miss), และเทียบสเปกสด `USDC-M` vs `USDT-M` (`U7_USDC` vs `U8_USDT`)
- `exp017_usdc_live_microstructure_and_real_klines.py` — สคริปต์วิจัย `EXP-017` ดึง Orderbook Depth สด, Funding จริง `500` รอบ และกราฟ **`USDC-M` จริง `2.63` ปี (`2024-05 → 2027-01`)** เทียบกับ `USDT` ทั้งแบบ LiveSlip และ NoPromoFee
- `exp018_exit_ratio0_stress_study.py` — สคริปต์วิจัย `EXP-018` ผ่าตัดทดสอบ **`TP1 Ratio 0%` (`BE + 100% Trail`)** vs **`45%`** ข้าม `15` ชุด (`U8/U7_USDC/U6/U12/REAL_USDC`), Jackknife `Ex-Top-5`, Round-Trip Pain, BE-Trigger Plateau, Friction Shocks และ Monte Carlo 5,000 รอบ
- `exp019_drawdown_risk_throttle.py` — สคริปต์วิจัย `EXP-019` ทดสอบระบบลดไซส์กัน DD (`DD10/12 Half`, `Gradual`, `Streak2 Half`, `VolTarget`, `EqSMA20`) vs `Flat Risk` ข้าม `6` ชุด (`5Y fapi`)
- `exp020_real_5y_funding_study.py` — สคริปต์วิจัย `EXP-020` ดึงและจำลอง **Funding Rate จริง 5 ปี (`44,043` รอบ `8h`)** แยกฝั่งจ่าย/รับ (`LONG` vs `SHORT`) + ตัวกรองตลาด Crowded (`1.5–8.0 bps`)
- `exp021_ranking_btc_regime_hygiene.py` — สคริปต์วิจัย `EXP-021` เทียบ `6` สูตรจัดอันดับ `Top-2`, ตัวช่วยอ่านทิศ `BTC` (`DirAlign / NoDeadChop / PanicHalf`), Post-SL Same-Symbol Cooldown (`4h–12h`) และสถิติราย Session `24/7`
- `exp022_blackswan_rolling_forensic.py` — สคริปต์วิจัยปิดเล่ม `EXP-022` ผ่าตัด `5` ช่วงวิกฤตประวัติศาสตร์ (`LUNA/FTX/2023 Chop/YenCrash/Q1-25`), Flash-Crash Gap-Through-SL Shock (`25%/50%`), Rolling `6M/12M` Stability และระยะเวลาดำน้ำ (`MaxUW`)
- `exp023_audit_verification_suite.py` — สคริปต์ยืนยันผลปิดงาน `AUDIT-002`: ทดสอบ **Production `WalkForwardBacktester` Exact Parity (`4/4 EXACT_MATCH`)** บนพิมพ์เขียว `U7_USDC R1.5%` (`$100` / `$300`) + Live Read-Only Public Smoke Test บน Mainnet และ Demo `USDC-M`
- `CARBON_REVIEW_PACKAGE.md` — **แฟ้มสรุปรวมงานวิจัย `EXP-001`–`EXP-023` พร้อมคำตัดสิน `AUDIT-002` จาก `Gemini Carbon (High)`** (`C1` Approved, `C2` Deferred, `C3` Rejected, `BUG-018a..e` Fixed)
- `results/` — คลังผลเทสสรุปถาวรและปฏิทินทางการที่นำขึ้น Git (`exp009_summary.json`..`exp022_blackswan_rolling_summary.json`, `exp023_audit_verification_summary.json`, `us_macro_calendar_2022_2026.json`) เพื่อแชร์ครบข้าม Mac Local ↔ Cloud

## วิธีใช้งาน (Mac Local หรือ Cloud)

```bash
# เทสสูตรปัจจุบันบนกราฟ Binance Futures จริง 1→5 ปี + รายปี 2022-2026
bot/.venv/bin/python -m lab.multi_year_cli \
  --symbols ETH,SOL,BNB --years 1,2,3,4,5 --calendar-years 2022,2023,2024,2025,2026 --source fapi

# เทสตะกร้ากว้าง 12 เหรียญ + คัด Top-3 ตัวนำเทรนด์ + ตัวกรอง 1d
bot/.venv/bin/python -m lab.multi_year_cli \
  --symbols ETH,SOL,NEAR,XRP,BNB,DOGE,ADA,LINK,UNI,AVAX,LTC,TRX \
  --top-k 3 --min-adx-1d 18 --min-spread-1d 0.008 --require-1d-slope \
  --years 5 --calendar-years 2022,2023,2024,2025,2026 --out lab/output/custom_run.json

# รัน EXP-009 ครบทั้ง 8 รูปแบบ
bot/.venv/bin/python -m lab.exp009_universe_scanner

# รัน EXP-010 ครบทั้ง 4 ส่วน (Leave-One-Out, 48-cell Grid, LStr=17 Audit, PAXG Gold)
PYTHONUNBUFFERED=1 bot/.venv/bin/python -m lab.exp010_topk_robustness

# ดึง/รีเฟรชปฏิทินข่าวสหรัฐฯ ทางการ 2022-2026 & รัน EXP-011
bot/.venv/bin/python -m lab.macro_calendar
PYTHONUNBUFFERED=1 bot/.venv/bin/python -m lab.exp011_symbol_cooldown_macro_blackout

# รัน EXP-012 ทดสอบ TradFi Perpetuals 10 สัญญา + Hybrid Crypto/TradFi
PYTHONUNBUFFERED=1 bot/.venv/bin/python -m lab.exp012_tradfi_study

# รัน EXP-014 ทดสอบ Multi-Slot (1-Slot vs 2-Slot) และ Stage 2 $300 (+BTC)
PYTHONUNBUFFERED=1 bot/.venv/bin/python -m lab.exp014_multislot_study

# รัน EXP-015 ผ่าตัดไส้ในกลยุทธ์ + Exit Plateau + Integer-Lot Split
PYTHONUNBUFFERED=1 bot/.venv/bin/python -m lab.exp015_anatomy_and_exit_plateau

# รัน EXP-016 ทดสอบ Monte Carlo 5,000 รอบ + Friction Shocks + Live USDC-M Specs
PYTHONUNBUFFERED=1 bot/.venv/bin/python -m lab.exp016_r20_live_stress_and_usdc

# รัน EXP-017 ตรวจ Orderbook/Funding สด + Backtest กราฟ USDC-M จริง 2.63 ปี
PYTHONUNBUFFERED=1 bot/.venv/bin/python -m lab.exp017_usdc_live_microstructure_and_real_klines

# รัน EXP-018 ผ่าตัดทดสอบ TP1 Ratio 0% (BE+100% Trail) vs Live 45%
PYTHONUNBUFFERED=1 bot/.venv/bin/python -m lab.exp018_exit_ratio0_stress_study

# รัน EXP-019 ทดสอบ Anti-DD Risk Throttling & Volatility Targeting
PYTHONUNBUFFERED=1 bot/.venv/bin/python -m lab.exp019_drawdown_risk_throttle

# รัน EXP-020 ทดสอบ Funding Rate จริง 5 ปี (44,043 รอบ) & Crowded Filter
PYTHONUNBUFFERED=1 bot/.venv/bin/python -m lab.exp020_real_5y_funding_study

# รัน EXP-021 ทดสอบสูตรจัดอันดับ Top-2, BTC Weathervane & Signal Hygiene
PYTHONUNBUFFERED=1 bot/.venv/bin/python -m lab.exp021_ranking_btc_regime_hygiene

# รัน EXP-022 ผ่าตัดวิกฤต Black-Swan, Flash-Gap SL Shock & Rolling 6M/12M Stability
PYTHONUNBUFFERED=1 bot/.venv/bin/python -m lab.exp022_blackswan_rolling_forensic

# รัน EXP-023 ยืนยัน Production Engine Exact Parity (U7_USDC R1.5%) + Live Mainnet/Demo USDC Smoke Test
PYTHONPATH=bot/src:. PYTHONUNBUFFERED=1 bot/.venv/bin/python lab/exp023_audit_verification_suite.py
```

> **หมายเหตุ:** ไฟล์แคชเก็บไว้ใน `bot/data/cache/` และผลลัพธ์ JSON ดิบเก็บใน `lab/output/` (ทั้งคู่ถูก `.gitignore`) ส่วนผลสรุปถาวรและปฏิทินทางการเก็บใน `lab/results/` (ขึ้น Git เพื่อให้ทั้ง Mac Local และ Cloud ใช้งานร่วมกันได้) — หลังจบการทดลองแต่ละรอบให้สรุปผลลง [EXPERIMENTS.md](../EXPERIMENTS.md) เสมอ
