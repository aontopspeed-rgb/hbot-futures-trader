from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path


def _load_brief_module():
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "weekly_macro_brief.py"
    spec = importlib.util.spec_from_file_location("weekly_macro_brief", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_filter_and_format_us_macro_events():
    mod = _load_brief_module()
    now_utc = datetime(2027, 1, 4, 1, 0, tzinfo=timezone.utc)  # Mon 08:00 ICT
    raw = [
        {
            "title": "Non-Farm Employment Change",
            "country": "USD",
            "date": "2027-01-08T08:30:00-05:00",  # 13:30 UTC = 20:30 ICT
            "impact": "High",
            "forecast": "180K",
        },
        {
            "title": "Non-Farm Employment Change",  # Duplicate
            "country": "USD",
            "date": "2027-01-08T08:30:00-05:00",
            "impact": "High",
        },
        {
            "title": "FOMC Meeting Minutes",
            "country": "USD",
            "date": "2027-01-06T19:00:00Z",  # Thu 02:00 ICT
            "impact": "Medium",  # Kept because keyword matches FOMC
        },
        {
            "title": "ECB Rate Decision",
            "country": "EUR",  # Non-USD ignored
            "date": "2027-01-07T13:15:00Z",
            "impact": "High",
        },
        {
            "title": "Natural Gas Storage",
            "country": "USD",
            "date": "2027-01-07T15:30:00Z",
            "impact": "Low",  # Low impact non-keyword ignored
        },
        {
            "title": "US CPI m/m",
            "country": "USD",
            "date": "2027-01-20T13:30:00Z",  # Outside 7-day window
            "impact": "High",
        },
    ]

    events = mod.filter_and_format_us_macro_events(raw, now_utc=now_utc, lookahead_days=7)
    assert len(events) == 2
    assert events[0]["title"] == "FOMC Meeting Minutes"
    assert events[0]["time_th"] == "พฤ. 7 ม.ค. 02:00 น."
    assert events[1]["title"] == "Non-Farm Employment Change"
    assert events[1]["time_th"] == "ศ. 8 ม.ค. 20:30 น."


def test_parse_rss_titles_valid_and_malformed():
    mod = _load_brief_module()
    xml_ok = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <item><title>  Bitcoin   tests key level  </title></item>
        <item><title>Bitcoin tests key level</title></item>
        <item><title>Solana network upgrade complete</title></item>
        <item><title></title></item>
      </channel>
    </rss>"""
    titles = mod.parse_rss_titles(xml_ok, limit=5)
    assert titles == ["Bitcoin tests key level", "Solana network upgrade complete"]
    assert mod.parse_rss_titles("<rss><broken", limit=5) == []
    assert mod.parse_rss_titles("", limit=5) == []


def test_build_telegram_html_escaping_and_modes():
    mod = _load_brief_module()
    now_utc = datetime(2027, 1, 4, 1, 0, tzinfo=timezone.utc)
    bot_info = {
        "equity": 102.35,
        "symbols": ["ETH", "SOL", "BNB"],
        "ai_mode": "RULE_ONLY",
        "adaptive_mode": "STATIC",
        "exchange_mode": "testnet",
        "open_pos": None,
        "total_trades": 4,
        "trades_7d": 2,
        "pnl_7d": 2.35,
        "win_rate_pct": 50.0,
        "profit_factor": 1.62,
    }

    msg_empty = mod.build_telegram_html(
        now_utc=now_utc,
        events=[],
        fng={"value": 19, "classification": "Extreme Fear", "prev_value": 24},
        summary={
            "summary_bullets_th": ["ข่าวทดสอบ <script>&\"alert\"</script>"],
            "risk_level": "HIGH",
            "bot_advice_th": "ระวัง <volatility> & งดแทรกแซง",
            "source": "FALLBACK",
        },
        bot_info=bot_info,
    )
    assert "สัปดาห์นี้ไม่มีข่าวแดงใหญ่ระดับ FOMC/CPI/NFP" in msg_empty
    assert "&lt;script&gt;&amp;&quot;alert&quot;&lt;/script&gt;" in msg_empty
    assert "&lt;volatility&gt; &amp;" in msg_empty
    assert "โหมดสำรอง" in msg_empty
    assert "ETH/SOL/BNB" in msg_empty
    assert "$102.35" in msg_empty
    assert len(msg_empty) < 4000

    msg_ai = mod.build_telegram_html(
        now_utc=now_utc,
        events=[
            {
                "title": "CPI y/y <Flash>",
                "time_th": "พ. 6 ม.ค. 20:30 น.",
                "is_key_macro": True,
                "forecast": "2.7%",
            }
        ],
        fng=None,
        summary={
            "summary_bullets_th": ["สรุปจาก AI 1", "สรุปจาก AI 2"],
            "risk_level": "ELEVATED",
            "bot_advice_th": "ปล่อยบอททำงานตามระบบครับพี่",
            "source": "GEMINI",
        },
        bot_info={**bot_info, "open_pos": "ETH LONG 5x (TP1✓)"},
    )
    assert "CPI y/y &lt;Flash&gt;" in msg_ai
    assert "โหมดสำรอง" not in msg_ai
    assert "ELEVATED" in msg_ai
    assert "ETH LONG 5x" in msg_ai
    assert len(msg_ai) < 4000
