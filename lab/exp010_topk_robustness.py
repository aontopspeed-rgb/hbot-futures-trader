from __future__ import annotations

import json
import statistics
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd
from rich.console import Console
from rich.table import Table

from hbot.backtest.engine import WalkForwardBacktester, compute_walk_forward_split
from hbot.config import Settings
from hbot.models import AssetMeta, EntryType, PositionSizePlan, Regime, Side, Signal
from hbot.risk import floor_to_decimals
from hbot.strategies.base import BaseStrategy
from hbot.strategies.registry import ALL_STRATEGIES
from lab.data_loader import REPO_ROOT, fetch_binance_meta, load_enriched_1h_datasets
from lab.multi_year_cli import (
    GatedStrategyWrapper,
    ResearchRiskManager,
    build_topk_and_macro_masks,
    evaluate_horizon,
    longest_losing_streak,
    make_research_settings,
    per_symbol_stats,
    winning_months,
)

U3 = ["ETH", "SOL", "BNB"]
U6 = ["ETH", "SOL", "BNB", "AVAX", "ADA", "LINK"]
U12 = ["ETH", "SOL", "NEAR", "XRP", "BNB", "DOGE", "ADA", "LINK", "UNI", "AVAX", "LTC", "TRX"]
EXTRA_PRE2021 = ["DOT", "ATOM", "ETC"]
U15 = U12 + EXTRA_PRE2021
U8_NO_ADA = ["ETH", "SOL", "BNB", "AVAX", "LINK", "DOGE", "XRP", "DOT"]
U10 = ["ETH", "SOL", "BNB", "AVAX", "ADA", "LINK", "DOGE", "XRP", "DOT", "TRX"]
U14_NO_ADA = [s for s in U15 if s != "ADA"]
REPLACEMENTS = ["DOGE", "XRP", "DOT", "TRX", "ATOM", "UNI"]


class LabPullbackCtaStrategy(BaseStrategy):
    """Exact mirror of h1_pullback_cta with optional symbol-specific min_sl_pct (lab only)."""

    name = "h1_pullback_cta"
    allowed_regimes = (Regime.TRENDING_UP, Regime.TRENDING_DOWN)

    def __init__(self, gold_min_sl_pct: float = 0.008):
        self.gold_min_sl_pct = gold_min_sl_pct

    def generate_signal(
        self,
        df: pd.DataFrame,
        idx: int,
        symbol: str,
        regime: Regime,
        settings: Settings,
    ) -> Optional[Signal]:
        if idx < 60 or regime not in self.allowed_regimes:
            return None

        row = df.iloc[idx]
        if (
            pd.isna(row.get("trend_spread_1d"))
            or pd.isna(row.get("trend_spread_4h"))
            or pd.isna(row.get("adx14_4h"))
            or pd.isna(row.get("atr14"))
            or float(row["atr14"]) <= 0
        ):
            return None

        close = float(row["close"])
        open_ = float(row["open"])
        high = float(row["high"])
        low = float(row["low"])
        atr_val = float(row["atr14"])
        ema21 = float(row["ema21"])
        ema50 = float(row["ema50"])
        rsi14 = float(row["rsi14"])
        sp1d = float(row["trend_spread_1d"])
        sp4h = float(row["trend_spread_4h"])
        adx4h = float(row["adx14_4h"])

        pb = getattr(settings, "playbook", None)
        adx_min = float(pb.adx_min_4h) if pb is not None else 22.0
        sl_atr_mult = float(pb.pullback_sl_atr_mult) if pb is not None else 1.8
        tp1_rr = float(pb.pullback_tp1_rr) if pb is not None else 1.80

        if adx4h < adx_min:
            return None

        min_sl = self.gold_min_sl_pct if symbol.upper() == "PAXG" else 0.008
        sl_dist = sl_atr_mult * atr_val
        sl_pct = sl_dist / close
        if sl_pct < min_sl or sl_pct > 0.060:
            return None

        if (
            regime == Regime.TRENDING_UP
            and sp1d > 0.005
            and sp4h > 0.003
            and low <= ema50 * 1.003
            and close > ema21
            and close > open_
            and 38.0 <= rsi14 <= 56.0
        ):
            entry = close - 0.08 * atr_val
            return Signal(
                symbol=symbol,
                side=Side.LONG,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.MAKER_LIMIT,
                entry_price=entry,
                stop_loss=entry - sl_dist,
                tp1_price=entry + tp1_rr * sl_dist,
                tp2_price=entry + 8.00 * sl_dist,
                score=min(100.0, 55.0 + adx4h * 0.7 + abs(sp1d) * 500.0),
                reason="1d+4h macro uptrend; 1h EMA50 pullback bounce (CTA)",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=2,
                context={
                    "rsi14": round(rsi14, 1),
                    "adx4h": round(adx4h, 1),
                    "spread_4h_pct": round(sp4h * 100, 3),
                    "spread_1d_pct": round(sp1d * 100, 3),
                },
            )

        if (
            regime == Regime.TRENDING_DOWN
            and sp1d < -0.005
            and sp4h < -0.003
            and high >= ema50 * 0.997
            and close < ema21
            and close < open_
            and 44.0 <= rsi14 <= 62.0
        ):
            entry = close + 0.08 * atr_val
            return Signal(
                symbol=symbol,
                side=Side.SHORT,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.MAKER_LIMIT,
                entry_price=entry,
                stop_loss=entry + sl_dist,
                tp1_price=entry - tp1_rr * sl_dist,
                tp2_price=entry - 8.00 * sl_dist,
                score=min(100.0, 55.0 + adx4h * 0.7 + abs(sp1d) * 500.0),
                reason="1d+4h macro downtrend; 1h EMA50 relief rally rejected (CTA)",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=2,
                context={
                    "rsi14": round(rsi14, 1),
                    "adx4h": round(adx4h, 1),
                    "spread_4h_pct": round(sp4h * 100, 3),
                    "spread_1d_pct": round(sp1d * 100, 3),
                },
            )

        return None


class LabDonchian48Strategy(BaseStrategy):
    """Exact mirror of h1_donchian_48 with optional min_adx_4h and PAXG min_sl_pct (lab only)."""

    name = "h1_donchian_48"
    allowed_regimes = (Regime.TRENDING_UP, Regime.TRENDING_DOWN)

    def __init__(self, min_adx_4h: float = 0.0, gold_min_sl_pct: float = 0.008):
        self.min_adx_4h = min_adx_4h
        self.gold_min_sl_pct = gold_min_sl_pct

    def generate_signal(
        self,
        df: pd.DataFrame,
        idx: int,
        symbol: str,
        regime: Regime,
        settings: Settings,
    ) -> Optional[Signal]:
        if idx < 60 or regime not in self.allowed_regimes:
            return None

        row = df.iloc[idx]
        if (
            pd.isna(row.get("trend_spread_1d"))
            or pd.isna(row.get("trend_spread_4h"))
            or pd.isna(row.get("prev_high_48"))
            or pd.isna(row.get("atr14"))
            or float(row["atr14"]) <= 0
        ):
            return None

        if self.min_adx_4h > 0.0:
            adx4h_raw = row.get("adx14_4h")
            if pd.isna(adx4h_raw) or float(adx4h_raw) < self.min_adx_4h:
                return None

        close = float(row["close"])
        open_ = float(row["open"])
        atr_val = float(row["atr14"])
        sp1d = float(row["trend_spread_1d"])
        sp4h = float(row["trend_spread_4h"])
        vol_ratio = float(row["vol_ratio"]) if not pd.isna(row.get("vol_ratio")) else 0.0

        if vol_ratio < 1.20:
            return None

        pb = getattr(settings, "playbook", None)
        sl_atr_mult = float(pb.donchian_sl_atr_mult) if pb is not None else 2.2
        tp1_rr = float(pb.donchian_tp1_rr) if pb is not None else 1.80

        min_sl = self.gold_min_sl_pct if symbol.upper() == "PAXG" else 0.008
        sl_dist = sl_atr_mult * atr_val
        sl_pct = sl_dist / close
        if sl_pct < min_sl or sl_pct > 0.060:
            return None

        if (
            regime == Regime.TRENDING_UP
            and sp1d > 0.005
            and sp4h > 0.003
            and close > float(row["prev_high_48"])
            and close > open_
        ):
            return Signal(
                symbol=symbol,
                side=Side.LONG,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.TAKER_MARKET,
                entry_price=close,
                stop_loss=close - sl_dist,
                tp1_price=close + tp1_rr * sl_dist,
                tp2_price=close + 8.00 * sl_dist,
                score=min(100.0, 52.0 + vol_ratio * 12.0 + abs(sp1d) * 400.0),
                reason="1d+4h macro uptrend; 48h Donchian breakout with volume",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=1,
                context={
                    "vol_ratio": round(vol_ratio, 2),
                    "spread_4h_pct": round(sp4h * 100, 3),
                    "spread_1d_pct": round(sp1d * 100, 3),
                },
            )

        if (
            regime == Regime.TRENDING_DOWN
            and sp1d < -0.005
            and sp4h < -0.003
            and close < float(row["prev_low_48"])
            and close < open_
        ):
            return Signal(
                symbol=symbol,
                side=Side.SHORT,
                strategy=self.name,
                regime=regime,
                entry_type=EntryType.TAKER_MARKET,
                entry_price=close,
                stop_loss=close + sl_dist,
                tp1_price=close - tp1_rr * sl_dist,
                tp2_price=close - 8.00 * sl_dist,
                score=min(100.0, 52.0 + vol_ratio * 12.0 + abs(sp1d) * 400.0),
                reason="1d+4h macro downtrend; 48h Donchian breakdown with volume",
                timestamp_ms=int(row["close_time_ms"]),
                ttl_bars=1,
                context={
                    "vol_ratio": round(vol_ratio, 2),
                    "spread_4h_pct": round(sp4h * 100, 3),
                    "spread_1d_pct": round(sp1d * 100, 3),
                },
            )

        return None


class GoldAwareRiskManager(ResearchRiskManager):
    """Lab-only RiskManager allowing PAXG min_sl down to gold_min_sl_pct while keeping notional cap."""

    def __init__(self, settings: Settings, gold_min_sl_pct: float = 0.008):
        super().__init__(settings)
        self.gold_min_sl_pct = gold_min_sl_pct

    def compute_position_size(
        self,
        signal: Signal,
        equity: float,
        asset_meta: AssetMeta,
        risk_mult: float = 1.0,
    ) -> Tuple[Optional[PositionSizePlan], str]:
        min_sl = self.gold_min_sl_pct if signal.symbol.upper() == "PAXG" else self.settings.min_sl_pct_for(signal.symbol)
        sl_pct = signal.sl_distance_pct
        if sl_pct <= 0 or sl_pct < min_sl * 0.999:
            return None, f"SL_TOO_TIGHT ({sl_pct:.4%} < {min_sl:.4%})"
        max_sl = self.settings.effective_max_sl_pct()
        if sl_pct > max_sl:
            return None, f"SL_TOO_WIDE ({sl_pct:.4%} > {max_sl:.4%})"

        leverage = min(self.settings.leverage, asset_meta.max_leverage)
        effective_risk_pct = max(0.003, min(0.025, self.settings.risk_per_trade_pct * risk_mult))
        risk_usd = equity * effective_risk_pct
        raw_notional = risk_usd / sl_pct
        equity_cap_notional = equity * leverage * 0.65
        notional = min(raw_notional, self.settings.max_notional_usd, equity_cap_notional)
        if notional < self.settings.min_notional_usd:
            return None, "NOTIONAL_BELOW_MIN"

        qty_total = floor_to_decimals(notional / signal.entry_price, asset_meta.sz_decimals)
        actual_notional = qty_total * signal.entry_price
        venue_min_notional = asset_meta.min_notional if asset_meta.min_notional > 0 else 10.0
        if (
            qty_total <= 0
            or (asset_meta.min_qty > 0 and qty_total < asset_meta.min_qty)
            or actual_notional < venue_min_notional
        ):
            return None, "ROUNDED_NOTIONAL_BELOW_MIN"

        qty_tp1 = floor_to_decimals(qty_total * self.settings.tp1_close_ratio, asset_meta.sz_decimals)
        qty_tp2 = floor_to_decimals(qty_total - qty_tp1, asset_meta.sz_decimals)
        if qty_tp1 <= 0 or (asset_meta.min_qty > 0 and qty_tp1 < asset_meta.min_qty):
            qty_tp1 = qty_total
            qty_tp2 = 0.0
        elif qty_tp2 > 0 and asset_meta.min_qty > 0 and qty_tp2 < asset_meta.min_qty:
            qty_tp1 = qty_total
            qty_tp2 = 0.0

        margin_usd = actual_notional / leverage
        if margin_usd > equity * 0.70:
            return None, "MARGIN_TOO_HIGH"

        return (
            PositionSizePlan(
                symbol=signal.symbol,
                side=signal.side,
                qty_total=qty_total,
                qty_tp1=qty_tp1,
                qty_tp2=qty_tp2,
                notional_usd=actual_notional,
                margin_usd=margin_usd,
                risk_usd=actual_notional * sl_pct,
                sl_pct=sl_pct,
                leverage=leverage,
            ),
            "OK",
        )


def floor_survival_from_trades(trades: List[Dict[str, Any]], initial_capital: float = 100.0, floor_usd: float = 80.0) -> Tuple[bool, float]:
    """Exact floor-$80 check from trade sequence (flat-only check matches engine.py line 235)."""
    eq = initial_capital
    for t in trades:
        eq += float(t["net_pnl"])
        if eq <= floor_usd:
            return True, round(eq - initial_capital, 2)
    return False, round(eq - initial_capital, 2)


def run_single_summary(
    *,
    label: str,
    datasets: Dict[str, pd.DataFrame],
    meta_map: Dict[str, AssetMeta],
    settings: Settings,
    strategies: Sequence[BaseStrategy],
    start_ms: int,
    end_ms: int,
    years_float: float,
    gold_min_sl_pct: float = 0.008,
    with_wf_split: bool = False,
    return_trades: bool = False,
) -> Dict[str, Any]:
    def _bt() -> WalkForwardBacktester:
        bt = WalkForwardBacktester(settings, meta_map)
        if gold_min_sl_pct < 0.008:
            bt.risk = GoldAwareRiskManager(settings, gold_min_sl_pct=gold_min_sl_pct)
        return bt

    m = _bt().run(
        label=label,
        datasets=datasets,
        strategies=strategies,
        start_ms=start_ms,
        end_ms=end_ms,
        window_name="FULL",
        bar_minutes=60,
        runner_trail_atr_mult=settings.runner_trail_atr_mult,
        adaptive=False,
    )
    floor_hit, floor_net = floor_survival_from_trades(m.trades, settings.initial_capital, 80.0)
    weeks = max(years_float * 52.1429, 0.01)
    win_mo, tot_mo = winning_months(m.trades)
    out: Dict[str, Any] = {
        "label": label,
        "start_utc": datetime.fromtimestamp(start_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d"),
        "end_utc": datetime.fromtimestamp(end_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d"),
        "years": round(years_float, 3),
        "trades": m.trades_count,
        "trades_per_week": round(m.trades_count / weeks, 2),
        "win_rate_pct": m.win_rate_pct,
        "end_equity": m.end_equity,
        "net_pnl_usd": m.net_pnl_usd,
        "profit_factor": m.profit_factor,
        "max_dd_pct": m.max_drawdown_pct,
        "losing_streak": longest_losing_streak(m.trades),
        "fee_usd": m.total_fee_usd,
        "funding_usd": round(m.total_funding_usd, 2),
        "win_months": f"{win_mo}/{tot_mo}",
        "floor80_hit_equiv": floor_hit,
        "floor80_net_equiv": floor_net,
        "per_symbol": per_symbol_stats(m.trades),
    }
    if with_wf_split:
        sub_ds = {
            sym: df[(df["open_time_ms"] >= start_ms) & (df["open_time_ms"] <= end_ms)]
            for sym, df in datasets.items()
        }
        w_start, w_split, w_end = compute_walk_forward_split(sub_ds, train_ratio=0.70)
        m_is = _bt().run(
            label=label, datasets=datasets, strategies=strategies,
            start_ms=w_start, end_ms=w_split, window_name="IN_SAMPLE",
            bar_minutes=60, runner_trail_atr_mult=settings.runner_trail_atr_mult, adaptive=False,
        )
        m_oos = _bt().run(
            label=label, datasets=datasets, strategies=strategies,
            start_ms=w_split, end_ms=w_end, window_name="OUT_OF_SAMPLE",
            bar_minutes=60, runner_trail_atr_mult=settings.runner_trail_atr_mult, adaptive=False,
        )
        out["split_utc"] = datetime.fromtimestamp(w_split / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
        out["is_net_pnl"] = m_is.net_pnl_usd
        out["is_pf"] = m_is.profit_factor
        out["oos_trades"] = m_oos.trades_count
        out["oos_net_pnl"] = m_oos.net_pnl_usd
        out["oos_pf"] = m_oos.profit_factor
        out["oos_dd_pct"] = m_oos.max_drawdown_pct
    if return_trades:
        out["_trades"] = m.trades
    return out


def extract_longest_losing_streak(trades: List[Dict[str, Any]]) -> Tuple[int, List[Dict[str, Any]]]:
    best_len = 0
    best_start = 0
    cur_len = 0
    cur_start = 0
    for i, t in enumerate(trades):
        if float(t["net_pnl"]) <= 0:
            if cur_len == 0:
                cur_start = i
            cur_len += 1
            if cur_len > best_len:
                best_len = cur_len
                best_start = cur_start
        else:
            cur_len = 0
    streak = []
    for offset, t in enumerate(trades[best_start : best_start + best_len]):
        row = dict(t)
        row["trade_idx"] = best_start + offset + 1
        streak.append(row)
    return best_len, streak


def strategy_breakdown(trades: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in trades:
        buckets[str(t["strategy"])].append(t)
    out: Dict[str, Dict[str, Any]] = {}
    for st_name in sorted(buckets.keys()):
        ts = buckets[st_name]
        n = len(ts)
        wins = [float(t["net_pnl"]) for t in ts if float(t["net_pnl"]) > 0]
        losses = [float(t["net_pnl"]) for t in ts if float(t["net_pnl"]) <= 0]
        gw = sum(wins)
        gl = abs(sum(losses))
        out[st_name] = {
            "trades": n,
            "win_rate_pct": round(100.0 * len(wins) / n, 1) if n else 0.0,
            "profit_factor": round(gw / gl, 2) if gl > 0 else (99.0 if gw > 0 else 0.0),
            "gross_win_usd": round(gw, 2),
            "gross_loss_usd": round(-gl, 2),
            "net_pnl_usd": round(sum(float(t["net_pnl"]) for t in ts), 2),
            "fee_usd": round(sum(float(t["fee_usd"]) for t in ts), 2),
            "funding_usd": round(sum(float(t["funding_usd"]) for t in ts), 2),
            "avg_hold_hours": round((sum(float(t["hold_minutes"]) for t in ts) / n) / 60.0, 1) if n else 0.0,
        }
    return out


def make_gated_strategies(
    masks: Optional[Dict[str, pd.Series]],
    *,
    require_1d_slope: bool = True,
    base_strats: Optional[Sequence[BaseStrategy]] = None,
) -> Sequence[BaseStrategy]:
    strats = base_strats if base_strats is not None else [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]
    if masks is None:
        return strats
    return [GatedStrategyWrapper(st, allowed_masks=masks, require_1d_slope=require_1d_slope) for st in strats]


def main() -> None:
    t0_all = time.time()
    console = Console(width=150)
    meta_map = fetch_binance_meta()

    console.print("[bold cyan]EXP-010: Loading 12 cached + 3 extra pre-2021 fapi perps (U15)...[/bold cyan]")
    ds_u12 = load_enriched_1h_datasets(U12, source="fapi", days_1h=1850, days_4h=1950)
    ref_end_ms = min(int(df["open_time_ms"].iloc[-1]) for df in ds_u12.values())
    ds_extra = load_enriched_1h_datasets(EXTRA_PRE2021, source="fapi", days_1h=1850, days_4h=1950, end_ms=ref_end_ms)
    all_ds: Dict[str, pd.DataFrame] = {**ds_u12, **ds_extra}

    common_end_ms = min(int(df["open_time_ms"].iloc[-1]) for df in all_ds.values())
    start_5y_ms = common_end_ms - 365 * 5 * 86_400_000
    console.print(
        f"Common 5Y Window: {datetime.fromtimestamp(start_5y_ms/1000, tz=timezone.utc):%Y-%m-%d} -> "
        f"{datetime.fromtimestamp(common_end_ms/1000, tz=timezone.utc):%Y-%m-%d} UTC"
    )

    s_floored = make_research_settings(capital=100.0, risk_pct=0.01, floor_usd=80.0, max_notional_usd=250.0)
    s_unhalted = make_research_settings(capital=100.0, risk_pct=0.01, floor_usd=0.0, max_notional_usd=250.0)

    # =========================================================================
    # PART A: Leave-One-Out & No_ADA Replacement Test (5Y fapi 2022-2026)
    # =========================================================================
    console.print("\n[bold cyan]=== PART A: Leave-One-Out & No_ADA Replacement Test ===[/bold cyan]")
    part_a_specs: List[Dict[str, Any]] = [
        {"id": "V0_Base3", "universe": U3, "top_k": 0, "min_adx_1d": 0.0, "min_spread_1d": 0.0, "slope": False},
        {"id": "V6_Full_U6_K3", "universe": U6, "top_k": 3, "min_adx_1d": 20.0, "min_spread_1d": 0.010, "slope": True},
    ]
    for drop_sym in U6:
        sub = [s for s in U6 if s != drop_sym]
        part_a_specs.append(
            {"id": f"LOO_Drop_{drop_sym}_K3", "universe": sub, "top_k": 3, "min_adx_1d": 20.0, "min_spread_1d": 0.010, "slope": True}
        )
    part_a_specs.append(
        {"id": "LOO_Drop_ADA_K2", "universe": [s for s in U6 if s != "ADA"], "top_k": 2, "min_adx_1d": 20.0, "min_spread_1d": 0.010, "slope": True}
    )
    u5_no_ada = [s for s in U6 if s != "ADA"]
    for rep in REPLACEMENTS:
        part_a_specs.append(
            {"id": f"Rep_NoADA_+{rep}_K3", "universe": u5_no_ada + [rep], "top_k": 3, "min_adx_1d": 20.0, "min_spread_1d": 0.010, "slope": True}
        )
    part_a_specs.extend([
        {"id": "U8_NoADA_K3", "universe": U8_NO_ADA, "top_k": 3, "min_adx_1d": 20.0, "min_spread_1d": 0.010, "slope": True},
        {"id": "U14_NoADA_K3", "universe": U14_NO_ADA, "top_k": 3, "min_adx_1d": 20.0, "min_spread_1d": 0.010, "slope": True},
    ])

    part_a_results: List[Dict[str, Any]] = []
    for spec in part_a_specs:
        sub_ds = {s: all_ds[s] for s in spec["universe"]}
        use_gate = spec["top_k"] > 0 or spec["min_adx_1d"] > 0.0 or spec["min_spread_1d"] > 0.0 or spec["slope"]
        masks = (
            build_topk_and_macro_masks(
                sub_ds,
                top_k=spec["top_k"],
                min_adx_1d=spec["min_adx_1d"],
                min_abs_spread_1d=spec["min_spread_1d"],
                require_1d_slope=spec["slope"],
            )
            if use_gate
            else None
        )
        strats = make_gated_strategies(masks, require_1d_slope=spec["slope"])
        r_floor = evaluate_horizon(
            label=spec["id"], datasets=sub_ds, meta_map=meta_map, settings=s_floored,
            strategies=strats, start_ms=start_5y_ms, end_ms=common_end_ms, years_float=5.0, with_wf_split=True,
        )
        r_unh = evaluate_horizon(
            label=f"{spec['id']}_unh", datasets=sub_ds, meta_map=meta_map, settings=s_unhalted,
            strategies=strats, start_ms=start_5y_ms, end_ms=common_end_ms, years_float=5.0, with_wf_split=True,
        )
        cal_map: Dict[str, Dict[str, Any]] = {}
        for yr in (2022, 2023, 2024, 2025, 2026):
            ys = int(datetime(yr, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
            ye = min(int(datetime(yr + 1, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000) - 1, common_end_ms)
            cal_map[str(yr)] = evaluate_horizon(
                label=f"{spec['id']}_{yr}", datasets=sub_ds, meta_map=meta_map, settings=s_floored,
                strategies=strats, start_ms=ys, end_ms=ye,
                years_float=max(0.01, (ye - ys) / (365.0 * 86_400_000)), with_wf_split=False,
            )
        pos_yrs = sum(1 for y in cal_map.values() if y["net_pnl_usd"] > 0)
        part_a_results.append({
            "spec": spec,
            "five_year_floor80": r_floor,
            "five_year_unhalted": r_unh,
            "calendar_years": cal_map,
            "pos_years_count": pos_yrs,
        })
        console.print(
            f"  [green]A[/green] {spec['id']:20s} | Unh: {r_unh['net_pnl_usd']:+6.2f} (PF {r_unh['profit_factor']:.2f}, "
            f"DD {r_unh['max_dd_pct']:.1f}%, LStr {r_unh['losing_streak']:2d}, IS {r_unh['is_pf']:.2f}/OOS {r_unh['oos_pf']:.2f}) | "
            f"Flr80: {r_floor['net_pnl_usd']:+6.2f} ({'HIT' if r_floor['floor_hit'] else 'OK'}) | +Yrs {pos_yrs}/5",
        )

    ta = Table(title="EXP-010 Part A: Leave-One-Out & No_ADA Replacements (5Y fapi 2022-2026, $100, Risk 1.0%)")
    for col in ("Variant", "Tr", "Unh($)", "PF", "DD%", "LStr", "IS/OOS PF", "Flr80($)", "Hit?", "2022", "2023", "2024", "2025", "2026", "+Y"):
        ta.add_column(col, justify="left" if col == "Variant" else "right")
    for e in part_a_results:
        u = e["five_year_unhalted"]
        f = e["five_year_floor80"]
        cy = e["calendar_years"]
        ta.add_row(
            e["spec"]["id"], str(u["trades"]), f"{u['net_pnl_usd']:+.2f}", f"{u['profit_factor']:.2f}",
            f"{u['max_dd_pct']:.1f}%", str(u["losing_streak"]), f"{u['is_pf']:.2f}/{u['oos_pf']:.2f}",
            f"{f['net_pnl_usd']:+.2f}", "YES" if f["floor_hit"] else "NO",
            f"{cy['2022']['net_pnl_usd']:+.1f}", f"{cy['2023']['net_pnl_usd']:+.1f}",
            f"{cy['2024']['net_pnl_usd']:+.1f}", f"{cy['2025']['net_pnl_usd']:+.1f}",
            f"{cy['2026']['net_pnl_usd']:+.1f}", f"{e['pos_years_count']}/5",
        )
    console.print(ta)

    # =========================================================================
    # PART B: Parameter Sensitivity Grid (48 cells across 4 universes)
    # =========================================================================
    console.print("\n[bold cyan]=== PART B: Parameter Sensitivity Grid (48 cells: K in {2,3,4} x 4 Macro Levels x 4 Universes) ===[/bold cyan]")
    universes_b = {
        "U6": U6,
        "U8_NoADA": U8_NO_ADA,
        "U10": U10,
        "U15": U15,
    }
    grid_k = [2, 3, 4]
    grid_macro = [(16.0, 0.008), (18.0, 0.008), (20.0, 0.010), (22.0, 0.012)]
    part_b_cells: List[Dict[str, Any]] = []
    part_b_summary: Dict[str, Dict[str, Any]] = {}

    for u_name, u_syms in universes_b.items():
        sub_ds = {s: all_ds[s] for s in u_syms}
        u_rows: List[Dict[str, Any]] = []
        for k in grid_k:
            for min_adx, min_sp in grid_macro:
                masks = build_topk_and_macro_masks(
                    sub_ds, top_k=k, min_adx_1d=min_adx, min_abs_spread_1d=min_sp, require_1d_slope=True,
                )
                strats = make_gated_strategies(masks, require_1d_slope=True)
                res = run_single_summary(
                    label=f"{u_name}_K{k}_A{int(min_adx)}_S{int(min_sp*1000)}",
                    datasets=sub_ds, meta_map=meta_map, settings=s_unhalted,
                    strategies=strats, start_ms=start_5y_ms, end_ms=common_end_ms, years_float=5.0,
                )
                row = {
                    "universe": u_name,
                    "top_k": k,
                    "min_adx_1d": min_adx,
                    "min_spread_1d": min_sp,
                    **res,
                }
                u_rows.append(row)
                part_b_cells.append(row)
                console.print(
                    f"  [green]B[/green] {row['label']:22s} | Unh: {row['net_pnl_usd']:+6.2f} (PF {row['profit_factor']:.2f}, "
                    f"DD {row['max_dd_pct']:.1f}%, LStr {row['losing_streak']:2d}) | Flr80: {'HIT' if row['floor80_hit_equiv'] else 'OK '} ({row['floor80_net_equiv']:+6.2f})",
                )
        nets = [r["net_pnl_usd"] for r in u_rows]
        pfs = [r["profit_factor"] for r in u_rows]
        dds = [r["max_dd_pct"] for r in u_rows]
        part_b_summary[u_name] = {
            "cells": len(u_rows),
            "profitable_cells": sum(1 for v in nets if v > 0),
            "floor80_survive_cells": sum(1 for r in u_rows if not r["floor80_hit_equiv"]),
            "min_net_usd": round(min(nets), 2),
            "median_net_usd": round(statistics.median(nets), 2),
            "max_net_usd": round(max(nets), 2),
            "median_pf": round(statistics.median(pfs), 2),
            "median_dd_pct": round(statistics.median(dds), 2),
        }

    tb = Table(title="EXP-010 Part B: Plateau Summary (12 parameter cells per universe, 5Y fapi Unhalted)")
    for col in ("Universe", "Prof/12", "Survive$80/12", "Min($)", "Median($)", "Max($)", "Med PF", "Med DD%"):
        tb.add_column(col, justify="left" if col == "Universe" else "right")
    for u_name, st in part_b_summary.items():
        tb.add_row(
            u_name, f"{st['profitable_cells']}/{st['cells']}", f"{st['floor80_survive_cells']}/{st['cells']}",
            f"{st['min_net_usd']:+.2f}", f"{st['median_net_usd']:+.2f}", f"{st['max_net_usd']:+.2f}",
            f"{st['median_pf']:.2f}", f"{st['median_dd_pct']:.1f}%",
        )
    console.print(tb)

    # =========================================================================
    # PART C: Forensic Audit & Causal Mitigation of LStr=17
    # =========================================================================
    console.print("\n[bold cyan]=== PART C: Forensic Audit of LStr=17 & Causal Mitigations ===[/bold cyan]")
    ds_u6 = {s: all_ds[s] for s in U6}
    masks_v6 = build_topk_and_macro_masks(ds_u6, top_k=3, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    v6_forensic = run_single_summary(
        label="V6_Forensic", datasets=ds_u6, meta_map=meta_map, settings=s_unhalted,
        strategies=make_gated_strategies(masks_v6, require_1d_slope=True),
        start_ms=start_5y_ms, end_ms=common_end_ms, years_float=5.0, return_trades=True,
    )
    ds_u3 = {s: all_ds[s] for s in U3}
    v0_forensic = run_single_summary(
        label="V0_Forensic", datasets=ds_u3, meta_map=meta_map, settings=s_unhalted,
        strategies=[ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]],
        start_ms=start_5y_ms, end_ms=common_end_ms, years_float=5.0, return_trades=True,
    )

    lstr_len, lstr_trades = extract_longest_losing_streak(v6_forensic["_trades"])
    v6_strat_bd = strategy_breakdown(v6_forensic["_trades"])
    v0_strat_bd = strategy_breakdown(v0_forensic["_trades"])
    console.print(f"[yellow]V6 Longest Losing Streak: {lstr_len} consecutive trades[/yellow]")
    t_str = Table(title=f"V6 Exact Losing Streak ({lstr_len} trades)")
    for col in ("#", "Idx", "Symbol", "Side", "Strategy", "Opened UTC", "Closed UTC", "Exit", "Net($)", "Fee+Fund"):
        t_str.add_column(col, justify="right" if col in ("#", "Idx", "Net($)", "Fee+Fund") else "left")
    for idx_s, tr in enumerate(lstr_trades, 1):
        t_str.add_row(
            str(idx_s), str(tr["trade_idx"]), tr["symbol"], tr["side"], tr["strategy"],
            tr["opened_at"][:16].replace("T", " "), tr["closed_at"][:16].replace("T", " "),
            tr["exit_reason"], f"{tr['net_pnl']:+.2f}", f"{tr['fee_usd']+tr['funding_usd']:.2f}",
        )
    console.print(t_str)

    # Enrich streak trades with entry-bar adx14_4h for diagnostic insight
    for tr in lstr_trades:
        sym = tr["symbol"]
        open_dt = datetime.fromisoformat(tr["opened_at"])
        open_ms = int(open_dt.timestamp() * 1000)
        df_s = ds_u6[sym]
        match = df_s[df_s["open_time_ms"] == open_ms]
        if not match.empty:
            r0 = match.iloc[0]
            tr["entry_adx4h"] = round(float(r0["adx14_4h"]), 1) if pd.notna(r0.get("adx14_4h")) else None
            tr["entry_adx1d"] = round(float(r0["adx14_1d"]), 1) if pd.notna(r0.get("adx14_1d")) else None

    console.print("[bold]5Y Strategy Breakdown — V0_Base3:[/bold]", v0_strat_bd)
    console.print("[bold]5Y Strategy Breakdown — V6_Top3_of_6_Macro:[/bold]", v6_strat_bd)

    # Mitigations tested across U6, U8_NoADA, U15
    mitigation_defs = [
        ("M0_Baseline", False, False, 120, False),
        ("M1_Donchian_ADX22", True, False, 120, False),
        ("M2_Pullback_Only", False, True, 120, False),
        ("M3_Cooldown_24h", False, False, 1440, False),
        ("M4_Rising_ADX1d", False, False, 120, True),
        ("M5a_DonchADX22_CD24h", True, False, 1440, False),
        ("M5b_Pullback_CD24h", False, True, 1440, False),
    ]
    part_c_results: List[Dict[str, Any]] = []
    for u_name, u_syms in [("U6", U6), ("U8_NoADA", U8_NO_ADA), ("U15", U15)]:
        sub_ds = {s: all_ds[s] for s in u_syms}
        base_masks = build_topk_and_macro_masks(sub_ds, top_k=3, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
        rising_masks = {
            s: (base_masks[s] & df["adx14_1d_rising"].fillna(False)).astype(bool)
            for s, df in sub_ds.items()
        }
        for m_id, donch_adx22, pullback_only, cd_min, req_rising in mitigation_defs:
            m_settings = s_unhalted.model_copy(update={"cooldown_minutes": cd_min})
            masks_use = rising_masks if req_rising else base_masks
            if pullback_only:
                b_strats: List[BaseStrategy] = [LabPullbackCtaStrategy()]
            elif donch_adx22:
                b_strats = [LabPullbackCtaStrategy(), LabDonchian48Strategy(min_adx_4h=22.0)]
            else:
                b_strats = [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]
            strats_use = make_gated_strategies(masks_use, require_1d_slope=True, base_strats=b_strats)
            res = run_single_summary(
                label=f"{u_name}_{m_id}", datasets=sub_ds, meta_map=meta_map, settings=m_settings,
                strategies=strats_use, start_ms=start_5y_ms, end_ms=common_end_ms, years_float=5.0,
                with_wf_split=True,
            )
            res["universe"] = u_name
            res["mitigation"] = m_id
            part_c_results.append(res)
            console.print(
                f"  [green]C[/green] {u_name:8s} {m_id:21s} | Tr {res['trades']:3d} | Unh {res['net_pnl_usd']:+6.2f} "
                f"(PF {res['profit_factor']:.2f}, DD {res['max_dd_pct']:.1f}%, LStr {res['losing_streak']:2d}, "
                f"IS {res['is_pf']:.2f}/OOS {res['oos_pf']:.2f}) | Flr80 {'HIT' if res['floor80_hit_equiv'] else 'OK '}",
            )

    tc = Table(title="EXP-010 Part C: Causal LStr Mitigations across U6, U8_NoADA, U15 (5Y fapi Unhalted)")
    for col in ("Universe", "Mitigation", "Tr", "Unh($)", "PF", "DD%", "LStr", "IS/OOS PF", "Surv$80?"):
        tc.add_column(col, justify="left" if col in ("Universe", "Mitigation") else "right")
    for r in part_c_results:
        tc.add_row(
            r["universe"], r["mitigation"], str(r["trades"]), f"{r['net_pnl_usd']:+.2f}",
            f"{r['profit_factor']:.2f}", f"{r['max_dd_pct']:.1f}%", str(r["losing_streak"]),
            f"{r['is_pf']:.2f}/{r['oos_pf']:.2f}", "NO" if r["floor80_hit_equiv"] else "YES",
        )
    console.print(tc)

    # =========================================================================
    # PART D: Gold Perpetual (PAXGUSDT) Uncorrelated Asset Check
    # =========================================================================
    console.print("\n[bold cyan]=== PART D: Gold (PAXGUSDT) Uncorrelated Asset Check ===[/bold cyan]")
    paxg_fapi_map = load_enriched_1h_datasets(["PAXG"], source="fapi", days_1h=700, days_4h=760, end_ms=common_end_ms)
    paxg_fapi_df = paxg_fapi_map["PAXG"]
    non_na_macro = paxg_fapi_df[paxg_fapi_df["trend_spread_1d"].notna() & paxg_fapi_df["adx14_1d"].notna()]
    paxg_fapi_first_ms = int(paxg_fapi_df.iloc[0]["open_time_ms"])
    paxg_warmup_ms = int(non_na_macro.iloc[0]["open_time_ms"]) if not non_na_macro.empty else paxg_fapi_first_ms
    paxg_start_ms = max(
        int(datetime(2025, 6, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000),
        paxg_warmup_ms,
    )
    paxg_end_ms = min(common_end_ms, int(paxg_fapi_df.iloc[-1]["open_time_ms"]))
    paxg_years = max(0.01, (paxg_end_ms - paxg_start_ms) / (365.0 * 86_400_000))
    cal2026_start_ms = int(datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)

    console.print(
        f"PAXG fapi range: {datetime.fromtimestamp(paxg_fapi_first_ms/1000, tz=timezone.utc):%Y-%m-%d} -> "
        f"{datetime.fromtimestamp(paxg_end_ms/1000, tz=timezone.utc):%Y-%m-%d} UTC | "
        f"Valid post-EMA50_1d start: {datetime.fromtimestamp(paxg_start_ms/1000, tz=timezone.utc):%Y-%m-%d} ({paxg_years:.2f}Y)"
    )

    def _run_gold_case(
        label: str,
        ds: Dict[str, pd.DataFrame],
        gold_min_sl: float,
        masks: Optional[Dict[str, pd.Series]],
        require_slope: bool,
        start_ms: int,
        end_ms: int,
        yrs: float,
    ) -> Dict[str, Any]:
        base = [LabPullbackCtaStrategy(gold_min_sl_pct=gold_min_sl), LabDonchian48Strategy(gold_min_sl_pct=gold_min_sl)]
        strats = make_gated_strategies(masks, require_1d_slope=require_slope, base_strats=base)
        return run_single_summary(
            label=label, datasets=ds, meta_map=meta_map, settings=s_unhalted,
            strategies=strats, start_ms=start_ms, end_ms=end_ms, years_float=yrs,
            gold_min_sl_pct=gold_min_sl, with_wf_split=False,
        )

    part_d_fapi: List[Dict[str, Any]] = []
    ds_u3_paxg = {**ds_u3, "PAXG": paxg_fapi_df}
    ds_u6_paxg = {**ds_u6, "PAXG": paxg_fapi_df}
    ds_u8_paxg = {**{s: all_ds[s] for s in U8_NO_ADA}, "PAXG": paxg_fapi_df}

    # Masks for fapi Gold cases
    m_u6_only = build_topk_and_macro_masks(ds_u6, top_k=3, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    m_u6_plus_pool = build_topk_and_macro_masks(ds_u6_paxg, top_k=3, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    m_paxg_gate = build_topk_and_macro_masks({"PAXG": paxg_fapi_df}, top_k=0, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    m_u6_sleeve = {**m_u6_only, **m_paxg_gate}

    m_u8_only = build_topk_and_macro_masks({s: all_ds[s] for s in U8_NO_ADA}, top_k=3, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    m_u8_plus_pool = build_topk_and_macro_masks(ds_u8_paxg, top_k=3, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    m_u8_sleeve = {**m_u8_only, **m_paxg_gate}

    fapi_gold_cases = [
        ("PAXG_Only_sl080", {"PAXG": paxg_fapi_df}, 0.008, None, False),
        ("PAXG_Only_sl040", {"PAXG": paxg_fapi_df}, 0.004, None, False),
        ("U3_Base", ds_u3, 0.008, None, False),
        ("U3+PAXG_sl080", ds_u3_paxg, 0.008, None, False),
        ("U3+PAXG_sl040", ds_u3_paxg, 0.004, None, False),
        ("U6_Top3_Base", ds_u6, 0.008, m_u6_only, True),
        ("U6+PAXG_Pool_sl080", ds_u6_paxg, 0.008, m_u6_plus_pool, True),
        ("U6+PAXG_Pool_sl040", ds_u6_paxg, 0.004, m_u6_plus_pool, True),
        ("U6+PAXG_Sleeve_sl080", ds_u6_paxg, 0.008, m_u6_sleeve, True),
        ("U6+PAXG_Sleeve_sl040", ds_u6_paxg, 0.004, m_u6_sleeve, True),
        ("U8NoADA_Top3_Base", {s: all_ds[s] for s in U8_NO_ADA}, 0.008, m_u8_only, True),
        ("U8+PAXG_Pool_sl040", ds_u8_paxg, 0.004, m_u8_plus_pool, True),
        ("U8+PAXG_Sleeve_sl040", ds_u8_paxg, 0.004, m_u8_sleeve, True),
    ]
    for lbl, ds, gsl, msk, req_sl in fapi_gold_cases:
        r_all = _run_gold_case(lbl, ds, gsl, msk, req_sl, paxg_start_ms, paxg_end_ms, paxg_years)
        r_2026 = _run_gold_case(f"{lbl}_2026", ds, gsl, msk, req_sl, cal2026_start_ms, paxg_end_ms, 1.0)
        entry = {"label": lbl, "fapi_window": r_all, "cal_2026": r_2026}
        part_d_fapi.append(entry)
        console.print(
            f"  [green]D-fapi[/green] {lbl:22s} | Win({paxg_years:.2f}Y): {r_all['trades']:3d}t {r_all['net_pnl_usd']:+6.2f} "
            f"(PF {r_all['profit_factor']:.2f}, DD {r_all['max_dd_pct']:.1f}%) | "
            f"2026: {r_2026['trades']:3d}t {r_2026['net_pnl_usd']:+6.2f} (PF {r_2026['profit_factor']:.2f}, DD {r_2026['max_dd_pct']:.1f}%)",
        )

    td1 = Table(title=f"EXP-010 Part D1: Real Binance fapi PAXGUSDT ({paxg_years:.2f}Y: 2025-06 -> 2027-01 & 2026)")
    for col in ("Case", "Tr", "Net($)", "PF", "DD%", "LStr", "PAXG($)", "2026($)", "2026 PF", "2026 DD%"):
        td1.add_column(col, justify="left" if col == "Case" else "right")
    for e in part_d_fapi:
        rw = e["fapi_window"]
        r26 = e["cal_2026"]
        paxg_pnl = rw["per_symbol"].get("PAXG", {}).get("net_pnl_usd", 0.0)
        td1.add_row(
            e["label"], str(rw["trades"]), f"{rw['net_pnl_usd']:+.2f}", f"{rw['profit_factor']:.2f}",
            f"{rw['max_dd_pct']:.1f}%", str(rw["losing_streak"]), f"{paxg_pnl:+.2f}",
            f"{r26['net_pnl_usd']:+.2f}", f"{r26['profit_factor']:.2f}", f"{r26['max_dd_pct']:.1f}%",
        )
    console.print(td1)

    # Part D2: 5-Year Spot Binance Vision PAXGUSDT Proxy (explicitly labeled)
    part_d_vision: Dict[str, Any] = {"status": "UNAVAILABLE"}
    try:
        console.print("\n[bold cyan]Checking 5Y Spot Binance Vision PAXGUSDT Proxy (2022-2026)...[/bold cyan]")
        paxg_bv_map = load_enriched_1h_datasets(["PAXG"], source="vision", days_1h=1850, days_4h=1950, end_ms=common_end_ms)
        paxg_bv_df = paxg_bv_map["PAXG"]
        if paxg_bv_df.empty or len(paxg_bv_df) < 10000:
            raise ValueError(f"Insufficient vision PAXG bars: {len(paxg_bv_df)}")
        bv_start = max(start_5y_ms, int(paxg_bv_df.iloc[0]["open_time_ms"]))
        bv_end = min(common_end_ms, int(paxg_bv_df.iloc[-1]["open_time_ms"]))
        bv_years = max(0.01, (bv_end - bv_start) / (365.0 * 86_400_000))
        bv_cases_out: List[Dict[str, Any]] = []
        # Note: U3 stays on fapi while PAXG is explicitly labeled Spot Vision proxy for 5Y macro correlation check
        for lbl, ds, gsl in [
            ("PAXG_Vision_sl080", {"PAXG": paxg_bv_df}, 0.008),
            ("PAXG_Vision_sl040", {"PAXG": paxg_bv_df}, 0.004),
            ("U3_fapi+PAXG_Vis_sl080", {**ds_u3, "PAXG": paxg_bv_df}, 0.008),
            ("U3_fapi+PAXG_Vis_sl040", {**ds_u3, "PAXG": paxg_bv_df}, 0.004),
        ]:
            r5 = _run_gold_case(lbl, ds, gsl, None, False, bv_start, bv_end, bv_years)
            cal_map: Dict[str, Any] = {}
            for yr in (2022, 2023, 2024, 2025, 2026):
                ys = int(datetime(yr, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
                ye = min(int(datetime(yr + 1, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000) - 1, bv_end)
                if ye > ys:
                    cal_map[str(yr)] = _run_gold_case(
                        f"{lbl}_{yr}", ds, gsl, None, False, ys, ye,
                        max(0.01, (ye - ys) / (365.0 * 86_400_000)),
                    )
            bv_cases_out.append({"label": lbl, "five_year_unhalted": r5, "calendar_years": cal_map})
            console.print(
                f"  [green]D-vis [/green] {lbl:22s} | 5Y: {r5['trades']:3d}t {r5['net_pnl_usd']:+6.2f} "
                f"(PF {r5['profit_factor']:.2f}, DD {r5['max_dd_pct']:.1f}%, PAXG {r5['per_symbol'].get('PAXG',{}).get('net_pnl_usd',0):+.2f})",
            )
        td2 = Table(title="EXP-010 Part D2: 5Y Spot Vision PAXG Proxy (2022-2026, Unhalted, $100)")
        for col in ("Case", "Tr", "5Y($)", "PF", "DD%", "LStr", "PAXG($)", "2022", "2023", "2024", "2025", "2026"):
            td2.add_column(col, justify="left" if col == "Case" else "right")
        for e in bv_cases_out:
            r5 = e["five_year_unhalted"]
            cy = e["calendar_years"]
            td2.add_row(
                e["label"], str(r5["trades"]), f"{r5['net_pnl_usd']:+.2f}", f"{r5['profit_factor']:.2f}",
                f"{r5['max_dd_pct']:.1f}%", str(r5["losing_streak"]),
                f"{r5['per_symbol'].get('PAXG',{}).get('net_pnl_usd',0):+.2f}",
                f"{cy.get('2022',{}).get('net_pnl_usd',0):+.1f}", f"{cy.get('2023',{}).get('net_pnl_usd',0):+.1f}",
                f"{cy.get('2024',{}).get('net_pnl_usd',0):+.1f}", f"{cy.get('2025',{}).get('net_pnl_usd',0):+.1f}",
                f"{cy.get('2026',{}).get('net_pnl_usd',0):+.1f}",
            )
        console.print(td2)
        part_d_vision = {
            "status": "OK",
            "bars": len(paxg_bv_df),
            "start_utc": datetime.fromtimestamp(bv_start / 1000, tz=timezone.utc).strftime("%Y-%m-%d"),
            "end_utc": datetime.fromtimestamp(bv_end / 1000, tz=timezone.utc).strftime("%Y-%m-%d"),
            "cases": bv_cases_out,
        }
    except Exception as exc:
        console.print(f"[yellow][WARN] Vision PAXGUSDT 5Y proxy unavailable: {exc}[/yellow]")
        part_d_vision = {"status": "UNAVAILABLE", "reason": str(exc)}

    out_path = REPO_ROOT / "lab" / "output" / "exp010_topk_robustness.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_sec": round(time.time() - t0_all, 1),
        "common_start_5y_utc": datetime.fromtimestamp(start_5y_ms / 1000.0, tz=timezone.utc).isoformat(),
        "common_end_utc": datetime.fromtimestamp(common_end_ms / 1000.0, tz=timezone.utc).isoformat(),
        "universes": {
            "U3": U3,
            "U6": U6,
            "U8_NoADA": U8_NO_ADA,
            "U10": U10,
            "U12": U12,
            "U14_NoADA": U14_NO_ADA,
            "U15": U15,
        },
        "part_a_leave_one_out": part_a_results,
        "part_b_sensitivity_grid": {
            "summary": part_b_summary,
            "cells": part_b_cells,
        },
        "part_c_lstr_forensic_and_mitigations": {
            "v0_strategy_breakdown": v0_strat_bd,
            "v6_strategy_breakdown": v6_strat_bd,
            "v6_longest_streak_len": lstr_len,
            "v6_longest_streak_trades": lstr_trades,
            "mitigations": part_c_results,
        },
        "part_d_paxg_gold": {
            "paxg_fapi_first_utc": datetime.fromtimestamp(paxg_fapi_first_ms / 1000.0, tz=timezone.utc).isoformat(),
            "paxg_fapi_eval_start_utc": datetime.fromtimestamp(paxg_start_ms / 1000.0, tz=timezone.utc).isoformat(),
            "paxg_fapi_eval_end_utc": datetime.fromtimestamp(paxg_end_ms / 1000.0, tz=timezone.utc).isoformat(),
            "paxg_fapi_years": round(paxg_years, 3),
            "fapi_cases": part_d_fapi,
            "vision_5y_proxy": part_d_vision,
        },
    }
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(f"\n[bold green]Saved:[/bold green] {out_path} (elapsed {time.time()-t0_all:.1f}s)")


if __name__ == "__main__":
    main()
