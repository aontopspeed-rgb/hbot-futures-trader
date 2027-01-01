from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from rich.console import Console
from rich.table import Table

from hbot.strategies.registry import ALL_STRATEGIES
from lab.data_loader import REPO_ROOT, fetch_binance_meta, load_enriched_1h_datasets
from lab.multi_year_cli import (
    GatedStrategyWrapper,
    build_topk_and_macro_masks,
    evaluate_horizon,
    make_research_settings,
)

U3 = ["ETH", "SOL", "BNB"]
U6 = ["ETH", "SOL", "BNB", "AVAX", "ADA", "LINK"]
U12 = ["ETH", "SOL", "NEAR", "XRP", "BNB", "DOGE", "ADA", "LINK", "UNI", "AVAX", "LTC", "TRX"]

VARIANTS = [
    {"id": "V0_Base3", "universe": U3, "top_k": 0, "min_adx_1d": 0.0, "min_spread_1d": 0.0, "slope": False},
    {"id": "V1_Naive6", "universe": U6, "top_k": 0, "min_adx_1d": 0.0, "min_spread_1d": 0.0, "slope": False},
    {"id": "V2_Naive12", "universe": U12, "top_k": 0, "min_adx_1d": 0.0, "min_spread_1d": 0.0, "slope": False},
    {"id": "V3_Top3_of_12", "universe": U12, "top_k": 3, "min_adx_1d": 0.0, "min_spread_1d": 0.0, "slope": False},
    {"id": "V4_Top2_of_12_Macro", "universe": U12, "top_k": 2, "min_adx_1d": 20.0, "min_spread_1d": 0.010, "slope": True},
    {"id": "V5_Base3_Macro", "universe": U3, "top_k": 0, "min_adx_1d": 20.0, "min_spread_1d": 0.010, "slope": True},
    {"id": "V6_Top3_of_6_Macro", "universe": U6, "top_k": 3, "min_adx_1d": 20.0, "min_spread_1d": 0.010, "slope": True},
    {"id": "V7_Top3_of_12_Light", "universe": U12, "top_k": 3, "min_adx_1d": 18.0, "min_spread_1d": 0.008, "slope": True},
]


def main() -> None:
    console = Console()
    meta_map = fetch_binance_meta()
    console.print("[bold cyan]EXP-009: Fetching 5Y+ Binance Futures (fapi) klines for 12 pre-2021 liquid coins...[/bold cyan]")
    all_ds = load_enriched_1h_datasets(U12, source="fapi", days_1h=1850, days_4h=1950)
    common_end_ms = min(int(df["open_time_ms"].iloc[-1]) for df in all_ds.values())
    start_5y_ms = common_end_ms - 365 * 5 * 86_400_000

    s_floored = make_research_settings(capital=100.0, risk_pct=0.01, floor_usd=80.0, max_notional_usd=250.0)
    s_unhalted = make_research_settings(capital=100.0, risk_pct=0.01, floor_usd=0.0, max_notional_usd=250.0)
    base_strats = [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]

    results: List[Dict[str, Any]] = []
    for cfg in VARIANTS:
        sub_ds = {s: all_ds[s] for s in cfg["universe"]}
        use_gate = cfg["top_k"] > 0 or cfg["min_adx_1d"] > 0.0 or cfg["min_spread_1d"] > 0.0 or cfg["slope"]
        if use_gate:
            masks = build_topk_and_macro_masks(
                sub_ds,
                top_k=cfg["top_k"],
                min_adx_1d=cfg["min_adx_1d"],
                min_abs_spread_1d=cfg["min_spread_1d"],
                require_1d_slope=cfg["slope"],
            )
            strats = [GatedStrategyWrapper(st, allowed_masks=masks, require_1d_slope=cfg["slope"]) for st in base_strats]
        else:
            strats = base_strats

        r_floored = evaluate_horizon(
            label=cfg["id"],
            datasets=sub_ds,
            meta_map=meta_map,
            settings=s_floored,
            strategies=strats,
            start_ms=start_5y_ms,
            end_ms=common_end_ms,
            years_float=5.0,
            with_wf_split=True,
        )
        r_unhalted = evaluate_horizon(
            label=f"{cfg['id']}_unhalted",
            datasets=sub_ds,
            meta_map=meta_map,
            settings=s_unhalted,
            strategies=strats,
            start_ms=start_5y_ms,
            end_ms=common_end_ms,
            years_float=5.0,
            with_wf_split=True,
        )

        cal_map: Dict[str, Dict[str, Any]] = {}
        for yr in (2022, 2023, 2024, 2025, 2026):
            ys = int(datetime(yr, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
            ye = min(int(datetime(yr + 1, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000) - 1, common_end_ms)
            cal_map[str(yr)] = evaluate_horizon(
                label=f"{cfg['id']}_{yr}",
                datasets=sub_ds,
                meta_map=meta_map,
                settings=s_floored,
                strategies=strats,
                start_ms=ys,
                end_ms=ye,
                years_float=max(0.01, (ye - ys) / (365.0 * 86_400_000)),
                with_wf_split=False,
            )

        entry = {
            "variant": cfg,
            "five_year_floor80": r_floored,
            "five_year_unhalted": r_unhalted,
            "calendar_years": cal_map,
            "pos_years_count": sum(1 for y in cal_map.values() if y["net_pnl_usd"] > 0),
        }
        results.append(entry)
        console.print(
            f"  [green]Done[/green] {cfg['id']:20s} | 5Y_Unhalted: {r_unhalted['net_pnl_usd']:+6.2f} "
            f"(PF {r_unhalted['profit_factor']:.2f}, DD {r_unhalted['max_dd_pct']:.1f}%, "
            f"IS {r_unhalted['is_pf']:.2f}/OOS {r_unhalted['oos_pf']:.2f}) | "
            f"5Y_Floor80: {r_floored['net_pnl_usd']:+6.2f} ({'HIT' if r_floored['floor_hit'] else 'OK'}) | "
            f"PosYrs: {entry['pos_years_count']}/5"
        )

    t1 = Table(title="EXP-009: 5-Year (2022-2026) Binance fapi Universe & Top-K Study ($100, Risk 1.0%, Unhalted vs Floor $80)")
    for col in ("Variant", "Tr(5Y)", "Wk", "Unhalted($)", "PF", "MaxDD%", "LStr", "IS/OOS PF", "Floor80($)", "Hit?", "2022", "2023", "2024", "2025", "2026", "+Yrs"):
        t1.add_column(col, justify="left" if col == "Variant" else "right")
    for e in results:
        u = e["five_year_unhalted"]
        f = e["five_year_floor80"]
        cy = e["calendar_years"]
        t1.add_row(
            e["variant"]["id"],
            str(u["trades"]),
            f"{u['trades_per_week']:.2f}",
            f"{u['net_pnl_usd']:+.2f}",
            f"{u['profit_factor']:.2f}",
            f"{u['max_dd_pct']:.1f}%",
            str(u["losing_streak"]),
            f"{u['is_pf']:.2f}/{u['oos_pf']:.2f}",
            f"{f['net_pnl_usd']:+.2f}",
            "YES" if f["floor_hit"] else "NO",
            f"{cy['2022']['net_pnl_usd']:+.1f}",
            f"{cy['2023']['net_pnl_usd']:+.1f}",
            f"{cy['2024']['net_pnl_usd']:+.1f}",
            f"{cy['2025']['net_pnl_usd']:+.1f}",
            f"{cy['2026']['net_pnl_usd']:+.1f}",
            f"{e['pos_years_count']}/5",
        )
    console.print(t1)

    out_path = REPO_ROOT / "lab" / "output" / "exp009_universe_5y.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "common_end_utc": datetime.fromtimestamp(common_end_ms / 1000.0, tz=timezone.utc).isoformat(),
        "universes": {"U3": U3, "U6": U6, "U12": U12},
        "results": results,
    }
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(f"[bold green]Saved:[/bold green] {out_path}")


if __name__ == "__main__":
    main()
