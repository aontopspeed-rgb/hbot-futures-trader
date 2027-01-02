from __future__ import annotations

import httpx

from hbot.ai.gemini_client import GeminiBrain
from hbot.config import Settings
from hbot.data.hyperliquid_data import HyperliquidPublicData
from hbot.integrations.supabase_store import SupabaseStore
from hbot.models import Regime


def main() -> None:
    s = Settings()
    print("=== hbot Integration Readiness Check (Secrets Never Printed) ===")

    # 1. Supabase
    sb_ok = bool(s.supabase_url.strip() and s.supabase_service_role_key.strip() and s.bot_owner_id.strip())
    if not sb_ok:
        print("[MISSING] Supabase: set SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, BOT_OWNER_ID in bot/.env")
    else:
        try:
            store = SupabaseStore(s)
            cfg = store.fetch_config()
            if cfg:
                print(
                    f"[OK]      Supabase: connected | ai_mode={cfg.get('ai_mode')} "
                    f"| adaptive_mode={cfg.get('adaptive_mode')} | strategies={cfg.get('active_strategies')}"
                )
            else:
                print("[ERROR]   Supabase: connected but bot_config row not found for BOT_OWNER_ID")
        except Exception as exc:
            print(f"[ERROR]   Supabase: {type(exc).__name__}")

    # 2. Gemini AI (Google AI Ultra)
    if not s.gemini_api_key.strip():
        print("[MISSING] Gemini AI: line 51 GEMINI_API_KEY is empty")
    else:
        try:
            brain = GeminiBrain(s)
            snap = brain.detect_regime(
                "BTC",
                {"timeframe": "1h", "spread_1d_pct": 0.5, "spread_4h_pct": 0.2, "adx4h": 22.0, "funding_rate": 0.0001},
                Regime.RANGING,
            )
            if snap.source == "GEMINI_PRO":
                print(
                    f"[OK]      Gemini AI: live response ({s.gemini_pro_model} -> fallback {s.gemini_fallback_model}) "
                    f"| regime={snap.regime.value} | summary={snap.summary_th[:90]}"
                )
            else:
                print(f"[WARN]    Gemini AI: key set, fell back to {snap.source} (check model/quota/key validity)")
        except Exception as exc:
            print(f"[ERROR]   Gemini AI: {type(exc).__name__}")

    # 3. Telegram
    tg_token = s.telegram_bot_token.strip()
    tg_chat = s.telegram_chat_id.strip()
    if not tg_token or not tg_chat:
        missing = []
        if not tg_token:
            missing.append("line 65 TELEGRAM_BOT_TOKEN")
        if not tg_chat:
            missing.append("line 66 TELEGRAM_CHAT_ID")
        print(f"[MISSING] Telegram: {', '.join(missing)}")
    else:
        try:
            resp = httpx.get(f"https://api.telegram.org/bot{tg_token}/getMe", timeout=5.0)
            data = resp.json() if resp.status_code == 200 else {}
            if data.get("ok"):
                username = data.get("result", {}).get("username", "unknown")
                print(f"[OK]      Telegram: bot @{username} ready | chat_id=SET")
            else:
                print(f"[ERROR]   Telegram: HTTP {resp.status_code} (check bot token)")
        except Exception as exc:
            print(f"[ERROR]   Telegram: {type(exc).__name__}")

    # 4. Active Exchange Venue Public Quotes + Credentials
    venue = s.exchange_venue.lower()
    is_testnet = s.exchange_mode == "testnet"
    if venue == "binance":
        from hbot.adapters.binance import BinanceFuturesAdapter
        from hbot.data.binance_data import BinanceFuturesPublicData

        try:
            bpub = BinanceFuturesPublicData(
                testnet=is_testnet,
                quote_asset=s.binance_quote_asset,
                base_url=s.binance_testnet_url if is_testnet else None,
            )
            mids = bpub.fetch_all_mids()
            prices = {sym: mids.get(sym) for sym in ("BTC", "ETH", "SOL")}
            label = "Testnet" if is_testnet else "Mainnet"
            print(f"[OK]      Binance Futures Public ({label} {s.binance_quote_asset}): {prices}")
            meta = bpub.fetch_meta()
            missing_syms = [sym for sym in s.symbols if sym not in meta]
            if missing_syms:
                print(f"[ERROR]   Binance Futures Symbols ({s.binance_quote_asset}): unsupported pairs for {missing_syms}")
        except Exception as exc:
            print(f"[ERROR]   Binance Futures Public: {type(exc).__name__}")

        b_key = bool(s.binance_api_key.strip())
        b_sec = bool(s.binance_api_secret.strip())
        if b_key and b_sec:
            if s.exchange_mode in ("testnet", "mainnet"):
                try:
                    badapter = BinanceFuturesAdapter(s, testnet=is_testnet)
                    eq = badapter.get_equity()
                    cap_note = f" | virtual_cap=${s.equity_cap_usd:.2f}" if s.equity_cap_usd > 0 else ""
                    print(f"[OK]      Binance Futures API ({s.exchange_mode}): equity=${eq:.2f}{cap_note}")
                except Exception as exc:
                    print(f"[ERROR]   Binance Futures API ({s.exchange_mode}): {type(exc).__name__}")
            else:
                print("[OK]      Binance Futures API: BINANCE_API_KEY & BINANCE_API_SECRET are SET (paper mode)")
        else:
            print(
                "[MISSING] Binance Futures API: BINANCE_API_KEY/BINANCE_API_SECRET empty "
                "(optional until ready for Testnet/Mainnet orders)"
            )
    elif venue == "lighter":
        print("[INFO]    Lighter DEX selected (adapter skeleton — see KNOWN-001 in BUG_LOG.md)")
    else:
        try:
            mids = HyperliquidPublicData(testnet=False).fetch_all_mids()
            prices = {sym: mids.get(sym) for sym in ("BTC", "ETH", "SOL")}
            print(f"[OK]      Hyperliquid Public (Live Prices): {prices}")
        except Exception as exc:
            print(f"[ERROR]   Hyperliquid Public: {type(exc).__name__}")

        hl_addr = bool(s.hyperliquid_account_address.strip())
        hl_key = bool(s.hyperliquid_api_wallet_private_key.strip())
        if hl_addr and hl_key:
            print("[OK]      Hyperliquid Wallet: address & API wallet private key are SET")
        else:
            print("[MISSING] Hyperliquid Wallet: lines 41-42 empty (optional until ready for Testnet/Live orders)")


if __name__ == "__main__":
    main()
