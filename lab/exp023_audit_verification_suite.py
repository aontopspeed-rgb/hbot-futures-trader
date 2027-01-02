from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any, Dict, List

import pandas as pd
from rich.console import Console

from hbot.backtest.engine import WalkForwardBacktester
from hbot.config import Settings
from hbot.data.binance_data import BinanceFuturesPublicData
from hbot.indicators import (
    align_htf_to_1h,
    enrich_1h_entry,
    enrich_4h_context,
    resample_4h_to_1d,
)
from hbot.models import AssetMeta, EntryType, Regime, Side, Signal
from hbot.risk import RiskManager
from hbot.runner import TradingBotRunner
from hbot.strategies.registry import (
    ALL_STRATEGIES,
    detect_rule_regime_from_row,
    filter_eligible_symbols_at_rows,
)
from lab.data_loader import REPO_ROOT, load_enriched_1h_datasets
from lab.exp014_multislot_study import U8_NO_ADA, MultiSlotFastBacktester
from lab.exp016_r20_live_stress_and_usdc import _run_friction_bt
from lab.exp017_usdc_live_microstructure_and_real_klines import (
    U7_USDC,
    load_real_usdc_datasets,
)
from lab.multi_year_cli import GatedStrategyWrapper, build_topk_and_macro_masks


def make_production_usdc_settings(
    *,
    capital: float,
    floor_usd: float,
    max_notional_usd: float,
    risk_pct: float = 0.015,
    daily_loss_limit_pct: float = 0.045,
) -> Settings:
    return Settings(
        exchange_venue="binance",
        exchange_mode="mainnet",
        binance_quote_asset="USDC",
        timeframe="1h",
        ai_mode="RULE_ONLY",
        adaptive_mode="STATIC",
        symbols_raw=",".join(U7_USDC),
        active_strategies_raw="h1_pullback_cta,h1_donchian_48",
        top_k_symbols=2,
        macro_min_adx_1d=20.0,
        macro_min_spread_1d=0.010,
        macro_require_1d_slope=True,
        donchian_min_adx_4h=22.0,
        initial_capital=capital,
        leverage=5,
        risk_per_trade_pct=risk_pct,
        max_notional_usd=max_notional_usd,
        min_notional_usd=15.0,
        max_open_positions=1,
        daily_loss_limit_pct=daily_loss_limit_pct,
        max_consec_losses=3,
        cooldown_minutes=1440,
        equity_floor_usd=floor_usd,
        equity_cap_usd=0.0,
        tp1_close_ratio=0.45,
        be_fee_buffer_pct=0.0010,
        time_stop_minutes=0,
        runner_trail_atr_mult=2.3,
        funding_rate_8h=0.0001,
    )


def _yearly_breakdown(trades: List[Dict[str, Any]]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for tr in trades:
        yr = str(tr.get("closed_at", ""))[:4]
        if yr:
            out[yr] = round(out.get(yr, 0.0) + float(tr["net_pnl"]), 2)
    return out


def _symbol_breakdown(trades: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for tr in trades:
        sym = str(tr["symbol"])
        if sym not in out:
            out[sym] = {"trades": 0, "net": 0.0}
        out[sym]["trades"] += 1
        out[sym]["net"] = round(out[sym]["net"] + float(tr["net_pnl"]), 2)
    return out


def _longest_losing_streak(trades: List[Dict[str, Any]]) -> int:
    best = 0
    cur = 0
    for tr in trades:
        if float(tr["net_pnl"]) <= 0:
            cur += 1
            best = max(best, cur)
        else:
            cur = 0
    return best


def run_part_a_production_parity(
    meta_usdc: Dict[str, AssetMeta],
    console: Console,
) -> Dict[str, Any]:
    console.print("\n[bold cyan]=== Part A: Production WalkForwardBacktester Exact Parity (U7_USDC R1.5%) ===[/bold cyan]")

    # Verify production Settings fee profile & risk clamp
    s_100 = make_production_usdc_settings(capital=100.0, floor_usd=70.0, max_notional_usd=250.0)
    s_300 = make_production_usdc_settings(capital=300.0, floor_usd=210.0, max_notional_usd=750.0)
    fee_profile = s_100.effective_fee_profile()
    assert fee_profile == (0.0, 0.00040, 1.5), f"Unexpected USDC fee profile: {fee_profile}"

    strategies = [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]

    # 1. Load 5Y fapi cached datasets (same window as EXP-016)
    ds_u8_5y = load_enriched_1h_datasets(
        U8_NO_ADA,
        source="fapi",
        days_1h=1850,
        days_4h=1950,
        allow_vision_fallback=False,
        verbose=False,
    )
    common_end_ms = min(int(df["open_time_ms"].iloc[-1]) for df in ds_u8_5y.values())
    start_5y_ms = common_end_ms - 365 * 5 * 86_400_000
    ds_u7_5y = {s: ds_u8_5y[s] for s in U7_USDC}

    # Compute exact EXP-016 fast-engine reference for 5Y $300 R1.5% alongside EXP-016 JSON target ($100 R1.5%)
    exp016_json = json.loads((REPO_ROOT / "lab" / "results" / "exp016_summary.json").read_text(encoding="utf-8"))
    exp016_100_ref = next(r for r in exp016_json["part_c_usdt_vs_usdc"] if r["label"] == "U7_100_R1.5_USDC_LiveSpecs")

    bt_fast_5y = MultiSlotFastBacktester(ds_u7_5y, meta_usdc)
    masks_5y = build_topk_and_macro_masks(
        ds_u7_5y, top_k=2, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True
    )
    gated_5y = [GatedStrategyWrapper(st, allowed_masks=masks_5y, require_1d_slope=True) for st in strategies]
    sm_u7_5y = bt_fast_5y.precompute_signals(U7_USDC, gated_5y, s_100, start_5y_ms, common_end_ms)
    exp016_300_ref = _run_friction_bt(
        bt_fast_5y,
        sm_u7_5y,
        meta_usdc,
        start_5y_ms,
        common_end_ms,
        label="U7_300_R1.5_USDC_LiveSpecs_Ref",
        capital=300.0,
        risk_pct=0.015,
        floor_usd=210.0,
        max_notional_usd=750.0,
        daily_loss_limit_pct=0.045,
        maker_fee=0.0,
        taker_fee=0.00040,
        slippage_bps=1.5,
    )
    exp016_300_ref.pop("pnl_pct_series", None)

    # 2. Load 2.63Y Real USDC Klines (same window as EXP-017)
    start_fetch_ms = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
    common_start_usdc_ms = int(datetime(2024, 5, 15, tzinfo=timezone.utc).timestamp() * 1000)
    ds_u7_usdc_real = load_real_usdc_datasets(start_fetch_ms, common_end_ms)

    exp017_json = json.loads((REPO_ROOT / "lab" / "results" / "exp017_usdc_real_summary.json").read_text(encoding="utf-8"))
    exp017_100_ref = next(r for r in exp017_json["part_d_real_usdc_backtests"] if r["label"] == "100_R1.5_U7_USDC_REAL_Klines")
    exp017_300_ref = next(r for r in exp017_json["part_d_real_usdc_backtests"] if r["label"] == "300_R1.5_U7_USDC_REAL_Klines")

    cases = [
        ("5Y_fapi_Stage1_100_R1.5", s_100, ds_u7_5y, start_5y_ms, common_end_ms, exp016_100_ref, "EXP-016"),
        ("5Y_fapi_Stage2_300_R1.5", s_300, ds_u7_5y, start_5y_ms, common_end_ms, exp016_300_ref, "EXP-016_Ref"),
        ("2.63Y_RealUSDC_Stage1_100_R1.5", s_100, ds_u7_usdc_real, common_start_usdc_ms, common_end_ms, exp017_100_ref, "EXP-017"),
        ("2.63Y_RealUSDC_Stage2_300_R1.5", s_300, ds_u7_usdc_real, common_start_usdc_ms, common_end_ms, exp017_300_ref, "EXP-017"),
    ]

    parity_rows: List[Dict[str, Any]] = []
    all_passed = True
    for label, cfg, ds, t_start, t_end, ref, ref_src in cases:
        t_c0 = time.time()
        engine = WalkForwardBacktester(cfg, meta_usdc)
        m = engine.run(
            label=label,
            datasets=ds,
            strategies=strategies,
            start_ms=t_start,
            end_ms=t_end,
            window_name=label,
            bar_minutes=60,
            runner_trail_atr_mult=cfg.runner_trail_atr_mult,
            ignore_regime_filter=False,
            adaptive=False,
        )
        by_year = _yearly_breakdown(m.trades)
        by_sym = _symbol_breakdown(m.trades)
        streak = _longest_losing_streak(m.trades)
        min_eq = min((pt["equity"] for pt in m.equity_curve), default=cfg.initial_capital)
        floor_hit = min_eq <= cfg.equity_floor_usd

        d_trades = int(m.trades_count) - int(ref["trades"])
        d_net = round(float(m.net_pnl_usd) - float(ref["net_pnl_usd"]), 2)
        d_pf = round(float(m.profit_factor) - float(ref["profit_factor"]), 2)
        d_dd = round(float(m.max_drawdown_pct) - float(ref["max_dd_pct"]), 2)
        exact = (d_trades == 0 and abs(d_net) <= 0.05)
        within_tol = (abs(d_trades) <= 1 and abs(d_net) <= 0.50)
        if not within_tol:
            all_passed = False

        rec = {
            "label": label,
            "ref_source": ref_src,
            "production_engine": {
                "trades": m.trades_count,
                "win_rate_pct": m.win_rate_pct,
                "net_pnl_usd": m.net_pnl_usd,
                "return_pct": m.return_pct,
                "profit_factor": m.profit_factor,
                "max_dd_pct": m.max_drawdown_pct,
                "min_equity_usd": round(min_eq, 2),
                "floor_usd": cfg.equity_floor_usd,
                "floor_hit": floor_hit,
                "losing_streak": streak,
                "fee_usd": m.total_fee_usd,
                "funding_usd": round(m.total_funding_usd, 2),
                "maker_fill_rate_pct": m.maker_fill_rate_pct,
                "by_year": by_year,
                "by_symbol": by_sym,
            },
            "research_ref": {
                "trades": int(ref["trades"]),
                "net_pnl_usd": float(ref["net_pnl_usd"]),
                "profit_factor": float(ref["profit_factor"]),
                "max_dd_pct": float(ref["max_dd_pct"]),
            },
            "delta": {
                "trades": d_trades,
                "net_pnl_usd": d_net,
                "profit_factor": d_pf,
                "max_dd_pct": d_dd,
            },
            "parity_status": "EXACT_MATCH" if exact else ("PASS_WITHIN_TOL" if within_tol else "DIVERGED"),
            "runtime_sec": round(time.time() - t_c0, 2),
        }
        parity_rows.append(rec)
        console.print(
            f"  {label:32s} | Prod: {m.trades_count:3d}t {m.net_pnl_usd:+7.2f} PF {m.profit_factor:.2f} DD {m.max_drawdown_pct:5.2f}% "
            f"| Ref({ref_src}): {int(ref['trades']):3d}t {float(ref['net_pnl_usd']):+7.2f} "
            f"| dT={d_trades:+d} dNet={d_net:+.2f} | [bold]{rec['parity_status']}[/bold] | yrs={by_year}"
        )

    return {
        "fee_profile_verified": list(fee_profile),
        "all_within_tolerance": all_passed,
        "cases": parity_rows,
    }


def run_part_b_live_usdc_smoke(console: Console) -> Tuple_PartB:
    console.print("\n[bold cyan]=== Part B: Live Read-Only Public Smoke Test (Mainnet & Demo USDC-M) ===[/bold cyan]")

    env_reports: Dict[str, Any] = {}
    mainnet_meta: Dict[str, AssetMeta] = {}
    mainnet_pub = BinanceFuturesPublicData(testnet=False, quote_asset="USDC")
    demo_pub = BinanceFuturesPublicData(testnet=True, quote_asset="USDC")

    for env_name, pub in (("mainnet", mainnet_pub), ("demo", demo_pub)):
        meta = pub.fetch_meta()
        mids = pub.fetch_all_mids()
        ctxs = pub.fetch_asset_contexts()

        missing_u7 = [s for s in U7_USDC if s not in meta]
        dot_present = "DOT" in meta
        avax_spec = meta.get("AVAX")
        link_spec = meta.get("LINK")
        mids_u7 = {s: round(float(mids.get(s, 0.0)), 6) for s in U7_USDC}
        bnb_mid = round(float(mids.get("BNB", 0.0)), 4)

        checks = {
            "all_u7_present": len(missing_u7) == 0,
            "dot_absent": not dot_present,
            "avax_sz_decimals_2": bool(avax_spec and avax_spec.sz_decimals == 2 and abs(avax_spec.min_qty - 0.01) < 1e-9),
            "link_min_notional_5": bool(link_spec and abs(link_spec.min_notional - 5.0) < 1e-9),
            "all_u7_mids_positive": all(v > 0 for v in mids_u7.values()) and bnb_mid > 0,
            "all_u7_funding_present": all(s in ctxs for s in U7_USDC),
        }
        all_ok = all(checks.values())

        spec_table = {
            s: {
                "sz_decimals": meta[s].sz_decimals,
                "min_qty": meta[s].min_qty,
                "price_decimals": meta[s].price_decimals,
                "tick_size": meta[s].tick_size,
                "min_notional": meta[s].min_notional,
                "mark_price": mids_u7[s],
                "funding_8h_bps": round(float(ctxs.get(s, {}).get("funding", 0.0)) * 10_000.0, 3),
            }
            for s in U7_USDC
            if s in meta
        }

        env_reports[env_name] = {
            "base_url": pub.base_url,
            "total_usdc_perps": len(meta),
            "missing_u7": missing_u7,
            "dot_present": dot_present,
            "checks": checks,
            "passed": all_ok,
            "u7_specs": spec_table,
        }
        if env_name == "mainnet":
            mainnet_meta = meta

        console.print(
            f"  [{env_name.upper():7s}] {pub.base_url} | total_usdc_perps={len(meta)} | missing={missing_u7} "
            f"| AVAX step=0.01:{checks['avax_sz_decimals_2']} | LINK min$5:{checks['link_min_notional_5']} "
            f"| passed={all_ok}"
        )

    # Live 1-cycle indicator enrichment + synchronized bar check + Top-2 scanner on Mainnet USDC
    console.print("\n[bold]Running 1 live read-only 1h/4h/1d indicator + Top-2 gate cycle on Mainnet USDC...[/bold]")
    s_live = make_production_usdc_settings(capital=100.0, floor_usd=70.0, max_notional_usd=250.0)
    datasets: Dict[str, pd.DataFrame] = {}
    for sym in U7_USDC:
        df1h = enrich_1h_entry(mainnet_pub.fetch_candles(sym, "1h", lookback_days=14.0))
        df4h_raw = mainnet_pub.fetch_candles(sym, "4h", lookback_days=200.0)
        df4h = enrich_4h_context(df4h_raw)
        df1d = resample_4h_to_1d(df4h_raw)
        datasets[sym] = align_htf_to_1h(df1h, df4h, df1d)

    runner_stub = TradingBotRunner.__new__(TradingBotRunner)
    runner_stub.settings = s_live
    now_ms = mainnet_pub.get_server_time_ms()
    sync_res = runner_stub._find_synchronized_closed_indices(datasets, now_ms)
    assert sync_res is not None, "Live Mainnet USDC symbols failed synchronized closed candle check!"
    closed_ms, closed_idx_map = sync_res
    closed_dt_iso = datetime.fromtimestamp(closed_ms / 1000.0, tz=timezone.utc).isoformat()

    rows_for_gate = {s: datasets[s].iloc[closed_idx_map[s]] for s in U7_USDC}
    regime_map = {s: detect_rule_regime_from_row(rows_for_gate[s]) for s in U7_USDC}
    eligible_top2 = filter_eligible_symbols_at_rows(rows_for_gate, regime_map, s_live)

    # Verify RiskManager position sizing across all 7 U7_USDC symbols at live mark prices ($100 R1.5% & 2% SL)
    rm = RiskManager(s_live)
    sizing_checks: Dict[str, Any] = {}
    all_sizing_ok = True
    for sym in U7_USDC:
        px = env_reports["mainnet"]["u7_specs"][sym]["mark_price"]
        sig = Signal(
            symbol=sym,
            side=Side.LONG,
            strategy="h1_pullback_cta",
            regime=Regime.TRENDING_UP,
            entry_type=EntryType.MAKER_LIMIT,
            entry_price=px,
            stop_loss=px * 0.98,
            tp1_price=px * 1.036,
            tp2_price=px * 1.08,
            score=1.0,
            reason="smoke_sizing",
            timestamp_ms=closed_ms,
        )
        plan, status = rm.compute_position_size(sig, 100.0, mainnet_meta[sym])
        ok = plan is not None and status == "OK" and plan.qty_tp1 > 0 and plan.qty_tp2 > 0
        if not ok:
            all_sizing_ok = False
        sizing_checks[sym] = {
            "status": status,
            "ok_split_tp1_tp2": ok,
            "qty_total": plan.qty_total if plan else 0.0,
            "qty_tp1": plan.qty_tp1 if plan else 0.0,
            "qty_tp2": plan.qty_tp2 if plan else 0.0,
            "notional_usd": round(plan.notional_usd, 2) if plan else 0.0,
            "risk_usd": round(plan.risk_usd, 3) if plan else 0.0,
        }

    live_snapshot = {
        "synchronized_closed_bar_utc": closed_dt_iso,
        "eligible_top2": eligible_top2,
        "per_symbol_live": {
            s: {
                "close": round(float(rows_for_gate[s]["close"]), 5),
                "regime": regime_map[s].value,
                "adx14_1d": round(float(rows_for_gate[s].get("adx14_1d", 0.0) or 0.0), 2),
                "trend_spread_1d_pct": round(float(rows_for_gate[s].get("trend_spread_1d", 0.0) or 0.0) * 100.0, 3),
                "ema50_slope5d_1d": round(float(rows_for_gate[s].get("ema50_slope5d_1d", 0.0) or 0.0), 5),
                "adx14_4h": round(float(rows_for_gate[s].get("adx14_4h", 0.0) or 0.0), 2),
            }
            for s in U7_USDC
        },
        "sizing_100_r15_2pct_sl_all_ok": all_sizing_ok,
        "sizing_checks": sizing_checks,
    }
    console.print(f"  Sync bar: {closed_dt_iso} | Live Top-2: {eligible_top2} | All 7 U7_USDC split-sizing OK: {all_sizing_ok}")
    for s, info in live_snapshot["per_symbol_live"].items():
        sz = sizing_checks[s]
        console.print(
            f"    {s:4s} | px={info['close']:<10} | {info['regime']:13s} | ADX1d={info['adx14_1d']:5.1f} "
            f"Sp1d={info['trend_spread_1d_pct']:+6.2f}% ADX4h={info['adx14_4h']:5.1f} "
            f"| $100 size: qty={sz['qty_total']} (TP1={sz['qty_tp1']}/TP2={sz['qty_tp2']}, ${sz['notional_usd']})"
        )

    return {
        "environments": env_reports,
        "live_mainnet_usdc_cycle": live_snapshot,
    }, mainnet_meta


Tuple_PartB = tuple[Dict[str, Any], Dict[str, AssetMeta]]


def main() -> None:
    t0 = time.time()
    console = Console(width=160)
    console.print("[bold magenta]=== EXP-023: Pre-Stage-1 Production Engine Parity & Live USDC-M Smoke Suite ===[/bold magenta]")

    part_b, mainnet_meta = run_part_b_live_usdc_smoke(console)
    part_a = run_part_a_production_parity(mainnet_meta, console)

    overall_pass = (
        part_a["all_within_tolerance"]
        and part_b["environments"]["mainnet"]["passed"]
        and part_b["environments"]["demo"]["passed"]
        and part_b["live_mainnet_usdc_cycle"]["sizing_100_r15_2pct_sl_all_ok"]
    )

    payload = {
        "experiment": "EXP-023",
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "overall_pass": overall_pass,
        "part_a_production_parity": part_a,
        "part_b_live_usdc_smoke": part_b,
        "runtime_sec": round(time.time() - t0, 2),
    }
    out_path = REPO_ROOT / "lab" / "results" / "exp023_audit_verification_summary.json"
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(
        f"\n[bold green]EXP-023 complete | overall_pass={overall_pass} | saved {out_path} in {payload['runtime_sec']}s[/bold green]"
    )
    if not overall_pass:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
