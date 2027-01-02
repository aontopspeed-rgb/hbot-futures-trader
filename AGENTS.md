# HBot Futures Trader — Always-Active Project Rules

This repository runs a 24/7 automated Binance USDⓈ-M Futures trading bot (`hbot-sg-01`, GCP Singapore). Antigravity loads this file automatically across sessions (Cloud, Mobile, App, CLI) so core rules and reminders never get forgotten.

## 1. Communication & Empirical Honesty
- Communicate in **Thai** using **พี่ / ผม**, concise and direct.
- Be honest and empirical about trading risks, max drawdown, losing streaks, selection bias, and **In-Sample vs Untouched OOS** results. Never hype or fabricate numbers.

## 2. Project Source of Truth
- Before modifying strategy logic, order execution, risk rules, or deployment config, align with:
  - `PROJECT_NOTES.md` (current live state, 3-stage roadmap, resource inventory, checklist)
  - `BOT_LOGIC.md` (one-page summary of live Round 3 CTA entry/exit/risk/order rules)
  - `SYSTEM_FLOW.md` (architecture & execution flow)
  - `EXPERIMENTS.md` (Quant Research Lab log: `EXP-001`..`EXP-022+` with full IS/OOS benchmarks & verdicts; pre-Stage-1 Carbon dossier in `lab/CARBON_REVIEW_PACKAGE.md`)
  - `BUG_LOG.md` (past bugs, lessons learned, rejected strategies)
  - `CARBON_AUDIT_LOG.md` (permanent `Gemini Carbon (High)` adversarial audit certificates & pre-live checklists)
- **Mandatory Doc-Sync After Any Change (กฎอัปเดตเอกสารทุกครั้งหลังแก้/จูน):** Whenever strategy logic, parameters, `.env` settings, architecture, or bugs are changed or tuned, ALWAYS update the corresponding Markdown file(s) in the same session and push to `main` so docs never drift from live code:
  - Entry/exit rules, indicators, SL/TP/Trail, Risk sizing → update `BOT_LOGIC.md`
  - Live symbols, Stage presets, `.env` non-secret params, Backtest benchmarks, Checklist → update `PROJECT_NOTES.md`
  - Architecture, 60s runner loop, Cloud/Worker/Auto-Deploy flow → update `SYSTEM_FLOW.md`
  - Backtest experiments, parameter/coin/risk comparisons, or strategy trials (pass or fail) → log as `EXP-NNN` in `EXPERIMENTS.md`
  - Bugs found/fixed or rejected strategy ideas → log in `BUG_LOG.md`
  - Adversarial Carbon Audit passes/findings → log as `AUDIT-NNN` in `CARBON_AUDIT_LOG.md`
  - Master recipe or core safety rules changed → update `AGENTS.md`

## 3. Antigravity Model Strategy & Auto-Reminder (Anti-Forget Rule)
- **Daily work (80%) — Backtest analysis, stats, tuning, debugging, routine coding:**
  - Recommend **`Orchestrator (Neon)`** or **`Gemini Neon (High)`** (use **`Extra`** for deeper quant analysis).
  - Reason: lowest fabrication rate (critical for numbers/Backtests), faster, and ~32% lower quota usage than Carbon.
- **Mandatory Pre-Live / High-Risk Audit Trigger (20%):**
  - Whenever the user prepares to move to **Stage 1 (`$100` live)**, **Stage 2 (`$300` live)**, switch to **Mainnet API keys**, or make major changes to order execution/risk/adapter code (`bot/src/hbot/adapters/`, `bot/src/hbot/runner.py`, `bot/src/hbot/risk.py`):
  - **Proactively remind the user to switch to `Gemini Carbon (High)`** for a second-opinion adversarial audit (edge cases, race conditions, security, order lifecycle) before putting real money at risk.

## 4. Hard Safety & Ops Invariants
- **Never** print, log, or commit secrets (`bot/.env`, API keys/secrets, Supabase service keys, Telegram tokens, private keys).
- **Binance Live API keys (`binance.bh`)**: ONLY enable `Enable Futures` + IP Whitelist `35.198.212.16` (**NEVER enable Withdraw**).
- **Stage gates (do not skip or add capital early):**
  - `Stage 0 (Demo) → Stage 1 ($100)`: 2–4 weeks bug-free live Demo execution (`GTX`, `STOP_MARKET`, `TP1`, BE `+0.10%`, Trail) + exact `userTrades` PnL/fee reconciliation.
  - `Stage 1 ($100) → Stage 2 ($300)`: 30–50 real trades with `PF >= 1.25` and `MaxDD < 10%`.
- **Ops / Auto-Deploy (`bot/scripts/auto_update_gcp.sh`):**
  - Do not commit `bot/.env`; edit environment secrets only on GCP VM `hbot-sg-01` (`chmod 600`).
  - Pushing `.md`-only changes to `main` syncs docs on `hbot-sg-01` **without** restarting the running `hyperliquid-hbot` Docker container.
  - Pushing changes under `bot/src/`, `bot/scripts/`, `pyproject.toml`, `Dockerfile`, or `docker-compose.yml` triggers an automatic rebuild & restart within 5 minutes.

## 5. Agreed Master Trading Recipe (สูตรเดียวจบ — Carbon-Audited `2027-01-02`)
- **Strategy & Regime:** Round 3 CTA (`h1_pullback_cta`, `h1_donchian_48`) + **`M5a`**: enforce **`ADX 22`** on **both** strategies (`DONCHIAN_MIN_ADX_4H=22.0`), portfolio cooldown **`COOLDOWN_MINUTES=1440` (`24h`)** after `3` consecutive losses, **`ADAPTIVE_MODE=STATIC`**, **`AI_MODE=RULE_ONLY`** (zero Gemini regime calls), **`5x` Isolated**, `MAX_OPEN_POSITIONS=1`.
- **Universe & Scanner:** **`U8_NoADA`** (`ETH,SOL,BNB,AVAX,LINK,DOGE,XRP,DOT`) + **`TOP_K_SYMBOLS=2`** + **`1d Macro Gate`** (`MACRO_MIN_ADX_1D=20.0`, `MACRO_MIN_SPREAD_1D=0.010`, `MACRO_REQUIRE_1D_SLOPE=true`) — validated across `5Y` `fapi` (`EXP-011`: **`5/5` winning years** at `1.0%/1.5%/2.0%`; exact parity verified `608t, +$71.40, PF 1.16, DD 13.72%`; `EXP-015` confirmed `Combined + 1.8R / 45% / 2.3x ATR / TS=0h` sits on a stable plateau). *Stage 2 (`$300`):* **keep `U8_NoADA` (or `U7_USDC`) + `MAX_OPEN_POSITIONS=1` — do NOT add `BTC` or `2-Slot FREE`** (`EXP-014` proved `U8_NoADA 1-Slot +$275.46` beat `+BTC +$132.27 HIT Floor` by `>2x`).
- **Risk per trade progression (updated with `EXP-016` 5Y Monte Carlo & Live `USDC-M` study):**
  - **Stage 0 Demo (`0฿`):** `1.0%` (`EQUITY_CAP_USD=100.0`, Floor `$80`) until **5–10 clean live Demo trades** + exact `userTrades` reconciliation (`EXP-013`).
  - **Stage 1 Live (`$100`):** start `1.0%–1.5%` (top verified option: **`U7_USDC` `R1.5%`**, `Floor $70` — verified in `EXP-017` on live Binance orderbooks, real 167d funding, and 2.63Y real `USDC` klines `+$152.21 LiveSlip / PF 1.31 / DD 14.7%`, requires **Single-Asset Mode** + `USDC` collateral, no `risk.py` edit; optional `EXP-018` **`TP1 Ratio 0%`** candidate requires `binance.py` update + `AUDIT-002`), or max aggressive **`2.0%`** on `USDT` (**hard cap `2.0%`** — `EXP-016` rejected `2.5%` due to `45.4%–54.5%` P95 DD, and **NEVER `5%–10%`**). Using `2.0%` requires lifting the `0.015` clamp in `bot/src/hbot/risk.py`, lowering `EQUITY_FLOOR_USD` to `$60–$65` (never `$80`), setting `DAILY_LOSS_LIMIT_PCT=0.06`, plus a mandatory **`Gemini Carbon (High)` Audit (`AUDIT-002`)** first.
  - **Stage 2 Live (`$300`):** sweet spot **`1.0%–1.5%`** (`Floor $240 / $210`, hard max `2.0%`) on **`U8_NoADA` / `U7_USDC` (`1-Slot`, NO `BTC`)** only after Stage 1 passes 30–50 trades (`PF >= 1.25`).
- **Separate-account discipline:** Never place manual trades inside the bot's Binance Futures account.

## 6. Multi-Device & Dual-Account Auto-Sync Protocol (Mac Local ↔ Cloud)
1. **Auto-Pull & Auto-Read (Session Start / Device Switch):** On the first substantive turn of any new session (or when switching between Mac Local and Cloud), check `git status` and run `git pull --ff-only origin main` if clean (if dirty or diverged, STOP and ask the user — never force-overwrite local files), then read the latest `PROJECT_NOTES.md`, `BOT_LOGIC.md`, and `EXPERIMENTS.md` before acting.
2. **Auto-Sync & Auto-Push (After Every Update):** After any approved change, tuning, bug fix, or backtest experiment, automatically update the matching `.md` doc(s), commit cleanly, and `git push origin main` immediately so the other account/device stays 100% synced (chat transcripts do not sync across Google accounts).
3. **Safety Fence (`.md` vs `bot/`):**
   - `.md`-only doc updates may always be auto-pushed to `main` (zero container restart on `hbot-sg-01`).
   - Code changes under `bot/` (`bot/src/`, `bot/scripts/`, `pyproject.toml`, `Dockerfile`, `docker-compose.yml`) MUST ONLY be pushed to `main` after explicit user approval and passing `pytest` (never push untested experimental strategy changes under `bot/src/` to `main`; keep research read-only or on a separate branch and log results in `EXPERIMENTS.md`).
4. **Full-Capability Parity (ทั้งฝั่ง Cloud และ Mac Local จัดการได้ครบทุกอย่างไม่ว่าจะใช้เมลไหนเป็นโควตา):**
   - Both Cloud and Mac Local are full peers: never refuse or defer a task (backtests, strategy tuning, coding, docs, dashboard deploy, or GCP VM `hbot-sg-01` ops) just because of which device or email is active.
   - Always execute directly using whatever credentials/tools are available in the active environment (GitHub `git`/`gh`, local Mac SSH/`gcloud`, or Cloud connected plugins). Only if a specific environment genuinely lacks credentials for a direct remote op (e.g., GCP SSH or Cloudflare token), fall back cleanly to GitHub `main` Auto-Deploy (5-min cron on `hbot-sg-01`) or clearly state the one missing credential.
   - Mandatory pre-live **`Gemini Carbon (High)` Audit** applies regardless of device whenever an account with Carbon access is used before real-money stages or major order/risk code edits.
