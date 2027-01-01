from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd
from rich.console import Console
from rich.table import Table

REPO_ROOT = Path(__file__).resolve().parents[1]
BOT_SRC = REPO_ROOT / "bot" / "src"
if str(BOT_SRC) not in sys.path:
    sys.path.insert(0, str(BOT_SRC))

from hbot.backtest.engine import WalkForwardBacktester, compute_walk_forward_split
from hbot.config import Settings
from hbot.models import AssetMeta, PositionSizePlan, Regime, Signal
from hbot.risk import RiskManager, floor_to_decimals
from hbot.strategies.base import BaseStrategy
from hbot.strategies.registry import ALL_STRATEGIES
from lab.data_loader import fetch_binance_meta, load_enriched_1h_datasets


class ResearchRiskManager(RiskManager):
    """Lab-only RiskManager subclass allowing up to 2.5% risk/trade without modifying bot/src."""

    def compute_position_size(
        self,
        signal: Signal,
        equity: float,
        asset_meta: AssetMeta,
        risk_mult: float = 1.0,
    ) -> Tuple[Optional[PositionSizePlan], str]:
        min_sl = self.settings.min_sl_pct_for(signal.symbol)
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


class GatedStrategyWrapper(BaseStrategy):
    """Wraps a production strategy with strictly causal Top-K / daily macro eligibility masks."""

    def __init__(
        self,
        inner: BaseStrategy,
        allowed_masks: Optional[Dict[str, pd.Series]] = None,
        require_1d_slope: bool = False,
    ):
        self.inner = inner
        self.name = inner.name
        self.allowed_regimes = inner.allowed_regimes
        self.allowed_masks = allowed_masks
        self.require_1d_slope = require_1d_slope

    def generate_signal(
        self,
        df: pd.DataFrame,
        idx: int,
        symbol: str,
        regime: Regime,
        settings: Settings,
    ) -> Optional[Signal]:
        if self.allowed_masks is not None:
            mask = self.allowed_masks.get(symbol)
            if mask is None or not bool(mask.iloc[idx]):
                return None

        if self.require_1d_slope:
            slope = df.iloc[idx].get("ema50_slope5d_1d")
            if pd.isna(slope):
                return None
            slope_val = float(slope)
            if regime == Regime.TRENDING_UP and slope_val <= 0.0:
                return None
            if regime == Regime.TRENDING_DOWN and slope_val >= 0.0:
                return None

        return self.inner.generate_signal(df, idx, symbol, regime, settings)


def build_topk_and_macro_masks(
    datasets: Dict[str, pd.DataFrame],
    top_k: int = 0,
    min_adx_1d: float = 0.0,
    min_abs_spread_1d: float = 0.0,
    require_1d_slope: bool = False,
) -> Dict[str, pd.Series]:
    """
    Build strictly causal per-symbol boolean eligibility Series indexed like each symbol DataFrame.
    Cross-sectional Top-K ranks only already-closed 1d trend_strength_1d values at each open_time_ms.
    """
    base_masks: Dict[str, pd.Series] = {}
    strength_series: Dict[str, pd.Series] = {}

    for sym, df in datasets.items():
        allowed = pd.Series(True, index=df.index)
        if min_adx_1d > 0.0:
            allowed &= df["adx14_1d"].fillna(-1.0) >= min_adx_1d
        if min_abs_spread_1d > 0.0:
            allowed &= df["trend_spread_1d"].abs().fillna(-1.0) >= min_abs_spread_1d
        if require_1d_slope:
            sp = df["trend_spread_1d"]
            sl = df["ema50_slope5d_1d"]
            aligned = ((sp > 0.0) & (sl > 0.0)) | ((sp < 0.0) & (sl < 0.0))
            allowed &= aligned.fillna(False)

        base_masks[sym] = allowed
        if top_k > 0:
            ts_idx = pd.Index(df["open_time_ms"].values)
            s_val = pd.Series(df["trend_strength_1d"].values, index=ts_idx)
            strength_series[sym] = s_val.where(allowed.values)

    if top_k <= 0 or not strength_series:
        return base_masks

    strength_df = pd.DataFrame(strength_series)
    ranks_df = strength_df.rank(axis=1, ascending=False, method="first")

    out: Dict[str, pd.Series] = {}
    for sym, df in datasets.items():
        ts_keys = df["open_time_ms"].values
        sym_rank = ranks_df[sym].reindex(ts_keys).values
        in_topk = pd.Series(sym_rank <= top_k, index=df.index).fillna(False)
        out[sym] = (base_masks[sym] & in_topk).astype(bool)
    return out


def longest_losing_streak(trades: List[Dict[str, Any]]) -> int:
    best = cur = 0
    for t in trades:
        if t["net_pnl"] <= 0:
            cur += 1
            best = max(best, cur)
        else:
            cur = 0
    return best


def winning_months(trades: List[Dict[str, Any]]) -> Tuple[int, int]:
    buckets: Dict[str, float] = defaultdict(float)
    for t in trades:
        buckets[str(t["closed_at"])[:7]] += float(t["net_pnl"])
    return sum(1 for v in buckets.values() if v > 0), len(buckets)


def per_symbol_stats(trades: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in trades:
        buckets[str(t["symbol"])].append(t)
    out: Dict[str, Dict[str, Any]] = {}
    for sym in sorted(buckets.keys()):
        ts = buckets[sym]
        n = len(ts)
        wins = sum(1 for t in ts if t["net_pnl"] > 0)
        net = sum(t["net_pnl"] for t in ts)
        out[sym] = {
            "trades": n,
            "win_rate_pct": round(100.0 * wins / n, 1) if n else 0.0,
            "net_pnl_usd": round(net, 2),
        }
    return out


def make_research_settings(
    *,
    capital: float = 100.0,
    risk_pct: float = 0.01,
    floor_usd: float = 80.0,
    max_notional_usd: float = 250.0,
    daily_loss_limit_pct: float = 0.03,
    leverage: int = 5,
    quote_asset: str = "USDT",
    donchian_min_adx_4h: float = 0.0,
) -> Settings:
    return Settings(
        _env_file=None,
        timeframe="1h",
        exchange_venue="binance",
        binance_quote_asset=quote_asset,  # type: ignore[arg-type]
        initial_capital=capital,
        leverage=leverage,
        risk_per_trade_pct=risk_pct,
        max_notional_usd=max_notional_usd,
        max_open_positions=1,
        daily_loss_limit_pct=daily_loss_limit_pct,
        max_consec_losses=3,
        cooldown_minutes=120,
        equity_floor_usd=floor_usd,
        tp1_close_ratio=0.45,
        be_fee_buffer_pct=0.0010,
        time_stop_minutes=0,
        runner_trail_atr_mult=2.3,
        donchian_min_adx_4h=donchian_min_adx_4h,
    )


def evaluate_horizon(
    *,
    label: str,
    datasets: Dict[str, pd.DataFrame],
    meta_map: Dict[str, AssetMeta],
    settings: Settings,
    strategies: Sequence[BaseStrategy],
    start_ms: int,
    end_ms: int,
    years_float: float,
    use_research_rm: bool = False,
    with_wf_split: bool = True,
) -> Dict[str, Any]:
    def _bt() -> WalkForwardBacktester:
        bt = WalkForwardBacktester(settings, meta_map)
        if use_research_rm:
            bt.risk = ResearchRiskManager(settings)
        return bt

    m_full = _bt().run(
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
    weeks = max(years_float * 52.1429, 0.01)
    win_mo, tot_mo = winning_months(m_full.trades)
    cagr = (
        ((m_full.end_equity / settings.initial_capital) ** (1.0 / years_float) - 1.0) * 100.0
        if m_full.end_equity > 0 and years_float > 0
        else -100.0
    )

    out: Dict[str, Any] = {
        "label": label,
        "start_utc": datetime.fromtimestamp(start_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d"),
        "end_utc": datetime.fromtimestamp(end_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d"),
        "years": round(years_float, 3),
        "trades": m_full.trades_count,
        "trades_per_week": round(m_full.trades_count / weeks, 2),
        "win_rate_pct": m_full.win_rate_pct,
        "end_equity": m_full.end_equity,
        "net_pnl_usd": m_full.net_pnl_usd,
        "return_pct": m_full.return_pct,
        "cagr_pct": round(cagr, 2),
        "profit_factor": m_full.profit_factor,
        "max_dd_pct": m_full.max_drawdown_pct,
        "losing_streak": longest_losing_streak(m_full.trades),
        "fee_usd": m_full.total_fee_usd,
        "funding_usd": round(m_full.total_funding_usd, 2),
        "win_months": f"{win_mo}/{tot_mo}",
        "floor_hit": bool(settings.equity_floor_usd > 0 and m_full.end_equity <= settings.equity_floor_usd),
        "per_symbol": per_symbol_stats(m_full.trades),
    }

    if with_wf_split:
        sub_ds = {
            sym: df[(df["open_time_ms"] >= start_ms) & (df["open_time_ms"] <= end_ms)]
            for sym, df in datasets.items()
        }
        w_start, w_split, w_end = compute_walk_forward_split(sub_ds, train_ratio=0.70)
        m_is = _bt().run(
            label=label,
            datasets=datasets,
            strategies=strategies,
            start_ms=w_start,
            end_ms=w_split,
            window_name="IN_SAMPLE",
            bar_minutes=60,
            runner_trail_atr_mult=settings.runner_trail_atr_mult,
            adaptive=False,
        )
        m_oos = _bt().run(
            label=label,
            datasets=datasets,
            strategies=strategies,
            start_ms=w_split,
            end_ms=w_end,
            window_name="OUT_OF_SAMPLE",
            bar_minutes=60,
            runner_trail_atr_mult=settings.runner_trail_atr_mult,
            adaptive=False,
        )
        out["split_utc"] = datetime.fromtimestamp(w_split / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
        out["is_net_pnl"] = m_is.net_pnl_usd
        out["is_pf"] = m_is.profit_factor
        out["oos_trades"] = m_oos.trades_count
        out["oos_net_pnl"] = m_oos.net_pnl_usd
        out["oos_pf"] = m_oos.profit_factor
        out["oos_dd_pct"] = m_oos.max_drawdown_pct

    return out


def _parse_int_list(raw: str) -> List[int]:
    return [int(x.strip()) for x in raw.split(",") if x.strip()]


def main() -> None:
    parser = argparse.ArgumentParser(description="HBot Reusable Multi-Year Walk-Forward Backtest CLI (lab/)")
    parser.add_argument("--symbols", default="ETH,SOL,BNB")
    parser.add_argument("--years", default="1,2,3,4,5")
    parser.add_argument("--calendar-years", default="2022,2023,2024,2025,2026")
    parser.add_argument("--source", choices=["fapi", "vision"], default="fapi")
    parser.add_argument("--capital", type=float, default=100.0)
    parser.add_argument("--risk-pct", type=float, default=0.01)
    parser.add_argument("--floor-usd", type=float, default=80.0)
    parser.add_argument("--max-notional", type=float, default=250.0)
    parser.add_argument("--daily-loss-pct", type=float, default=0.03)
    parser.add_argument("--top-k", type=int, default=0)
    parser.add_argument("--min-adx-1d", type=float, default=0.0)
    parser.add_argument("--min-spread-1d", type=float, default=0.0)
    parser.add_argument("--require-1d-slope", action="store_true")
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    years_list = _parse_int_list(args.years)
    cal_years = _parse_int_list(args.calendar_years)

    meta_map = fetch_binance_meta()
    datasets = load_enriched_1h_datasets(symbols, source=args.source)
    common_end_ms = min(int(df["open_time_ms"].iloc[-1]) for df in datasets.values())

    masks = None
    if args.top_k > 0 or args.min_adx_1d > 0 or args.min_spread_1d > 0 or args.require_1d_slope:
        masks = build_topk_and_macro_masks(
            datasets,
            top_k=args.top_k,
            min_adx_1d=args.min_adx_1d,
            min_abs_spread_1d=args.min_spread_1d,
            require_1d_slope=args.require_1d_slope,
        )

    base_strats = [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]
    strats = (
        [GatedStrategyWrapper(st, allowed_masks=masks, require_1d_slope=args.require_1d_slope) for st in base_strats]
        if masks is not None
        else base_strats
    )
    settings = make_research_settings(
        capital=args.capital,
        risk_pct=args.risk_pct,
        floor_usd=args.floor_usd,
        max_notional_usd=args.max_notional,
        daily_loss_limit_pct=args.daily_loss_pct,
    )
    use_rrm = args.risk_pct > 0.015

    trailing_rows: List[Dict[str, Any]] = []
    for y in years_list:
        s_ms = common_end_ms - 365 * y * 86_400_000
        trailing_rows.append(
            evaluate_horizon(
                label=f"{y}Y_{args.source}",
                datasets=datasets,
                meta_map=meta_map,
                settings=settings,
                strategies=strats,
                start_ms=s_ms,
                end_ms=common_end_ms,
                years_float=float(y),
                use_research_rm=use_rrm,
            )
        )

    cal_rows: List[Dict[str, Any]] = []
    for yr in cal_years:
        s_ms = int(datetime(yr, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
        e_ms = min(int(datetime(yr + 1, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000) - 1, common_end_ms)
        yrs_f = max(0.01, (e_ms - s_ms) / (365.0 * 86_400_000))
        cal_rows.append(
            evaluate_horizon(
                label=f"CAL_{yr}",
                datasets=datasets,
                meta_map=meta_map,
                settings=settings,
                strategies=strats,
                start_ms=s_ms,
                end_ms=e_ms,
                years_float=yrs_f,
                use_research_rm=use_rrm,
                with_wf_split=False,
            )
        )

    console = Console()
    t1 = Table(title=f"Trailing Multi-Year ({','.join(symbols)} | {args.source} | ${args.capital:.0f} | Risk {args.risk_pct*100:.1f}%)")
    for col in ("Run", "Tr", "Win%", "End($)", "Net($)", "PF", "MaxDD%", "LStr", "WinMo", "Floor?", "IS/OOS PF"):
        t1.add_column(col, justify="left" if col == "Run" else "right")
    for r in trailing_rows:
        t1.add_row(
            r["label"],
            str(r["trades"]),
            f"{r['win_rate_pct']:.1f}%",
            f"{r['end_equity']:.2f}",
            f"{r['net_pnl_usd']:+.2f}",
            f"{r['profit_factor']:.2f}",
            f"{r['max_dd_pct']:.2f}%",
            str(r["losing_streak"]),
            r["win_months"],
            "YES" if r["floor_hit"] else "NO",
            f"{r.get('is_pf', 0):.2f}/{r.get('oos_pf', 0):.2f}",
        )
    console.print(t1)

    if cal_rows:
        t2 = Table(title="Standalone Calendar Years")
        for col in ("Year", "Tr", "Win%", "Net($)", "PF", "MaxDD%", "LStr", "WinMo", "Floor?"):
            t2.add_column(col, justify="left" if col == "Year" else "right")
        for r in cal_rows:
            t2.add_row(
                r["label"],
                str(r["trades"]),
                f"{r['win_rate_pct']:.1f}%",
                f"{r['net_pnl_usd']:+.2f}",
                f"{r['profit_factor']:.2f}",
                f"{r['max_dd_pct']:.2f}%",
                str(r["losing_streak"]),
                r["win_months"],
                "YES" if r["floor_hit"] else "NO",
            )
        console.print(t2)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps({"config": vars(args), "trailing": trailing_rows, "calendar": cal_rows}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        console.print(f"Saved: {out_path}")


if __name__ == "__main__":
    main()
