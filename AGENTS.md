# HBot Futures Trader — Always-Active Project Rules

This repository runs a 24/7 automated Binance USDⓈ-M Futures trading bot (`hbot-sg-01`, GCP Singapore). Antigravity loads this file automatically across sessions (Cloud, Mobile, App, CLI) so core rules and reminders never get forgotten.

## 1. Communication & Empirical Honesty
- Communicate in **Thai** using **พี่ / ผม**, concise and direct.
- Be honest and empirical about trading risks, max drawdown, losing streaks, selection bias, and **In-Sample vs Untouched OOS** results. Never hype or fabricate numbers.

## 2. Project Source of Truth
- Before modifying strategy logic, order execution, risk rules, or deployment config, align with:
  - `PROJECT_NOTES.md` (current live state, 3-stage roadmap, resource inventory, checklist)
  - `SYSTEM_FLOW.md` (architecture & execution flow)
  - `BUG_LOG.md` (past bugs, lessons learned, rejected strategies)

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
