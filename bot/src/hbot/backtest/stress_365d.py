from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from rich.console import Console
from rich.table import Table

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
    best = 0
    cur = 0
    for t in trades:
        if t["net_pnl"] <= 0:
            cur += 1
            if cur > best:
                best = cur
        else:
            cur = 0
    return best


def _monthly_breakdown(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in trades:
        month = str(t["closed_at"])[:7]
        buckets[month].append(t)
    out = []
    for m in sorted(buckets.keys()):
        ts = buckets[m]
        n = len(ts)
        wins = sum(1 for t in ts if t["net_pnl"] > 0)
        net = sum(t["net_pnl"] for t in ts)
        fees = sum(t["fee_usd"] for t in ts)
        out.append(
            {
                "month": m,
                "trades": n,
                "wins": wins,
                "win_rate_pct": round(100.0 * wins / n, 1) if n > 0 else 0.0,
                "net_pnl_usd": round(net, 2),
                "fee_usd": round(fees, 2),
            }
        )
    return out


def run_stress_365d() -> Dict[str, Any]:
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

    symbols = ["BTC", "ETH", "SOL"]
    console.print("[bold cyan]Fetching 365-day 1h/4h/1d historical data (Binance Vision public API)...[/bold cyan]")
    datasets = {}
    date_ranges = {}
    for sym in symbols:
        df1h = enrich_1h_entry(hist.fetch_candles(sym, "1h", 365.0, use_cache=True))
        df4h = enrich_4h_context(hist.fetch_candles(sym, "4h", 400.0, use_cache=True))
        df1d = resample_4h_to_1d(hist.fetch_candles(sym, "4h", 450.0, use_cache=True))
        merged = align_htf_to_1h(df1h, df4h, df1d)
        datasets[sym] = merged
        t0 = datetime.fromtimestamp(int(merged.iloc[0]["open_time_ms"]) / 1000.0, tz=timezone.utc)
        t1 = datetime.fromtimestamp(int(merged.iloc[-1]["open_time_ms"]) / 1000.0, tz=timezone.utc)
        date_ranges[sym] = {
            "bars_1h": int(len(merged)),
            "from_utc": t0.strftime("%Y-%m-%d %H:%M"),
            "to_utc": t1.strftime("%Y-%m-%d %H:%M"),
        }
        console.print(f"  {sym}: {len(merged)} bars (1h) | {t0:%Y-%m-%d} -> {t1:%Y-%m-%d} UTC")

    start_ms, split_ms, end_ms = compute_walk_forward_split(datasets, train_ratio=0.70)
    split_dt = datetime.fromtimestamp(split_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    console.print(f"[dim]Walk-forward split (70% IS ~255d / 30% UNTOUCHED OOS ~110d): {split_dt}[/dim]\n")

    competitors = [
        ("h1_pullback_cta", [ALL_STRATEGIES["h1_pullback_cta"]], 0.50, 2.2),
        ("h1_donchian_48", [ALL_STRATEGIES["h1_donchian_48"]], 0.40, 2.5),
        ("round3_combined", [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]], 0.45, 2.3),
    ]

    stages = [
        ("STAGE1_100", 100.0, 80.0, 250.0),
        ("STAGE2_300_10KTHB", 300.0, 240.0, 750.0),
    ]

    records: List[Dict[str, Any]] = []
    for stage_name, capital, floor_usd, max_ntl in stages:
        for venue in ("hyperliquid", "lighter"):
            for label, strats, tp1_ratio, trail_mult in competitors:
                settings = Settings(
                    timeframe="1h",
                    exchange_venue=venue,
                    initial_capital=capital,
                    equity_floor_usd=floor_usd,
                    max_notional_usd=max_ntl,
                    tp1_close_ratio=tp1_ratio,
                    be_fee_buffer_pct=0.0010,
                    time_stop_minutes=0,  # CTA runners trail out naturally
                    runner_trail_atr_mult=trail_mult,
                )
                bt = WalkForwardBacktester(settings, meta_map)
                for win_name, s_ms, e_ms in (
                    ("IN_SAMPLE", start_ms, split_ms),
                    ("OUT_OF_SAMPLE", split_ms, end_ms),
                    ("FULL", start_ms, end_ms),
                ):
                    m = bt.run(
                        label=label,
                        datasets=datasets,
                        strategies=strats,
                        start_ms=s_ms,
                        end_ms=e_ms,
                        window_name=win_name,
                        bar_minutes=60,
                        runner_trail_atr_mult=trail_mult,
                    )
                    monthly = _monthly_breakdown(m.trades) if win_name == "FULL" else []
                    item = {k: v for k, v in asdict(m).items() if k not in ("trades", "equity_curve")}
                    item["stage"] = stage_name
                    item["equity_floor_usd"] = floor_usd
                    item["floor_hit"] = bool(m.end_equity <= floor_usd or m.max_drawdown_pct >= 20.0)
                    item["longest_losing_streak"] = _longest_losing_streak(m.trades)
                    item["monthly"] = monthly
                    item["winning_months"] = sum(1 for mo in monthly if mo["net_pnl_usd"] > 0)
                    item["total_months"] = len(monthly)
                    item["equity_curve"] = m.equity_curve[::12]  # ~2 points/day keeps JSON sleek
                    records.append(item)

    table = Table(title="365-Day (1-Full-Year) Round 3 CTA Walk-Forward Stress Test (BTC/ETH/SOL 1h+4h+1d)")
    for col in ("Stage", "Venue", "Strategy", "Window", "Trades", "Win%", "Net($)", "Ret%", "Fee($)", "PF", "MaxDD%", "LStr", "WinMo"):
        table.add_column(col, justify="right" if col not in ("Stage", "Venue", "Strategy", "Window") else "left")

    for r in records:
        st_color = "green" if r["net_pnl_usd"] > 0 else ("red" if r["net_pnl_usd"] < 0 else "white")
        win_mo = f"{r['winning_months']}/{r['total_months']}" if r["total_months"] else "-"
        table.add_row(
            r["stage"],
            r["venue"],
            r["label"],
            r["window"],
            str(r["trades_count"]),
            f"{r['win_rate_pct']:.1f}%",
            f"[{st_color}]{r['net_pnl_usd']:+.2f}[/{st_color}]",
            f"{r['return_pct']:+.2f}%",
            f"{r['total_fee_usd']:.2f}",
            f"{r['profit_factor']:.2f}",
            f"{r['max_drawdown_pct']:.2f}%",
            str(r["longest_losing_streak"]),
            win_mo,
        )
    console.print(table)

    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "data_source": "Binance Vision public klines (BTCUSDT/ETHUSDT/SOLUSDT) + Hyperliquid szDecimals",
        "timeframe": "1h (4h + 1d aligned, zero look-ahead)",
        "lookback_days": 365,
        "split_utc": split_dt,
        "symbols": symbols,
        "date_ranges": date_ranges,
        "results": records,
    }

    reports_dir = Path("reports")
    reports_dir.mkdir(parents=True, exist_ok=True)
    out_path = reports_dir / "stress_365d_latest.json"
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(f"\n[bold green]Saved report:[/bold green] {out_path.resolve()}")
    return report


def main() -> None:
    run_stress_365d()


if __name__ == "__main__":
    main()
