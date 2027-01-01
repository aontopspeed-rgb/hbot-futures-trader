#!/usr/bin/env python3
"""Read-only Weekly Macro & Bot Risk Brief pushed to Telegram (Monday 08:00 ICT).

Designed to run standalone inside the hyperliquid-hbot container via GCP cron:
  0 1 * * 1  (01:00 UTC = 08:00 Asia/Bangkok)

Does NOT touch trading execution logic, open orders, or .env files.
"""
from __future__ import annotations

import argparse
import html
import logging
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

from hbot.ai.gemini_client import GeminiBrain
from hbot.config import Settings
from hbot.integrations.supabase_store import SupabaseStore
from hbot.integrations.telegram_notify import TelegramNotifier

logger = logging.getLogger("weekly_macro_brief")

ICT = timezone(timedelta(hours=7))
THAI_DAYS = ("จ.", "อ.", "พ.", "พฤ.", "ศ.", "ส.", "อา.")
THAI_MONTHS = (
    "",
    "ม.ค.",
    "ก.พ.",
    "มี.ค.",
    "เม.ย.",
    "พ.ค.",
    "มิ.ย.",
    "ก.ค.",
    "ส.ค.",
    "ก.ย.",
    "ต.ค.",
    "พ.ย.",
    "ธ.ค.",
)

MACRO_KEYWORDS = (
    "fomc",
    "federal funds",
    "cpi",
    "non-farm",
    "nonfarm",
    "nfp",
    "pce",
    "powell",
    "gdp",
)

FF_THIS_WEEK_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FF_NEXT_WEEK_URL = "https://nfs.faireconomy.media/ff_calendar_nextweek.json"
FNG_URL = "https://api.alternative.me/fng/?limit=2"
COINTELEGRAPH_RSS_URL = "https://cointelegraph.com/rss"
GOOGLE_NEWS_RSS_URL = (
    "https://news.google.com/rss/search"
    "?q=(Bitcoin+OR+Ethereum+OR+Solana+OR+BNB+OR+Binance+OR+FOMC+OR+CPI)+when:3d"
    "&hl=en-US&gl=US&ceid=US:en"
)
DASHBOARD_URL = "https://hbot-dashboard.pages.dev/"
USER_AGENT = "Mozilla/5.0 (compatible; HBotMacroBrief/1.0)"
MAX_TELEGRAM_CHARS = 3800


def format_thai_ict(dt: datetime) -> str:
    local = dt.astimezone(ICT)
    return (
        f"{THAI_DAYS[local.weekday()]} {local.day} {THAI_MONTHS[local.month]} "
        f"{local.strftime('%H:%M')} น."
    )


def _parse_iso_datetime(raw: str) -> Optional[datetime]:
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def filter_and_format_us_macro_events(
    raw_events: List[Dict[str, Any]],
    now_utc: Optional[datetime] = None,
    lookahead_days: int = 7,
) -> List[Dict[str, Any]]:
    """Filter USD High-impact or major macro keyword events inside [now-2h, now+7d]."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    win_start = now - timedelta(hours=2)
    win_end = now + timedelta(days=lookahead_days)

    seen = set()
    selected: List[Tuple[datetime, Dict[str, Any]]] = []
    for item in raw_events:
        if not isinstance(item, dict):
            continue
        country = str(item.get("country", "")).strip().upper()
        if country != "USD":
            continue
        title = str(item.get("title", "")).strip()
        date_raw = str(item.get("date", "")).strip()
        if not title or not date_raw:
            continue
        key = (title.lower(), date_raw)
        if key in seen:
            continue

        impact = str(item.get("impact", "")).strip().title()
        title_low = title.lower()
        is_key_macro = any(kw in title_low for kw in MACRO_KEYWORDS)
        if impact != "High" and not is_key_macro:
            continue

        dt = _parse_iso_datetime(date_raw)
        if dt is None:
            continue
        dt_utc = dt.astimezone(timezone.utc)
        if dt_utc < win_start or dt_utc > win_end:
            continue

        seen.add(key)
        selected.append(
            (
                dt_utc,
                {
                    "title": title,
                    "impact": impact or "Medium",
                    "is_key_macro": is_key_macro,
                    "iso_utc": dt_utc.isoformat(),
                    "time_th": format_thai_ict(dt_utc),
                    "forecast": str(item.get("forecast", "") or "").strip(),
                    "previous": str(item.get("previous", "") or "").strip(),
                },
            )
        )

    selected.sort(key=lambda pair: pair[0])
    return [ev for _, ev in selected]


def fetch_us_macro_events(now_utc: Optional[datetime] = None) -> List[Dict[str, Any]]:
    now = (now_utc or datetime.now(timezone.utc)).astimezone(ICT)
    raw: List[Dict[str, Any]] = []
    headers = {"User-Agent": USER_AGENT}
    with httpx.Client(timeout=12.0, follow_redirects=True, headers=headers) as client:
        try:
            r = client.get(FF_THIS_WEEK_URL)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, list):
                    raw.extend(data)
        except Exception as exc:
            logger.warning("Failed fetching thisweek calendar: %s", exc)

        events = filter_and_format_us_macro_events(raw, now_utc=now)
        # Fetch nextweek on Fri/Sat/Sun (ICT) or if no upcoming events found in thisweek
        if now.weekday() >= 4 or not events:
            try:
                r2 = client.get(FF_NEXT_WEEK_URL)
                if r2.status_code == 200:
                    data2 = r2.json()
                    if isinstance(data2, list):
                        raw.extend(data2)
            except Exception as exc:
                logger.warning("Failed fetching nextweek calendar: %s", exc)
            events = filter_and_format_us_macro_events(raw, now_utc=now)

    return events


def fetch_fear_greed() -> Optional[Dict[str, Any]]:
    headers = {"User-Agent": USER_AGENT}
    try:
        with httpx.Client(timeout=10.0, follow_redirects=True, headers=headers) as client:
            resp = client.get(FNG_URL)
            resp.raise_for_status()
            rows = resp.json().get("data", [])
            if not isinstance(rows, list) or not rows:
                return None
            latest = rows[0]
            prev = rows[1] if len(rows) > 1 else {}
            return {
                "value": int(latest.get("value", 0)),
                "classification": str(latest.get("value_classification", "Unknown")),
                "prev_value": int(prev.get("value")) if prev.get("value") is not None else None,
            }
    except Exception as exc:
        logger.warning("Failed fetching Fear & Greed: %s", exc)
        return None


def parse_rss_titles(xml_text: str, limit: int = 6) -> List[str]:
    """Parse RSS XML safely and return up to `limit` non-empty item titles."""
    if not xml_text or not xml_text.strip():
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    titles: List[str] = []
    seen = set()
    for item in root.findall(".//item"):
        title_el = item.find("title")
        if title_el is None or not title_el.text:
            continue
        cleaned = " ".join(title_el.text.strip().split())
        if not cleaned or cleaned.lower() in seen:
            continue
        seen.add(cleaned.lower())
        titles.append(cleaned)
        if len(titles) >= limit:
            break
    return titles


def fetch_headlines(per_source: int = 6) -> List[str]:
    headers = {"User-Agent": USER_AGENT}
    combined: List[str] = []
    seen = set()
    feeds = (
        ("Cointelegraph", COINTELEGRAPH_RSS_URL),
        ("GoogleNews", GOOGLE_NEWS_RSS_URL),
    )
    with httpx.Client(timeout=12.0, follow_redirects=True, headers=headers) as client:
        for name, url in feeds:
            try:
                resp = client.get(url)
                resp.raise_for_status()
                for t in parse_rss_titles(resp.text, limit=per_source):
                    if t.lower() not in seen:
                        seen.add(t.lower())
                        combined.append(t)
            except Exception as exc:
                logger.warning("Failed fetching RSS feed %s: %s", name, exc)
    return combined


def _deterministic_summary(
    events: List[Dict[str, Any]],
    fng: Optional[Dict[str, Any]],
    headlines: List[str],
) -> Dict[str, Any]:
    has_key_macro = any(bool(ev.get("is_key_macro")) for ev in events)
    fng_val = fng.get("value") if fng else None
    extreme_fng = isinstance(fng_val, int) and (fng_val <= 20 or fng_val >= 80)

    if has_key_macro or extreme_fng:
        risk_level = "HIGH"
    elif events:
        risk_level = "ELEVATED"
    else:
        risk_level = "NORMAL"

    bullets = headlines[:3] if headlines else ["ไม่สามารถดึงหัวข้อข่าวล่าสุดได้ในรอบนี้"]
    if has_key_macro:
        advice = "สัปดาห์นี้มีข่าวแดงใหญ่สหรัฐฯ ระวังไส้เทียนสะบัดช่วงเวลาประกาศ ปล่อยระบบคุม SL/TP ตามปกติ และใช้ /pause เฉพาะข่าวช็อกเชิงระบบจริงๆ"
    else:
        advice = "ไม่ต้องแทรกแซงบอทในความผันผวนปกติ ใช้ /pause เฉพาะกรณีเกิดข่าวช็อกเชิงระบบ (แฮ็กกระดานใหญ่/Stablecoin หลุด Peg/สงครามใหญ่)"

    return {
        "summary_bullets_th": bullets,
        "risk_level": risk_level,
        "bot_advice_th": advice,
        "source": "FALLBACK",
    }


def summarize_with_gemini(
    settings: Settings,
    events: List[Dict[str, Any]],
    fng: Optional[Dict[str, Any]],
    headlines: List[str],
) -> Dict[str, Any]:
    brain = GeminiBrain(settings)
    if not brain.enabled or (not events and not headlines and not fng):
        return _deterministic_summary(events, fng, headlines)

    events_txt = (
        "\n".join(f"- {ev['time_th']} | {ev['title']} ({ev['impact']})" for ev in events[:8])
        if events
        else "- ไม่มีข่าวแดงสหรัฐฯ สำคัญใน 7 วันข้างหน้า"
    )
    headlines_txt = (
        "\n".join(f"- {h}" for h in headlines[:12])
        if headlines
        else "- ไม่มีพาดหัวข่าว"
    )
    fng_txt = (
        f"{fng['value']} ({fng['classification']})"
        if fng is not None
        else "ไม่มีข้อมูล"
    )

    prompt = (
        "คุณคือผู้ช่วย Quant สำหรับบอทเทรด Futures สายรันเทรนด์ (HBot Futures, ETH/SOL/BNB, 1h CTA, ADX 22)\n"
        "จงสรุปข้อมูลจริงที่ให้มาด้านล่างเท่านั้น ห้ามแต่งข่าว ห้ามเดาราคา ห้ามเชียร์เกินจริง\n"
        "ตอบเป็น JSON เท่านั้นที่มีคีย์:\n"
        '{"summary_bullets_th": ["สรุปสั้น 1", "สรุปสั้น 2", "สรุปสั้น 3"], '
        '"risk_level": "NORMAL" | "ELEVATED" | "HIGH", '
        '"bot_advice_th": "คำแนะนำสั้น 1-2 ประโยคแบบพี่/ผม (เตือนไม่ให้แทรกแซงความผันผวนปกติ และใช้ /pause เฉพาะข่าวช็อกเชิงระบบ)"}\n\n'
        f"Fear & Greed Index: {fng_txt}\n\n"
        f"ปฏิทินข่าวแดงสหรัฐฯ (เวลาไทย):\n{events_txt}\n\n"
        f"พาดหัวข่าวล่าสุด:\n{headlines_txt}"
    )

    try:
        parsed = brain._call_json(settings.gemini_flash_model, prompt, timeout_sec=15.0)
        raw_bullets = parsed.get("summary_bullets_th")
        bullets = [str(b).strip() for b in raw_bullets if str(b).strip()][:3] if isinstance(raw_bullets, list) else []
        risk_level = str(parsed.get("risk_level", "NORMAL")).strip().upper()
        if risk_level not in ("NORMAL", "ELEVATED", "HIGH"):
            risk_level = "NORMAL"
        advice = str(parsed.get("bot_advice_th", "")).strip()
        if not bullets or not advice:
            return _deterministic_summary(events, fng, headlines)
        return {
            "summary_bullets_th": bullets,
            "risk_level": risk_level,
            "bot_advice_th": advice,
            "source": "GEMINI",
        }
    except Exception as exc:
        logger.warning("Gemini macro summary failed; using deterministic fallback: %s", exc)
        return _deterministic_summary(events, fng, headlines)


def fetch_bot_summary(settings: Settings, now_utc: Optional[datetime] = None) -> Dict[str, Any]:
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = now - timedelta(days=7)
    out: Dict[str, Any] = {
        "available": False,
        "equity": settings.equity_cap_usd if settings.equity_cap_usd > 0 else settings.initial_capital,
        "symbols": settings.symbols,
        "ai_mode": settings.ai_mode,
        "adaptive_mode": settings.adaptive_mode,
        "exchange_mode": settings.exchange_mode,
        "open_pos": None,
        "total_trades": 0,
        "trades_7d": 0,
        "pnl_7d": 0.0,
        "win_rate_pct": 0.0,
        "profit_factor": 0.0,
    }
    try:
        store = SupabaseStore(settings)
        if not store.enabled:
            return out
        hb = store.fetch_heartbeat()
        cfg = store.fetch_config()
        pos = store.fetch_open_position()
        trades = store.fetch_recent_trades(limit=200)

        out["available"] = True
        if hb and hb.get("current_equity") is not None:
            out["equity"] = float(hb["current_equity"])
        if hb and hb.get("exchange_mode"):
            out["exchange_mode"] = str(hb["exchange_mode"])
        if cfg:
            syms = cfg.get("symbols")
            if isinstance(syms, list) and syms:
                out["symbols"] = [str(s) for s in syms]
            if cfg.get("ai_mode"):
                out["ai_mode"] = str(cfg["ai_mode"])
            if cfg.get("adaptive_mode"):
                out["adaptive_mode"] = str(cfg["adaptive_mode"])
        if pos:
            out["open_pos"] = (
                f"{pos.get('symbol', '?')} {pos.get('side', '?')} "
                f"{pos.get('leverage', '')}x"
                + (" (TP1✓)" if pos.get("tp1_filled") else "")
            )

        out["total_trades"] = len(trades)
        gross_win = 0.0
        gross_loss = 0.0
        wins = 0
        trades_7d = 0
        pnl_7d = 0.0
        for t in trades:
            net = float(t.get("net_pnl", 0.0) or 0.0)
            if net > 0:
                wins += 1
                gross_win += net
            else:
                gross_loss += abs(net)
            closed_dt = _parse_iso_datetime(str(t.get("closed_at", "") or ""))
            if closed_dt is not None and closed_dt.astimezone(timezone.utc) >= cutoff:
                trades_7d += 1
                pnl_7d += net

        out["trades_7d"] = trades_7d
        out["pnl_7d"] = pnl_7d
        if trades:
            out["win_rate_pct"] = (wins / len(trades)) * 100.0
            out["profit_factor"] = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
        return out
    except Exception as exc:
        logger.warning("Failed fetching Supabase bot summary: %s", exc)
        return out


def build_telegram_html(
    *,
    now_utc: datetime,
    events: List[Dict[str, Any]],
    fng: Optional[Dict[str, Any]],
    summary: Dict[str, Any],
    bot_info: Dict[str, Any],
) -> str:
    esc = html.escape
    risk = str(summary.get("risk_level", "NORMAL")).upper()
    risk_badge = {
        "HIGH": "🔴 HIGH",
        "ELEVATED": "🟡 ELEVATED",
        "NORMAL": "🟢 NORMAL",
    }.get(risk, "🟢 NORMAL")

    lines: List[str] = [
        f"🗞 <b>Weekly Macro &amp; Bot Brief</b> ({esc(format_thai_ict(now_utc))})",
        "",
        "📅 <b>1. ปฏิทินข่าวแดงสหรัฐฯ (7 วันข้างหน้า)</b>",
    ]
    if events:
        for ev in events[:6]:
            tag = "🔥" if ev.get("is_key_macro") else "•"
            extra = ""
            if ev.get("forecast"):
                extra = f" [คาด: {esc(ev['forecast'])}]"
            lines.append(
                f"{tag} <code>{esc(ev['time_th'])}</code> — {esc(ev['title'])}{extra}"
            )
    else:
        lines.append("• สัปดาห์นี้ไม่มีข่าวแดงใหญ่ระดับ FOMC/CPI/NFP")

    lines.extend(["", "🌡 <b>2. ตลาดคริปโต &amp; ข่าวสำคัญ</b>"])
    if fng is not None:
        prev_txt = f" (ก่อนหน้า {fng['prev_value']})" if fng.get("prev_value") is not None else ""
        lines.append(
            f"• Fear &amp; Greed: <b>{fng['value']} ({esc(fng['classification'])})</b>{esc(prev_txt)} | ระดับเสี่ยงข่าว: <b>{esc(risk_badge)}</b>"
        )
    else:
        lines.append(f"• Fear &amp; Greed: ไม่มีข้อมูล | ระดับเสี่ยงข่าว: <b>{esc(risk_badge)}</b>")

    for b in summary.get("summary_bullets_th", [])[:3]:
        lines.append(f"• {esc(str(b))}")
    if summary.get("source") == "FALLBACK":
        lines.append("<i>(โหมดสำรอง: แสดงหัวข้อข่าวดิบเนื่องจาก AI ไม่ตอบสนองชั่วคราว)</i>")

    syms_str = "/".join(bot_info.get("symbols") or [])
    pos_str = bot_info.get("open_pos") or "ว่าง (กำลังสแกน)"
    lines.extend(
        [
            "",
            "🤖 <b>3. สรุปพอร์ตบอท HBot Futures</b>",
            f"• สถานะ: <code>{esc(str(bot_info.get('exchange_mode', 'testnet')))}</code> | คู่: <code>{esc(syms_str)}</code> | โหมด: <code>{esc(str(bot_info.get('adaptive_mode', 'STATIC')))}</code> / <code>{esc(str(bot_info.get('ai_mode', 'RULE_ONLY')))}</code>",
            f"• Equity: <b>${float(bot_info.get('equity', 100.0)):.2f}</b> | ไม้เปิดอยู่: {esc(pos_str)}",
            f"• 7 วันล่าสุด: <b>{int(bot_info.get('trades_7d', 0))} ไม้</b> (Net {float(bot_info.get('pnl_7d', 0.0)):+.2f}$) | สะสม: {int(bot_info.get('total_trades', 0))} ไม้ (WR {float(bot_info.get('win_rate_pct', 0.0)):.1f}%, PF {float(bot_info.get('profit_factor', 0.0)):.2f})",
            "",
            "🛡 <b>4. คำแนะนำสั้นๆ</b>",
            esc(str(summary.get("bot_advice_th", ""))),
            f"• Dashboard: {DASHBOARD_URL}",
        ]
    )

    msg = "\n".join(lines)
    if len(msg) > MAX_TELEGRAM_CHARS:
        msg = msg[: MAX_TELEGRAM_CHARS - 20].rstrip() + "\n…(ตัดข้อความส่วนเกิน)"
    return msg


def main() -> int:
    parser = argparse.ArgumentParser(description="Send weekly macro & bot risk brief to Telegram.")
    parser.add_argument("--dry-run", action="store_true", help="Print formatted message without sending to Telegram.")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    for noisy in ("httpx", "httpx2", "httpcore", "hpack"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    settings = Settings()
    now_utc = datetime.now(timezone.utc)

    events = fetch_us_macro_events(now_utc=now_utc)
    fng = fetch_fear_greed()
    headlines = fetch_headlines(per_source=6)
    summary = summarize_with_gemini(settings, events, fng, headlines)
    bot_info = fetch_bot_summary(settings, now_utc=now_utc)

    message = build_telegram_html(
        now_utc=now_utc,
        events=events,
        fng=fng,
        summary=summary,
        bot_info=bot_info,
    )

    if args.dry_run:
        print(message)
        logger.info("Dry run complete | events=%d headlines=%d source=%s chars=%d", len(events), len(headlines), summary.get("source"), len(message))
        return 0

    notifier = TelegramNotifier(settings)
    sent = notifier.send(message)
    print(f"Telegram sent: {sent} | events={len(events)} | headlines={len(headlines)} | source={summary.get('source')} | chars={len(message)}")
    return 0 if sent else 1


if __name__ == "__main__":
    raise SystemExit(main())
