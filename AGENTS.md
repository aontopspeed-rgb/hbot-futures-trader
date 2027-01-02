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
  - `EXPERIMENTS.md` (Quant Research Lab log: `EXP-001`..`EXP-023+` with full IS/OOS benchmarks & verdicts; `AUDIT-002` Carbon review dossier in `lab/CARBON_REVIEW_PACKAGE.md`)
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

## 5. Agreed Master Trading Recipe (สูตรเดียวจบ — Carbon-Audited `AUDIT-001` & `AUDIT-002`, `2027-01-02`)
- **Strategy & Regime:** Round 3 CTA (`h1_pullback_cta`, `h1_donchian_48`) + **`M5a`**: enforce **`ADX 22`** on **both** strategies (`DONCHIAN_MIN_ADX_4H=22.0`), portfolio cooldown **`COOLDOWN_MINUTES=1440` (`24h`)** after `3` consecutive losses, **`ADAPTIVE_MODE=STATIC`**, **`AI_MODE=RULE_ONLY`** (zero Gemini regime calls), **`5x` Isolated** (Single-Asset Mode fail-closed enforced in `binance.py`, `BUG-018a`), `MAX_OPEN_POSITIONS=1`, **`TP1_CLOSE_RATIO=0.45`** (`1.8R / 45% / 2.3x ATR / TS=0h` locked by `AUDIT-002`; `TP1 Ratio 0%` deferred until after Stage 1 passes 30–50 trades; `M2_BTC_NoDeadChop` rejected).
- **Universe & Scanner:** **`TOP_K_SYMBOLS=2`** + **`1d Macro Gate`** (`MACRO_MIN_ADX_1D=20.0`, `MACRO_MIN_SPREAD_1D=0.010`, `MACRO_REQUIRE_1D_SLOPE=true`). Stage 0 Demo runs **`U8_NoADA`** (`ETH,SOL,BNB,AVAX,LINK,DOGE,XRP,DOT` on `USDT`); Stage 1 (`$100`) & Stage 2 (`$300`) lock **`U7_USDC`** (`ETH,SOL,BNB,AVAX,LINK,DOGE,XRP` on `USDC` — verified `4/4 EXACT_MATCH` on production `WalkForwardBacktester` in `EXP-023` + live Mainnet/Demo `USDC` smoke test). **Do NOT add `BTC` or `2-Slot FREE`** (`EXP-014`).
- **Stage progression (locked by `AUDIT-002` + `EXP-023`, hardened with `BUG-018a..e` & `56/56 pytest`):**
  - **Stage 0 Demo (`0฿`):** `1.0%` (`EQUITY_CAP_USD=100.0`, Floor `$80`, `DAILY_LOSS_LIMIT_PCT=0.03`) until **`8–10` clean live Demo trades** (`2–4` weeks, `GTX >= 70%`) + exact `userTrades` & `FUNDING_FEE` reconciliation (`EXP-013`), followed by a 1-min live `USDC` order smoke check and **`AUDIT-003` (`Gemini Carbon (High)`)** before Mainnet cutover. No further historical backtest tuning (avoid Data Snooping).
  - **Stage 1 Live (`$100 USDC` — `AUDIT-002` APPROVED):** **`U7_USDC` `R1.5%`**, `DAILY_LOSS_LIMIT_PCT=0.045`, `EQUITY_FLOOR_USD=70.0`, `MAX_NOTIONAL_USD=250.0`, `EQUITY_CAP_USD=0.0`, `BOT_INSTANCE=mainnet_s1`, `STATS_EPOCH_UTC=<cutover UTC ISO>` (Single-Asset Mode + `$100 USDC` collateral, no `risk.py` edit; realistic live expectation after haircut: `PF ~ 1.15–1.22`, `MaxDD 15%–25%`, `MaxUW ~198d`, up to `5` red months). Hard risk cap remains `<= 2.0%` (**NEVER `2.5%` or `5%–10%`**).
  - **Stage 2 Live (`$300 USDC`):** same **`U7_USDC` (`1-Slot`, NO `BTC`)**, `R1.5%`, `DAILY_LOSS_LIMIT_PCT=0.045`, `EQUITY_FLOOR_USD=210.0`, `MAX_NOTIONAL_USD=750.0`, `BOT_INSTANCE=mainnet_s2`, `STATS_EPOCH_UTC=<cutover UTC ISO>` only after Stage 1 passes 30–50 real trades (`PF >= 1.25`, `MaxDD < 10%`) + Carbon Audit.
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
5. **Telegram Cross-Chat Handoff Rule (กฎส่งข่าวข้ามแชตผ่าน Telegram — ใช้เหมือนกันทั้งฝั่ง Mac Local และ Cloud):**
   - Applies symmetrically to **both Mac Local and Cloud (`เทรดหุ้น (Cloud)`)**: whenever the user asks to "ส่งข่าวฝั่งแชต Cloud" / "ส่งข่าวฝั่ง Mac" / "ส่งข่าวข้ามแชต" / hand off to the other side, ALWAYS commit & push all updated `.md`/results to `origin/main` first, then automatically send the ready-to-copy handoff brief directly to Telegram **`@aon_hbot_2027_bot`** (via `TelegramNotifier(Settings())` if Telegram env is present, or via `ssh -i ~/.ssh/id_ed25519_gcp_hbot tanapol@35.198.212.16 'sudo docker exec -i hyperliquid-hbot python ...'` — never reading or printing `bot/.env`; only if an environment genuinely lacks both Telegram credentials and VM SSH access, fall back cleanly to displaying the copy-paste block in chat and noting the missing credential), and always echo the short copy-paste block in chat as well.
   - **Telegram Formatting Standard:** Wrap the **entire** handoff message — including its top header line (e.g., `[HANDOFF Mac -> Cloud | commit <hash>]` or `[HANDOFF Cloud -> Mac | commit <hash>]`) — inside a single HTML `<pre>...</pre>` block with **no extra wrapper prose outside `<pre>`**, so both 1-tap code-block copy and Telegram's "Copy" button capture the header + full brief cleanly in one click.
