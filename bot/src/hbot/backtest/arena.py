from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

from rich.console import Console
from rich.table import Table

from hbot.backtest.engine import WalkForwardBacktester, compute_walk_forward_split
from hbot.config import Settings
from hbot.data.hyperliquid_data import HyperliquidPublicData
from hbot.indicators import align_htf_to_15m, enrich_15m_entry, enrich_1h, enrich_4h
from hbot.models import BacktestMetrics
from hbot.strategies.registry import ALL_STRATEGIES


def run_arena(lookback_days_15m: float = 55.0, lookback_days_1h: float = 90.0, lookback_days_4h: float = 120.0) -> Dict:
    console = Console()
    base_settings = Settings(timeframe="15m")
    cache_dir = Path("data/cache")
    public = HyperliquidPublicData(testnet=False, cache_dir=cache_dir)

    console.print("[bold cyan]Fetching live Hyperliquid 15m/1h/4h historical candles (~52 days)...[/bold cyan]")
    meta_map = public.fetch_meta()
    datasets = {}
    date_ranges = {}
    for sym in base_settings.symbols:
        df15 = enrich_15m_entry(public.fetch_candles(sym, "15m", lookback_days=lookback_days_15m, use_cache=True))
        df1h = enrich_1h(public.fetch_candles(sym, "1h", lookback_days=lookback_days_1h, use_cache=True))
        df4h = enrich_4h(public.fetch_candles(sym, "4h", lookback_days=lookback_days_4h, use_cache=True))
        merged = align_htf_to_15m(df15, df1h, df4h)
        datasets[sym] = merged
        if not merged.empty:
            t0 = datetime.fromtimestamp(int(merged.iloc[0]["open_time_ms"]) / 1000.0, tz=timezone.utc)
            t1 = datetime.fromtimestamp(int(merged.iloc[-1]["open_time_ms"]) / 1000.0, tz=timezone.utc)
            date_ranges[sym] = {
                "bars_15m": int(len(merged)),
                "from_utc": t0.strftime("%Y-%m-%d %H:%M"),
                "to_utc": t1.strftime("%Y-%m-%d %H:%M"),
            }
            console.print(f"  {sym}: {len(merged)} bars (15m) | {t0:%Y-%m-%d %H:%M} -> {t1:%Y-%m-%d %H:%M} UTC")

    start_ms, split_ms, end_ms = compute_walk_forward_split(datasets, train_ratio=0.70)
    split_dt = datetime.fromtimestamp(split_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    console.print(f"[dim]Walk-forward split (70% IS ~36.5d / 30% OOS ~15.7d): {split_dt}[/dim]\n")

    competitors = [
        ("htf_deep_pullback", [ALL_STRATEGIES["htf_deep_pullback"]]),
        ("htf_donchian_runner", [ALL_STRATEGIES["htf_donchian_runner"]]),
        ("round2_combined", [ALL_STRATEGIES["htf_deep_pullback"], ALL_STRATEGIES["htf_donchian_runner"]]),
    ]

    results: List[BacktestMetrics] = []
    for venue in ("hyperliquid", "lighter"):
        settings = Settings(
            timeframe="15m",
            exchange_venue=venue,
            time_stop_minutes=480,
            runner_trail_atr_mult=1.5,
        )
        bt = WalkForwardBacktester(settings, meta_map)
        for label, strats in competitors:
            for win_name, s_ms, e_ms in (
                ("IN_SAMPLE", start_ms, split_ms),
                ("OUT_OF_SAMPLE", split_ms, end_ms),
                ("FULL", start_ms, end_ms),
            ):
                results.append(
                    bt.run(
                        label=label,
                        datasets=datasets,
                        strategies=strats,
                        start_ms=s_ms,
                        end_ms=e_ms,
                        window_name=win_name,
                        bar_minutes=15,
                        runner_trail_atr_mult=settings.runner_trail_atr_mult,
                    )
                )

    table = Table(
        title=(
            f"Dual-Venue 52d Walk-Forward Arena — 15m/1h/4h "
            f"(${base_settings.initial_capital:.0f} Isolated {base_settings.leverage}x | Risk {base_settings.risk_per_trade_pct*100:.0f}%)"
        )
    )
    for col in ("Venue", "Strategy", "Window", "Trades", "Win%", "Net($)", "Fee($)", "PF", "MaxDD%", "Hold(m)", "TP1%"):
        table.add_column(col, justify="right" if col not in ("Venue", "Strategy", "Window") else "left")

    for r in results:
        pnl_style = "green" if r.net_pnl_usd > 0 else ("red" if r.net_pnl_usd < 0 else "white")
        table.add_row(
            r.venue,
            r.label,
            r.window,
            str(r.trades_count),
            f"{r.win_rate_pct:.1f}%",
            f"[{pnl_style}]{r.net_pnl_usd:+.2f}[/{pnl_style}]",
            f"{r.total_fee_usd:.2f}",
            f"{r.profit_factor:.2f}",
            f"{r.max_drawdown_pct:.2f}%",
            f"{r.avg_hold_minutes:.0f}",
            f"{r.tp1_hit_rate_pct:.1f}%",
        )
    console.print(table)

    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "timeframe": "15m (1h + 4h aligned)",
        "initial_capital_usd": base_settings.initial_capital,
        "leverage": base_settings.leverage,
        "risk_per_trade_pct": base_settings.risk_per_trade_pct,
        "maker_fee_rate": base_settings.maker_fee_rate,
        "taker_fee_rate": base_settings.taker_fee_rate,
        "slippage_bps": base_settings.slippage_bps,
        "lighter_slippage_bps": base_settings.lighter_slippage_bps,
        "tp1_close_ratio": base_settings.tp1_close_ratio,
        "be_fee_buffer_pct": base_settings.be_fee_buffer_pct,
        "time_stop_minutes": 480,
        "runner_trail_atr_mult": 1.5,
        "venues": ["hyperliquid", "lighter"],
        "symbols": base_settings.symbols,
        "split_utc": split_dt,
        "date_ranges": date_ranges,
        "results": [
            {
                **{k: v for k, v in asdict(r).items() if k != "trades"},
                "sample_trades": r.trades[-10:],
            }
            for r in results
        ],
    }

    reports_dir = Path("reports")
    reports_dir.mkdir(parents=True, exist_ok=True)
    out_path = reports_dir / "backtest_arena_latest.json"
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(f"\n[bold green]Saved report:[/bold green] {out_path.resolve()}")
    return report


def main() -> None:
    run_arena()


if __name__ == "__main__":
    main()
