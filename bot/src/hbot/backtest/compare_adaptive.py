from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from rich.console import Console
from rich.table import Table

from hbot.adaptive.playbook import DynamicPlaybook
from hbot.backtest.engine import WalkForwardBacktester, compute_walk_forward_split
from hbot.config import Settings
from hbot.data.historical_data import BinanceVisionHistoricalData
from hbot.data.hyperliquid_data import HyperliquidPublicData
from hbot.indicators import (
    align_htf_to_1h,
    enrich_1h_entry,
    enrich_4h_context,
    resample_4h_to_1d,
)
from hbot.models import AssetMeta
from hbot.strategies.registry import ALL_STRATEGIES


def _longest_losing_streak(trades: List[Dict[str, Any]]) -> int:
    best = cur = 0
    for t in trades:
        if t["net_pnl"] <= 0:
            cur += 1
            best = max(best, cur)
        else:
            cur = 0
    return best


def run_compare_adaptive() -> Dict[str, Any]:
    console = Console()
    cache_dir = Path("data/cache")
    hist = BinanceVisionHistoricalData(cache_dir=cache_dir)
    hl_pub = HyperliquidPublicData(testnet=False, cache_dir=cache_dir)

    try:
        meta_map = hl_pub.fetch_meta()
    except Exception:
        meta_map = {
            "BTC": AssetMeta("BTC", 5, 40),
            "ETH": AssetMeta("ETH", 4, 25),
            "SOL": AssetMeta("SOL", 2, 20),
        }

    datasets = {}
    for sym in ("BTC", "ETH", "SOL"):
        df1h = enrich_1h_entry(hist.fetch_candles(sym, "1h", 365.0, use_cache=True))
        df4h = enrich_4h_context(hist.fetch_candles(sym, "4h", 400.0, use_cache=True))
        df1d = resample_4h_to_1d(hist.fetch_candles(sym, "4h", 450.0, use_cache=True))
        datasets[sym] = align_htf_to_1h(df1h, df4h, df1d)

    start_ms, split_ms, end_ms = compute_walk_forward_split(datasets, train_ratio=0.70)
    split_dt = datetime.fromtimestamp(split_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    playbook = DynamicPlaybook()

    competitors = [
        ("h1_pullback_cta", [ALL_STRATEGIES["h1_pullback_cta"]], 0.50, 2.2),
        ("round3_combined", [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]], 0.45, 2.3),
    ]
    stages = [
        ("STAGE1_100", 100.0, 80.0, 250.0),
        ("STAGE2_300_10KTHB", 300.0, 240.0, 750.0),
    ]

    rows: List[Dict[str, Any]] = []
    for stage_name, capital, floor_usd, max_ntl in stages:
        for venue in ("hyperliquid", "lighter"):
            for label, strats, tp1_ratio, trail_mult in competitors:
                for is_adaptive in (False, True):
                    settings = Settings(
                        timeframe="1h",
                        exchange_venue=venue,
                        initial_capital=capital,
                        equity_floor_usd=floor_usd,
                        max_notional_usd=max_ntl,
                        tp1_close_ratio=tp1_ratio,
                        be_fee_buffer_pct=0.0010,
                        time_stop_minutes=0,
                        runner_trail_atr_mult=trail_mult,
                        playbook=playbook,
                    )
                    m = WalkForwardBacktester(settings, meta_map).run(
                        label=label,
                        datasets=datasets,
                        strategies=strats,
                        start_ms=start_ms,
                        end_ms=end_ms,
                        window_name="FULL",
                        bar_minutes=60,
                        runner_trail_atr_mult=trail_mult,
                        adaptive=is_adaptive,
                        playbook=playbook,
                    )
                    calmar = round(m.return_pct / m.max_drawdown_pct, 2) if m.max_drawdown_pct > 0 else 0.0
                    rows.append(
                        {
                            "stage": stage_name,
                            "venue": venue,
                            "strategy": label,
                            "mode": "ADAPTIVE" if is_adaptive else "STATIC",
                            "trades_count": m.trades_count,
                            "win_rate_pct": m.win_rate_pct,
                            "net_pnl_usd": m.net_pnl_usd,
                            "return_pct": m.return_pct,
                            "total_fee_usd": m.total_fee_usd,
                            "profit_factor": m.profit_factor,
                            "max_drawdown_pct": m.max_drawdown_pct,
                            "return_to_dd": calmar,
                            "longest_losing_streak": _longest_losing_streak(m.trades),
                        }
                    )

    table = Table(title="365-Day Static vs Bounded Adaptive Comparison (Round 3 CTA)")
    for col in ("Stage", "Venue", "Strategy", "Mode", "Trades", "Win%", "Net($)", "Ret%", "PF", "MaxDD%", "Ret/DD", "LStr"):
        table.add_column(col, justify="right" if col not in ("Stage", "Venue", "Strategy", "Mode") else "left")

    for r in rows:
        color = "green" if r["mode"] == "ADAPTIVE" else "white"
        table.add_row(
            r["stage"],
            r["venue"],
            r["strategy"],
            f"[{color}]{r['mode']}[/{color}]",
            str(r["trades_count"]),
            f"{r['win_rate_pct']:.1f}%",
            f"{r['net_pnl_usd']:+.2f}",
            f"{r['return_pct']:+.2f}%",
            f"{r['profit_factor']:.2f}",
            f"{r['max_drawdown_pct']:.2f}%",
            f"{r['return_to_dd']:.2f}",
            str(r["longest_losing_streak"]),
        )
    console.print(table)

    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "lookback_days": 365,
        "split_utc": split_dt,
        "results": rows,
    }
    out_path = Path("reports/adaptive_comparison_latest.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(f"\n[bold green]Saved report:[/bold green] {out_path.resolve()}")
    return report


def main() -> None:
    run_compare_adaptive()


if __name__ == "__main__":
    main()
