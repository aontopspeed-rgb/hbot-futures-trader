from __future__ import annotations

import bisect
import json
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd
from rich.console import Console
from rich.table import Table

from hbot.backtest.engine import WalkForwardBacktester, _PendingMaker, _SimPosition, compute_walk_forward_split
from hbot.config import Settings
from hbot.models import AssetMeta, BacktestMetrics, EntryType, Regime, Side, Signal
from hbot.risk import RiskManager
from hbot.strategies.base import BaseStrategy
from hbot.strategies.registry import ALL_STRATEGIES, detect_rule_regime_from_row
from lab.data_loader import REPO_ROOT, fetch_binance_meta, load_enriched_1h_datasets
from lab.exp010_topk_robustness import LabDonchian48Strategy, LabPullbackCtaStrategy
from lab.macro_calendar import load_macro_calendar
from lab.multi_year_cli import (
    GatedStrategyWrapper,
    ResearchRiskManager,
    build_topk_and_macro_masks,
    longest_losing_streak,
    make_research_settings,
    per_symbol_stats,
    winning_months,
)

U3 = ["ETH", "SOL", "BNB"]
U6 = ["ETH", "SOL", "BNB", "AVAX", "ADA", "LINK"]
U8_NO_ADA = ["ETH", "SOL", "BNB", "AVAX", "LINK", "DOGE", "XRP", "DOT"]
ALL_NEEDED = sorted(set(U3 + U6 + U8_NO_ADA))

HOUR_MS = 3_600_000
MIN_MS = 60_000


@dataclass
class _FastBar:
    high: float
    low: float
    close: float
    atr14: float


class LabFastBacktester:
    """
    Fast, zero-lookahead exact mirror of WalkForwardBacktester for 1h bars with:
      - precomputed per-bar bar arrays & candidate signals (orders of magnitude faster)
      - optional per-symbol consecutive-loss cooldown
      - optional causal macro calendar blackout (entry block + optional pre-news pending cancel)
    Equivalence with production WalkForwardBacktester is asserted at startup.
    """

    def __init__(self, datasets: Dict[str, pd.DataFrame], meta_map: Dict[str, AssetMeta]):
        self.sym_order: List[str] = list(datasets.keys())
        self.meta_map = meta_map
        self.bar_lookup: Dict[str, Dict[int, _FastBar]] = {}
        self.all_ts_sorted: List[int] = []
        self.day_keys: Dict[int, str] = {}

        all_ts_set = set()
        for sym, df in datasets.items():
            opens = df["open_time_ms"].astype("int64").tolist()
            highs = df["high"].astype("float64").tolist()
            lows = df["low"].astype("float64").tolist()
            closes = df["close"].astype("float64").tolist()
            if "atr14" in df.columns:
                atrs = df["atr14"].fillna(0.0).astype("float64").tolist()
            else:
                atrs = [0.0] * len(opens)
            self.bar_lookup[sym] = {
                ts: _FastBar(h, lo, c, a) for ts, h, lo, c, a in zip(opens, highs, lows, closes, atrs)
            }
            all_ts_set.update(opens)

        self.all_ts_sorted = sorted(all_ts_set)
        for ts in self.all_ts_sorted:
            self.day_keys[ts] = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")

        # Keep raw datasets only for signal precomputation
        self._datasets = datasets

    def precompute_signals(
        self,
        strategies: Sequence[BaseStrategy],
        settings_for_sig: Settings,
        start_ms: int,
        end_ms: int,
    ) -> Dict[int, List[Signal]]:
        """Precompute ordered candidate signals at each ts_ms matching WalkForwardBacktester iteration order."""
        # Build per-(sym, ts) index lists matching WalkForwardBacktester
        regimes_by_sym: Dict[str, Dict[int, Tuple[int, Regime]]] = {}
        for sym in self.sym_order:
            df = self._datasets[sym]
            sub = df[(df["open_time_ms"] >= start_ms) & (df["open_time_ms"] <= end_ms)]
            sym_reg: Dict[int, Tuple[int, Regime]] = {}
            for row_idx in sub.index:
                ts = int(df.loc[row_idx, "open_time_ms"])
                reg = detect_rule_regime_from_row(df.loc[row_idx])
                if reg != Regime.HIGH_RISK:
                    sym_reg[ts] = (int(row_idx), reg)
            regimes_by_sym[sym] = sym_reg

        sig_map: Dict[int, List[Signal]] = {}
        lo_i = bisect.bisect_left(self.all_ts_sorted, start_ms)
        hi_i = bisect.bisect_right(self.all_ts_sorted, end_ms)
        for ts in self.all_ts_sorted[lo_i:hi_i]:
            cands: List[Signal] = []
            for sym in self.sym_order:
                info = regimes_by_sym[sym].get(ts)
                if info is None:
                    continue
                row_idx, reg = info
                df = self._datasets[sym]
                for strat in strategies:
                    if reg not in strat.allowed_regimes:
                        continue
                    sig = strat.generate_signal(df, row_idx, sym, reg, settings_for_sig)
                    if sig is not None:
                        cands.append(sig)
            if cands:
                sig_map[ts] = cands
        return sig_map

    @staticmethod
    def _has_event_in_range(events_ms: Sequence[int], left_excl: int, right_incl: int) -> bool:
        """True if any sorted event timestamp satisfies left_excl < ev <= right_incl."""
        if not events_ms:
            return False
        idx = bisect.bisect_right(events_ms, left_excl)
        return idx < len(events_ms) and events_ms[idx] <= right_incl

    @staticmethod
    def _has_event_in_closed_range(events_ms: Sequence[int], left_incl: int, right_incl: int) -> bool:
        """True if any sorted event timestamp satisfies left_incl <= ev <= right_incl."""
        if not events_ms:
            return False
        idx = bisect.bisect_left(events_ms, left_incl)
        return idx < len(events_ms) and events_ms[idx] <= right_incl

    def run(
        self,
        *,
        label: str,
        sig_map: Dict[int, List[Signal]],
        settings: Settings,
        start_ms: int,
        end_ms: int,
        window_name: str = "FULL",
        use_research_rm: bool = False,
        sym_max_consec_losses: int = 0,
        sym_cooldown_hours: int = 0,
        blackout_events_ms: Sequence[int] = (),
        pre_mins: int = 0,
        post_mins: int = 0,
        cancel_pending_on_blackout: bool = False,
        allowed_symbols: Optional[Sequence[str]] = None,
    ) -> BacktestMetrics:
        risk = ResearchRiskManager(settings) if use_research_rm else RiskManager(settings)
        maker_fee, taker_fee, slip_bps = settings.effective_fee_profile()
        slip = slip_bps / 10_000.0
        funding_bars_per_8h = 8.0
        runner_trail_atr_mult = settings.runner_trail_atr_mult
        be_buf = settings.be_fee_buffer_pct
        funding_rate = settings.funding_rate_8h
        allowed_set = set(allowed_symbols) if allowed_symbols is not None else None

        equity = settings.initial_capital
        peak_equity = equity
        max_dd_pct = 0.0
        day_key: Optional[str] = None
        day_start_equity = equity
        daily_pnl = 0.0
        consec_losses = 0
        cooldown_until_ms = 0
        sym_consec: Dict[str, int] = defaultdict(int)
        sym_cd_until: Dict[str, int] = defaultdict(int)

        pre_ms = pre_mins * MIN_MS
        post_ms = post_mins * MIN_MS
        has_blackout = bool(blackout_events_ms)

        pos: Optional[_SimPosition] = None
        pending: Optional[_PendingMaker] = None
        trades: List[Dict[str, Any]] = []
        equity_curve: List[Dict[str, Any]] = []
        signals_generated = 0
        signals_skipped_unfilled = 0
        maker_signals = 0
        maker_filled = 0

        lo_i = bisect.bisect_left(self.all_ts_sorted, start_ms)
        hi_i = bisect.bisect_right(self.all_ts_sorted, end_ms)
        timeline = self.all_ts_sorted[lo_i:hi_i]
        # Track last available bar per symbol inside window for END_OF_TEST
        last_bar_ts_by_sym: Dict[str, int] = {}
        if allowed_set is not None:
            for sym in allowed_set:
                last_bar_ts_by_sym[sym] = 0

        def _finalize(p: _SimPosition, ts_ms: int, reason: str) -> Dict[str, Any]:
            avg_exit = p.exit_weighted_sum / max(p.exit_qty_sum, 1e-12)
            net = p.realized_gross - p.fees_usd - p.funding_usd
            hold_mins = max(0.0, (ts_ms - p.opened_ms) / 60_000.0)
            return {
                "symbol": p.symbol,
                "side": p.side.value,
                "strategy": p.strategy,
                "regime": p.regime,
                "entry_price": round(p.entry_price, 6),
                "avg_exit_price": round(avg_exit, 6),
                "qty": p.qty_initial,
                "notional_usd": round(p.notional_usd, 2),
                "gross_pnl": round(p.realized_gross, 4),
                "fee_usd": round(p.fees_usd, 4),
                "funding_usd": round(p.funding_usd, 4),
                "net_pnl": round(net, 4),
                "exit_reason": reason,
                "tp1_hit": p.tp1_hit,
                "hold_minutes": round(hold_mins, 1),
                "opened_at": datetime.fromtimestamp(p.opened_ms / 1000.0, tz=timezone.utc).isoformat(),
                "closed_at": datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat(),
            }

        def _close_rem(p: _SimPosition, exit_px: float, ts_ms: int, reason: str, is_maker: bool) -> Dict[str, Any]:
            qty = p.qty_remaining
            if p.side == Side.LONG:
                p.realized_gross += (exit_px - p.entry_price) * qty
            else:
                p.realized_gross += (p.entry_price - exit_px) * qty
            fee_rate = maker_fee if is_maker else taker_fee
            p.fees_usd += qty * exit_px * fee_rate
            p.exit_weighted_sum += exit_px * qty
            p.exit_qty_sum += qty
            p.qty_remaining = 0.0
            return _finalize(p, ts_ms, reason)

        def _open_pos(sig: Signal, cur_eq: float, step_i: int, ts_ms: int, is_maker: bool) -> Optional[_SimPosition]:
            meta = self.meta_map.get(sig.symbol)
            if meta is None:
                return None
            plan, _status = risk.compute_position_size(sig, cur_eq, meta, risk_mult=1.0)
            if plan is None:
                return None
            if is_maker:
                fill_px = sig.entry_price
                fee_rate = maker_fee
            else:
                fill_px = sig.entry_price * (1.0 + slip) if sig.side == Side.LONG else sig.entry_price * (1.0 - slip)
                fee_rate = taker_fee
            return _SimPosition(
                symbol=sig.symbol,
                side=sig.side,
                strategy=sig.strategy,
                regime=sig.regime.value,
                entry_type=sig.entry_type,
                entry_price=fill_px,
                qty_initial=plan.qty_total,
                qty_remaining=plan.qty_total,
                qty_tp1=plan.qty_tp1,
                notional_usd=plan.qty_total * fill_px,
                stop_loss=sig.stop_loss,
                tp1_price=sig.tp1_price,
                tp2_price=sig.tp2_price,
                entry_bar_idx=step_i,
                opened_ms=ts_ms,
                fees_usd=plan.qty_total * fill_px * fee_rate,
            )

        for step, ts_ms in enumerate(timeline):
            cur_day = self.day_keys[ts_ms]
            if cur_day != day_key:
                day_key = cur_day
                day_start_equity = equity
                daily_pnl = 0.0

            # Track last bar inside window for any symbol in universe (only needed at end)
            # Pre-news pending cancel BEFORE checking Step 1 fill on [ts_ms, ts_ms + HOUR_MS]
            if pending is not None and pos is None and has_blackout and cancel_pending_on_blackout:
                # Overlap between [ev - pre_ms, ev + post_ms] and [ts_ms, ts_ms + HOUR_MS]:
                # ev > ts_ms - post_ms  AND  ev <= ts_ms + HOUR_MS + pre_ms
                if self._has_event_in_range(blackout_events_ms, ts_ms - post_ms, ts_ms + HOUR_MS + pre_ms):
                    signals_skipped_unfilled += 1
                    pending = None

            # 1) Manage pending Maker Limit fill or expiration
            if pending is not None and pos is None:
                sym = pending.signal.symbol
                bar = self.bar_lookup[sym].get(ts_ms)
                if bar is not None:
                    sig = pending.signal
                    filled = (
                        (sig.side == Side.LONG and bar.low <= sig.entry_price)
                        or (sig.side == Side.SHORT and bar.high >= sig.entry_price)
                    )
                    if filled:
                        pos = _open_pos(sig, equity, step, ts_ms, is_maker=True)
                        if pos is not None:
                            maker_filled += 1
                        pending = None
                    elif ts_ms >= pending.expires_at_ms:
                        signals_skipped_unfilled += 1
                        pending = None

            # 2) Manage open position (conservative SL-first)
            if pos is not None:
                bar = self.bar_lookup[pos.symbol].get(ts_ms)
                if bar is not None:
                    pos.funding_usd += (pos.qty_remaining * bar.close) * (funding_rate / funding_bars_per_8h)
                    closed_trade: Optional[Dict[str, Any]] = None
                    if pos.side == Side.LONG:
                        if bar.low <= pos.stop_loss:
                            closed_trade = _close_rem(
                                pos, pos.stop_loss * (1.0 - slip), ts_ms, "BE_STOP" if pos.tp1_hit else "SL", False
                            )
                        else:
                            if not pos.tp1_hit and bar.high >= pos.tp1_price:
                                qty = min(pos.qty_tp1, pos.qty_remaining)
                                pos.realized_gross += (pos.tp1_price - pos.entry_price) * qty
                                pos.fees_usd += qty * pos.tp1_price * maker_fee
                                pos.exit_weighted_sum += pos.tp1_price * qty
                                pos.exit_qty_sum += qty
                                pos.qty_remaining = max(0.0, pos.qty_remaining - qty)
                                pos.tp1_hit = True
                                pos.stop_loss = pos.entry_price * (1.0 + be_buf)
                                if pos.qty_remaining <= 1e-12:
                                    closed_trade = _finalize(pos, ts_ms, "TP1_FULL")
                            if closed_trade is None and pos.tp1_hit and bar.high >= pos.tp2_price:
                                closed_trade = _close_rem(pos, pos.tp2_price, ts_ms, "TP2", True)
                            if closed_trade is None and pos.tp1_hit and runner_trail_atr_mult > 0 and bar.atr14 > 0:
                                pos.stop_loss = max(pos.stop_loss, bar.high - runner_trail_atr_mult * bar.atr14)
                    else:
                        if bar.high >= pos.stop_loss:
                            closed_trade = _close_rem(
                                pos, pos.stop_loss * (1.0 + slip), ts_ms, "BE_STOP" if pos.tp1_hit else "SL", False
                            )
                        else:
                            if not pos.tp1_hit and bar.low <= pos.tp1_price:
                                qty = min(pos.qty_tp1, pos.qty_remaining)
                                pos.realized_gross += (pos.entry_price - pos.tp1_price) * qty
                                pos.fees_usd += qty * pos.tp1_price * maker_fee
                                pos.exit_weighted_sum += pos.tp1_price * qty
                                pos.exit_qty_sum += qty
                                pos.qty_remaining = max(0.0, pos.qty_remaining - qty)
                                pos.tp1_hit = True
                                pos.stop_loss = pos.entry_price * (1.0 - be_buf)
                                if pos.qty_remaining <= 1e-12:
                                    closed_trade = _finalize(pos, ts_ms, "TP1_FULL")
                            if closed_trade is None and pos.tp1_hit and bar.low <= pos.tp2_price:
                                closed_trade = _close_rem(pos, pos.tp2_price, ts_ms, "TP2", True)
                            if closed_trade is None and pos.tp1_hit and runner_trail_atr_mult > 0 and bar.atr14 > 0:
                                pos.stop_loss = min(pos.stop_loss, bar.low + runner_trail_atr_mult * bar.atr14)

                    if closed_trade is not None:
                        net = closed_trade["net_pnl"]
                        equity += net
                        daily_pnl += net
                        closed_trade["pnl_pct_equity"] = net / max(equity - net, 1.0)
                        trades.append(closed_trade)
                        if net <= 0:
                            consec_losses += 1
                            if consec_losses >= settings.max_consec_losses:
                                cooldown_until_ms = ts_ms + settings.cooldown_minutes * 60_000
                            if sym_max_consec_losses > 0:
                                sc = sym_consec[pos.symbol] + 1
                                sym_consec[pos.symbol] = sc
                                if sc >= sym_max_consec_losses:
                                    sym_cd_until[pos.symbol] = ts_ms + sym_cooldown_hours * HOUR_MS
                        else:
                            consec_losses = 0
                            if sym_max_consec_losses > 0:
                                sym_consec[pos.symbol] = 0
                        pos = None

            if equity > peak_equity:
                peak_equity = equity
            dd = (peak_equity - equity) / peak_equity if peak_equity > 0 else 0.0
            if dd > max_dd_pct:
                max_dd_pct = dd
            equity_curve.append({"ts": cur_day, "equity": round(equity, 2)})

            if pos is not None or pending is not None:
                continue
            if equity <= settings.equity_floor_usd:
                break
            daily_limit = -abs(day_start_equity * settings.daily_loss_limit_pct)
            if daily_pnl <= daily_limit:
                continue
            if consec_losses >= settings.max_consec_losses and ts_ms < cooldown_until_ms:
                continue

            if has_blackout:
                decision_ms = ts_ms + HOUR_MS
                if self._has_event_in_closed_range(blackout_events_ms, decision_ms - post_ms, decision_ms + pre_ms):
                    continue

            raw_cands = sig_map.get(ts_ms)
            if not raw_cands:
                continue
            cands = raw_cands
            if allowed_set is not None or sym_max_consec_losses > 0:
                filtered: List[Signal] = []
                for s in raw_cands:
                    if allowed_set is not None and s.symbol not in allowed_set:
                        continue
                    if sym_max_consec_losses > 0 and ts_ms < sym_cd_until.get(s.symbol, 0):
                        continue
                    filtered.append(s)
                cands = filtered
            if not cands:
                continue

            best = max(cands, key=lambda s: s.score)
            signals_generated += 1
            if best.entry_type == EntryType.MAKER_LIMIT:
                maker_signals += 1
                pending = _PendingMaker(signal=best, expires_at_ms=ts_ms + best.ttl_bars * HOUR_MS)
            else:
                pos = _open_pos(best, equity, step, ts_ms, is_maker=False)

        if pos is not None:
            sym_bars = self.bar_lookup[pos.symbol]
            last_ts = max(t for t in timeline if t in sym_bars)
            closed_trade = _close_rem(pos, sym_bars[last_ts].close, last_ts, "END_OF_TEST", False)
            net = closed_trade["net_pnl"]
            equity += net
            closed_trade["pnl_pct_equity"] = net / max(equity - net, 1.0)
            trades.append(closed_trade)

        n = len(trades)
        wins = [t["net_pnl"] for t in trades if t["net_pnl"] > 0]
        losses = [t["net_pnl"] for t in trades if t["net_pnl"] <= 0]
        gw = sum(wins)
        gl = abs(sum(losses))
        pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
        net_pnl = equity - settings.initial_capital
        return BacktestMetrics(
            label=label,
            window=window_name,
            venue=settings.exchange_venue,
            start_equity=round(settings.initial_capital, 2),
            end_equity=round(equity, 2),
            net_pnl_usd=round(net_pnl, 2),
            return_pct=round(100.0 * net_pnl / settings.initial_capital, 2),
            trades_count=n,
            wins=len(wins),
            losses=len(losses),
            win_rate_pct=round(100.0 * len(wins) / n, 1) if n > 0 else 0.0,
            profit_factor=round(pf, 2),
            max_drawdown_pct=round(100.0 * max_dd_pct, 2),
            total_fee_usd=round(sum(t["fee_usd"] for t in trades), 2),
            total_funding_usd=round(sum(t["funding_usd"] for t in trades), 3),
            avg_hold_minutes=round(sum(t["hold_minutes"] for t in trades) / n, 1) if n > 0 else 0.0,
            tp1_hit_rate_pct=round(100.0 * sum(1 for t in trades if t["tp1_hit"]) / n, 1) if n > 0 else 0.0,
            maker_fill_rate_pct=round(100.0 * maker_filled / maker_signals, 1) if maker_signals > 0 else 100.0,
            signals_generated=signals_generated,
            signals_skipped_unfilled=signals_skipped_unfilled,
            equity_curve=equity_curve,
            trades=trades,
        )


def floor_survival_from_trades(trades: List[Dict[str, Any]], initial: float = 100.0, floor_usd: float = 80.0) -> Tuple[bool, float]:
    eq = initial
    for t in trades:
        eq += float(t["net_pnl"])
        if eq <= floor_usd:
            return True, round(eq - initial, 2)
    return False, round(eq - initial, 2)


def summarize_metrics(
    m: BacktestMetrics,
    years_float: float,
    floor_usd: float = 80.0,
    is_m: Optional[BacktestMetrics] = None,
    oos_m: Optional[BacktestMetrics] = None,
) -> Dict[str, Any]:
    win_mo, tot_mo = winning_months(m.trades)
    f_hit, f_net = floor_survival_from_trades(m.trades, m.start_equity, floor_usd)
    cagr = (
        ((m.end_equity / m.start_equity) ** (1.0 / years_float) - 1.0) * 100.0
        if m.end_equity > 0 and years_float > 0
        else -100.0
    )
    out: Dict[str, Any] = {
        "label": m.label,
        "trades": m.trades_count,
        "trades_per_week": round(m.trades_count / max(years_float * 52.1429, 0.01), 2),
        "win_rate_pct": m.win_rate_pct,
        "end_equity": m.end_equity,
        "net_pnl_usd": m.net_pnl_usd,
        "cagr_pct": round(cagr, 2),
        "profit_factor": m.profit_factor,
        "max_dd_pct": m.max_drawdown_pct,
        "losing_streak": longest_losing_streak(m.trades),
        "fee_usd": m.total_fee_usd,
        "funding_usd": round(m.total_funding_usd, 2),
        "win_months": f"{win_mo}/{tot_mo}",
        "signals_skipped_unfilled": m.signals_skipped_unfilled,
        "floor_hit": f_hit,
        "floor_net_usd": f_net,
        "per_symbol": per_symbol_stats(m.trades),
    }
    if is_m is not None and oos_m is not None:
        out["is_pf"] = is_m.profit_factor
        out["is_net_pnl"] = is_m.net_pnl_usd
        out["oos_pf"] = oos_m.profit_factor
        out["oos_net_pnl"] = oos_m.net_pnl_usd
        out["oos_dd_pct"] = oos_m.max_drawdown_pct
    return out


def verify_exact_equivalence(
    name: str,
    datasets: Dict[str, pd.DataFrame],
    meta_map: Dict[str, AssetMeta],
    strategies: Sequence[BaseStrategy],
    settings: Settings,
    start_ms: int,
    end_ms: int,
) -> Dict[str, Any]:
    prod_m = WalkForwardBacktester(settings, meta_map).run(
        label=name, datasets=datasets, strategies=strategies,
        start_ms=start_ms, end_ms=end_ms, window_name="FULL",
        bar_minutes=60, runner_trail_atr_mult=settings.runner_trail_atr_mult, adaptive=False,
    )
    fast_bt = LabFastBacktester(datasets, meta_map)
    sig_map = fast_bt.precompute_signals(strategies, settings, start_ms, end_ms)
    fast_m = fast_bt.run(label=name, sig_map=sig_map, settings=settings, start_ms=start_ms, end_ms=end_ms)

    assert prod_m.trades_count == fast_m.trades_count, f"{name}: trades {prod_m.trades_count} != {fast_m.trades_count}"
    assert prod_m.end_equity == fast_m.end_equity, f"{name}: end_eq {prod_m.end_equity} != {fast_m.end_equity}"
    assert prod_m.profit_factor == fast_m.profit_factor, f"{name}: pf {prod_m.profit_factor} != {fast_m.profit_factor}"
    assert prod_m.max_drawdown_pct == fast_m.max_drawdown_pct, f"{name}: dd {prod_m.max_drawdown_pct} != {fast_m.max_drawdown_pct}"
    for i, (tp, tf) in enumerate(zip(prod_m.trades, fast_m.trades)):
        for k in ("symbol", "opened_at", "closed_at", "net_pnl"):
            assert tp[k] == tf[k], f"{name} trade #{i} mismatch on {k}: {tp[k]} != {tf[k]}"
    return {
        "name": name,
        "status": "EXACT_MATCH",
        "trades": prod_m.trades_count,
        "end_equity": prod_m.end_equity,
        "pf": prod_m.profit_factor,
        "max_dd_pct": prod_m.max_drawdown_pct,
    }


def news_attribution(trades: List[Dict[str, Any]], events_by_type: Dict[str, List[int]]) -> Dict[str, Any]:
    buckets: Dict[str, List[float]] = defaultdict(list)
    window_ms = 2 * HOUR_MS
    for t in trades:
        opened_ms = int(datetime.fromisoformat(t["opened_at"]).timestamp() * 1000)
        matched: Optional[str] = None
        for et in ("FOMC", "CPI", "NFP"):
            evs = events_by_type[et]
            idx = bisect.bisect_left(evs, opened_ms - window_ms)
            if idx < len(evs) and evs[idx] <= opened_ms + window_ms:
                matched = et
                break
        buckets[matched or "NON_NEWS"].append(float(t["net_pnl"]))

    out: Dict[str, Any] = {}
    for k in ("FOMC", "CPI", "NFP", "NON_NEWS"):
        vals = buckets.get(k, [])
        n = len(vals)
        wins = [v for v in vals if v > 0]
        losses = [v for v in vals if v <= 0]
        gw, gl = sum(wins), abs(sum(losses))
        out[k] = {
            "trades": n,
            "win_rate_pct": round(100.0 * len(wins) / n, 1) if n else 0.0,
            "pf": round(gw / gl, 2) if gl > 0 else (99.0 if gw > 0 else 0.0),
            "net_pnl_usd": round(sum(vals), 2),
            "avg_pnl_usd": round(sum(vals) / n, 3) if n else 0.0,
        }
    return out


def main() -> None:
    t0 = time.time()
    console = Console(width=150)
    meta_map = fetch_binance_meta()
    cal = load_macro_calendar()
    ev_all_ms = sorted(int(e["timestamp_ms"]) for e in cal["events"])
    ev_by_type: Dict[str, List[int]] = {
        et: sorted(int(e["timestamp_ms"]) for e in cal["events"] if e["event_type"] == et)
        for et in ("FOMC", "CPI", "NFP")
    }
    console.print(f"[bold cyan]EXP-011: Loaded official US macro calendar: {cal['counts']['totals']}[/bold cyan]")

    all_ds = load_enriched_1h_datasets(ALL_NEEDED, source="fapi", days_1h=1850, days_4h=1950)
    common_end_ms = min(int(df["open_time_ms"].iloc[-1]) for df in all_ds.values())
    start_5y_ms = common_end_ms - 365 * 5 * 86_400_000
    s_unh = make_research_settings(capital=100.0, risk_pct=0.01, floor_usd=0.0, max_notional_usd=250.0)
    s_flr = make_research_settings(capital=100.0, risk_pct=0.01, floor_usd=80.0, max_notional_usd=250.0)

    # Prepare subsets and masks
    ds_u3 = {s: all_ds[s] for s in U3}
    ds_u6 = {s: all_ds[s] for s in U6}
    ds_u8 = {s: all_ds[s] for s in U8_NO_ADA}

    raw_strats = [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]
    adx_strats = [LabPullbackCtaStrategy(), LabDonchian48Strategy(min_adx_4h=22.0)]

    masks_u6_k3 = build_topk_and_macro_masks(ds_u6, top_k=3, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    masks_u6_k2 = build_topk_and_macro_masks(ds_u6, top_k=2, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    masks_u8_k3 = build_topk_and_macro_masks(ds_u8, top_k=3, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)
    masks_u8_k2 = build_topk_and_macro_masks(ds_u8, top_k=2, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True)

    def _gate(base: Sequence[BaseStrategy], masks: Dict[str, pd.Series]) -> List[BaseStrategy]:
        return [GatedStrategyWrapper(st, allowed_masks=masks, require_1d_slope=True) for st in base]

    # MANDATORY EQUIVALENCE SELF-TEST
    console.print("\n[bold cyan]=== SELF-TEST: LabFastBacktester vs Production WalkForwardBacktester ===[/bold cyan]")
    eq_v0 = verify_exact_equivalence("V0_Base3", ds_u3, meta_map, raw_strats, s_unh, start_5y_ms, common_end_ms)
    eq_v6 = verify_exact_equivalence("V6_Full_U6_K3", ds_u6, meta_map, _gate(raw_strats, masks_u6_k3), s_unh, start_5y_ms, common_end_ms)
    console.print("  [green]EXACT_MATCH[/green]", eq_v0)
    console.print("  [green]EXACT_MATCH[/green]", eq_v6)

    # Precompute fast backtesters & signal caches once
    bt_u3 = LabFastBacktester(ds_u3, meta_map)
    bt_u6 = LabFastBacktester(ds_u6, meta_map)
    bt_u8 = LabFastBacktester(ds_u8, meta_map)

    console.print("\n[cyan]Precomputing ordered 5Y signals (one-time)...[/cyan]")
    sig_u3_raw = bt_u3.precompute_signals(raw_strats, s_unh, start_5y_ms, common_end_ms)
    sig_u6_k3_raw = bt_u6.precompute_signals(_gate(raw_strats, masks_u6_k3), s_unh, start_5y_ms, common_end_ms)
    sig_u6_k3_adx = bt_u6.precompute_signals(_gate(adx_strats, masks_u6_k3), s_unh, start_5y_ms, common_end_ms)
    sig_u6_k2_adx = bt_u6.precompute_signals(_gate(adx_strats, masks_u6_k2), s_unh, start_5y_ms, common_end_ms)
    sig_u8_k3_raw = bt_u8.precompute_signals(_gate(raw_strats, masks_u8_k3), s_unh, start_5y_ms, common_end_ms)
    sig_u8_k3_adx = bt_u8.precompute_signals(_gate(adx_strats, masks_u8_k3), s_unh, start_5y_ms, common_end_ms)
    sig_u8_k2_raw = bt_u8.precompute_signals(_gate(raw_strats, masks_u8_k2), s_unh, start_5y_ms, common_end_ms)
    sig_u8_k2_adx = bt_u8.precompute_signals(_gate(adx_strats, masks_u8_k2), s_unh, start_5y_ms, common_end_ms)

    def _split_for(ds: Dict[str, pd.DataFrame], s_ms: int, e_ms: int) -> Tuple[int, int, int]:
        sub = {k: v[(v["open_time_ms"] >= s_ms) & (v["open_time_ms"] <= e_ms)] for k, v in ds.items()}
        return compute_walk_forward_split(sub, train_ratio=0.70)

    sp_u3 = _split_for(ds_u3, start_5y_ms, common_end_ms)
    sp_u6 = _split_for(ds_u6, start_5y_ms, common_end_ms)
    sp_u8 = _split_for(ds_u8, start_5y_ms, common_end_ms)

    def _run_with_wf(
        bt: LabFastBacktester,
        sig_map: Dict[int, List[Signal]],
        sp: Tuple[int, int, int],
        label: str,
        st: Settings,
        *,
        use_rrm: bool = False,
        floor_usd: float = 80.0,
        sym_l: int = 0,
        sym_h: int = 0,
        ev_ms: Sequence[int] = (),
        pre_m: int = 0,
        post_m: int = 0,
        cancel_p: bool = False,
    ) -> Tuple[Dict[str, Any], BacktestMetrics]:
        m_full = bt.run(
            label=label, sig_map=sig_map, settings=st, start_ms=start_5y_ms, end_ms=common_end_ms,
            use_research_rm=use_rrm, sym_max_consec_losses=sym_l, sym_cooldown_hours=sym_h,
            blackout_events_ms=ev_ms, pre_mins=pre_m, post_mins=post_m, cancel_pending_on_blackout=cancel_p,
        )
        m_is = bt.run(
            label=label, sig_map=sig_map, settings=st, start_ms=sp[0], end_ms=sp[1], window_name="IS",
            use_research_rm=use_rrm, sym_max_consec_losses=sym_l, sym_cooldown_hours=sym_h,
            blackout_events_ms=ev_ms, pre_mins=pre_m, post_mins=post_m, cancel_pending_on_blackout=cancel_p,
        )
        m_oos = bt.run(
            label=label, sig_map=sig_map, settings=st, start_ms=sp[1], end_ms=sp[2], window_name="OOS",
            use_research_rm=use_rrm, sym_max_consec_losses=sym_l, sym_cooldown_hours=sym_h,
            blackout_events_ms=ev_ms, pre_mins=pre_m, post_mins=post_m, cancel_pending_on_blackout=cancel_p,
        )
        return summarize_metrics(m_full, 5.0, floor_usd=floor_usd, is_m=m_is, oos_m=m_oos), m_full

    # =========================================================================
    # PART A: Per-Symbol Cooldown vs Portfolio Cooldown
    # =========================================================================
    console.print("\n[bold cyan]=== PART A: Per-Symbol Cooldown vs Portfolio Cooldown (5Y fapi, $100, Risk 1.0%) ===[/bold cyan]")
    cd_specs = [
        ("A0_Raw", False, 120, 0, 0),
        ("A1_DonchADX22", True, 120, 0, 0),
        ("A2_M5a_PortCD24h", True, 1440, 0, 0),
        ("A3_Sym2L_24h", True, 120, 2, 24),
        ("A4_Sym2L_48h", True, 120, 2, 48),
        ("A5_Sym2L_72h", True, 120, 2, 72),
        ("A6_Sym3L_48h", True, 120, 3, 48),
        ("A7_Sym2L48h_Port12h", True, 720, 2, 48),
    ]
    part_a_setups = [
        ("U6_K3", bt_u6, sp_u6, sig_u6_k3_raw, sig_u6_k3_adx),
        ("U8_NoADA_K3", bt_u8, sp_u8, sig_u8_k3_raw, sig_u8_k3_adx),
        ("U8_NoADA_K2", bt_u8, sp_u8, sig_u8_k2_raw, sig_u8_k2_adx),
    ]
    part_a_rows: List[Dict[str, Any]] = []
    cd_lookup_by_id: Dict[str, Tuple[int, int, int]] = {}
    for setup_name, bt, sp, sig_raw, sig_adx in part_a_setups:
        for cid, use_adx, port_m, sym_l, sym_h in cd_specs:
            cd_lookup_by_id[cid] = (port_m, sym_l, sym_h)
            st = s_unh.model_copy(update={"cooldown_minutes": port_m})
            res, _ = _run_with_wf(bt, sig_adx if use_adx else sig_raw, sp, f"{setup_name}_{cid}", st, sym_l=sym_l, sym_h=sym_h)
            res["setup"] = setup_name
            res["variant"] = cid
            part_a_rows.append(res)

    ta = Table(title="EXP-011 Part A: Per-Symbol Cooldown vs Portfolio Cooldown (5Y fapi Unhalted)")
    for col in ("Setup", "Variant", "Tr", "Net($)", "PF", "DD%", "LStr", "IS/OOS PF", "Surv$80?"):
        ta.add_column(col, justify="left" if col in ("Setup", "Variant") else "right")
    for r in part_a_rows:
        ta.add_row(
            r["setup"], r["variant"], str(r["trades"]), f"{r['net_pnl_usd']:+.2f}",
            f"{r['profit_factor']:.2f}", f"{r['max_dd_pct']:.1f}%", str(r["losing_streak"]),
            f"{r['is_pf']:.2f}/{r['oos_pf']:.2f}", "NO" if r["floor_hit"] else "YES",
        )
    console.print(ta)

    # Select best cooldown transparently across U6_K3 & U8_NoADA_K3 (avg Net/DD ratio, both survive $80)
    by_var: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
    for r in part_a_rows:
        by_var[r["variant"]][r["setup"]] = r
    candidates_cd = []
    for cid in [x[0] for x in cd_specs if x[0] not in ("A0_Raw", "A1_DonchADX22")]:
        r6 = by_var[cid]["U6_K3"]
        r8 = by_var[cid]["U8_NoADA_K3"]
        if not r6["floor_hit"] and not r8["floor_hit"]:
            score = 0.5 * ((r6["net_pnl_usd"] / max(r6["max_dd_pct"], 1.0)) + (r8["net_pnl_usd"] / max(r8["max_dd_pct"], 1.0)))
            candidates_cd.append((score, cid))
    candidates_cd.sort(reverse=True)
    best_cd_id = candidates_cd[0][1] if candidates_cd else "A2_M5a_PortCD24h"
    best_port_m, best_sym_l, best_sym_h = cd_lookup_by_id[best_cd_id]
    console.print(f"[bold yellow]Selected best cross-basket cooldown (avg Net/DD across U6_K3 & U8_NoADA_K3): {best_cd_id} (score={candidates_cd[0][0]:.2f})[/bold yellow]")

    # =========================================================================
    # PART B: Official Macro Calendar Blackout (FOMC / CPI / NFP)
    # =========================================================================
    console.print("\n[bold cyan]=== PART B: Official 2022-2026 US Macro Blackout Attribution & Policies ===[/bold cyan]")
    attr_targets = [
        ("V0_Base3", bt_u3.run(label="attr_v0", sig_map=sig_u3_raw, settings=s_unh, start_ms=start_5y_ms, end_ms=common_end_ms)),
        ("U6_K3_DonchADX22", bt_u6.run(label="attr_u6", sig_map=sig_u6_k3_adx, settings=s_unh, start_ms=start_5y_ms, end_ms=common_end_ms)),
        ("U8_NoADA_K3_DonchADX22", bt_u8.run(label="attr_u8", sig_map=sig_u8_k3_adx, settings=s_unh, start_ms=start_5y_ms, end_ms=common_end_ms)),
    ]
    attribution_map: Dict[str, Any] = {}
    t_attr = Table(title="EXP-011 Part B1: 5Y Trades Opened Within +-2h of Official FOMC / CPI / NFP")
    for col in ("Setup", "Window", "Trades", "Win%", "PF", "Net($)", "Avg($)"):
        t_attr.add_column(col, justify="left" if col in ("Setup", "Window") else "right")
    for name, metrics in attr_targets:
        att = news_attribution(metrics.trades, ev_by_type)
        attribution_map[name] = att
        for wk in ("FOMC", "CPI", "NFP", "NON_NEWS"):
            a = att[wk]
            t_attr.add_row(name, wk, str(a["trades"]), f"{a['win_rate_pct']:.1f}%", f"{a['pf']:.2f}", f"{a['net_pnl_usd']:+.2f}", f"{a['avg_pnl_usd']:+.3f}")
    console.print(t_attr)

    blackout_policies = [
        ("B0_No_Blackout", (), 0, 0, False),
        ("B1_All_60_60_Cancel", ev_all_ms, 60, 60, True),
        ("B2_All_60_60_EntryOnly", ev_all_ms, 60, 60, False),
        ("B3_All_120_120_Cancel", ev_all_ms, 120, 120, True),
        ("B4_FOMC_120_180_Cancel", ev_by_type["FOMC"], 120, 180, True),
    ]
    part_b_setups = [
        ("V0_Base3", bt_u3, sp_u3, sig_u3_raw, 120, 0, 0),
        ("U6_K3_A1", bt_u6, sp_u6, sig_u6_k3_adx, 120, 0, 0),
        (f"U6_K3_{best_cd_id}", bt_u6, sp_u6, sig_u6_k3_adx, best_port_m, best_sym_l, best_sym_h),
        ("U8_K3_A1", bt_u8, sp_u8, sig_u8_k3_adx, 120, 0, 0),
        (f"U8_K3_{best_cd_id}", bt_u8, sp_u8, sig_u8_k3_adx, best_port_m, best_sym_l, best_sym_h),
    ]
    part_b_rows: List[Dict[str, Any]] = []
    for s_name, bt, sp, smap, port_m, sym_l, sym_h in part_b_setups:
        st = s_unh.model_copy(update={"cooldown_minutes": port_m})
        for pid, evs, pre_m, post_m, cancel_p in blackout_policies:
            res, _ = _run_with_wf(
                bt, smap, sp, f"{s_name}_{pid}", st,
                sym_l=sym_l, sym_h=sym_h, ev_ms=evs, pre_m=pre_m, post_m=post_m, cancel_p=cancel_p,
            )
            res["setup"] = s_name
            res["policy"] = pid
            part_b_rows.append(res)

    tb = Table(title="EXP-011 Part B2: Macro Calendar Blackout Policies (5Y fapi Unhalted, $100, Risk 1.0%)")
    for col in ("Setup", "Policy", "Tr", "Skip", "Net($)", "PF", "DD%", "LStr", "IS/OOS PF", "Surv$80?"):
        tb.add_column(col, justify="left" if col in ("Setup", "Policy") else "right")
    for r in part_b_rows:
        tb.add_row(
            r["setup"], r["policy"], str(r["trades"]), str(r["signals_skipped_unfilled"]),
            f"{r['net_pnl_usd']:+.2f}", f"{r['profit_factor']:.2f}", f"{r['max_dd_pct']:.1f}%",
            str(r["losing_streak"]), f"{r['is_pf']:.2f}/{r['oos_pf']:.2f}", "NO" if r["floor_hit"] else "YES",
        )
    console.print(tb)

    # =========================================================================
    # PART C: Finalist Year-by-Year & Stage 1 Risk 1.5% / 2.0% Stress Test
    # =========================================================================
    console.print("\n[bold cyan]=== PART C: Finalist Trailing Horizons & Stage 1 Risk 1.0% / 1.5% / 2.0% Stress ===[/bold cyan]")
    finalists = [
        ("V0_Base3_Live", bt_u3, sig_u3_raw, 120, 0, 0),
        ("U6_K3_M5a", bt_u6, sig_u6_k3_adx, 1440, 0, 0),
        (f"U6_K3_{best_cd_id}", bt_u6, sig_u6_k3_adx, best_port_m, best_sym_l, best_sym_h),
        (f"U6_K2_{best_cd_id}", bt_u6, sig_u6_k2_adx, best_port_m, best_sym_l, best_sym_h),
        ("U8_NoADA_K3_M5a", bt_u8, sig_u8_k3_adx, 1440, 0, 0),
        (f"U8_NoADA_K3_{best_cd_id}", bt_u8, sig_u8_k3_adx, best_port_m, best_sym_l, best_sym_h),
        (f"U8_NoADA_K2_{best_cd_id}", bt_u8, sig_u8_k2_adx, best_port_m, best_sym_l, best_sym_h),
    ]
    # De-duplicate if best_cd_id == A2_M5a_PortCD24h
    seen_f = set()
    uniq_finalists = []
    for f in finalists:
        if f[0] not in seen_f:
            seen_f.add(f[0])
            uniq_finalists.append(f)

    risk_tiers = [
        ("R1.0_Flr80", 0.010, 80.0, 0.030, False),
        ("R1.5_Flr70", 0.015, 70.0, 0.045, False),
        ("R2.0_Flr65", 0.020, 65.0, 0.060, True),
    ]

    part_c_r1_horizons: List[Dict[str, Any]] = []
    part_c_risk_stress: List[Dict[str, Any]] = []

    for fname, bt, smap, port_m, sym_l, sym_h in uniq_finalists:
        # 1) Risk 1.0% trailing 1Y..5Y (Floored $80) + calendar 2022..2026
        st_r1 = make_research_settings(capital=100.0, risk_pct=0.01, floor_usd=80.0, daily_loss_limit_pct=0.03)
        st_r1 = st_r1.model_copy(update={"cooldown_minutes": port_m})
        trailing: Dict[str, Any] = {}
        for y in (1, 2, 3, 4, 5):
            ys = common_end_ms - 365 * y * 86_400_000
            m = bt.run(label=f"{fname}_{y}Y", sig_map=smap, settings=st_r1, start_ms=ys, end_ms=common_end_ms, sym_max_consec_losses=sym_l, sym_cooldown_hours=sym_h)
            trailing[f"{y}Y"] = summarize_metrics(m, float(y), floor_usd=80.0)
        cal_r1: Dict[str, Any] = {}
        for yr in (2022, 2023, 2024, 2025, 2026):
            ys = int(datetime(yr, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
            ye = min(int(datetime(yr + 1, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000) - 1, common_end_ms)
            m = bt.run(label=f"{fname}_{yr}", sig_map=smap, settings=st_r1, start_ms=ys, end_ms=ye, sym_max_consec_losses=sym_l, sym_cooldown_hours=sym_h)
            cal_r1[str(yr)] = summarize_metrics(m, max(0.01, (ye - ys) / (365.0 * 86_400_000)), floor_usd=80.0)
        part_c_r1_horizons.append({
            "finalist": fname,
            "trailing": trailing,
            "calendar_years": cal_r1,
            "pos_years_count": sum(1 for v in cal_r1.values() if v["net_pnl_usd"] > 0),
        })

        # 2) Risk 1.0% / 1.5% / 2.0% stress (5Y Floored + 5Y Unhalted + 2022..2026 standalone)
        for r_lbl, r_pct, flr, d_lim, use_rrm in risk_tiers:
            st_flr = make_research_settings(capital=100.0, risk_pct=r_pct, floor_usd=flr, daily_loss_limit_pct=d_lim).model_copy(update={"cooldown_minutes": port_m})
            st_un = make_research_settings(capital=100.0, risk_pct=r_pct, floor_usd=0.0, daily_loss_limit_pct=d_lim).model_copy(update={"cooldown_minutes": port_m})
            mf = bt.run(label=f"{fname}_{r_lbl}_5Y_Flr", sig_map=smap, settings=st_flr, start_ms=start_5y_ms, end_ms=common_end_ms, use_research_rm=use_rrm, sym_max_consec_losses=sym_l, sym_cooldown_hours=sym_h)
            mu = bt.run(label=f"{fname}_{r_lbl}_5Y_Unh", sig_map=smap, settings=st_un, start_ms=start_5y_ms, end_ms=common_end_ms, use_research_rm=use_rrm, sym_max_consec_losses=sym_l, sym_cooldown_hours=sym_h)
            # Also check 1Y..5Y floored survival
            tr_hits = {}
            for y in (1, 2, 3, 4, 5):
                ys = common_end_ms - 365 * y * 86_400_000
                my = bt.run(label=f"{fname}_{r_lbl}_{y}Y", sig_map=smap, settings=st_flr, start_ms=ys, end_ms=common_end_ms, use_research_rm=use_rrm, sym_max_consec_losses=sym_l, sym_cooldown_hours=sym_h)
                tr_hits[f"{y}Y"] = {"net": my.net_pnl_usd, "dd": my.max_drawdown_pct, "hit": my.end_equity <= flr}
            cy_res = {}
            for yr in (2022, 2023, 2024, 2025, 2026):
                ys = int(datetime(yr, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
                ye = min(int(datetime(yr + 1, 1, 1, 0, 0, tzinfo=timezone.utc).timestamp() * 1000) - 1, common_end_ms)
                my = bt.run(label=f"{fname}_{r_lbl}_{yr}", sig_map=smap, settings=st_flr, start_ms=ys, end_ms=ye, use_research_rm=use_rrm, sym_max_consec_losses=sym_l, sym_cooldown_hours=sym_h)
                cy_res[str(yr)] = {"net": my.net_pnl_usd, "dd": my.max_drawdown_pct, "hit": my.end_equity <= flr}
            part_c_risk_stress.append({
                "finalist": fname,
                "risk_tier": r_lbl,
                "risk_pct": r_pct,
                "floor_usd": flr,
                "five_y_floored": summarize_metrics(mf, 5.0, floor_usd=flr),
                "five_y_unhalted": summarize_metrics(mu, 5.0, floor_usd=flr),
                "trailing_floored": tr_hits,
                "calendar_years": cy_res,
            })

    tc1 = Table(title="EXP-011 Part C1: Finalists Trailing 1Y->5Y & Calendar Years (Risk 1.0%, Floor $80)")
    for col in ("Finalist", "1Y($)", "2Y($)", "3Y($)", "4Y($)", "5Y($)", "5Y DD%", "LStr", "2022", "2023", "2024", "2025", "2026", "+Y"):
        tc1.add_column(col, justify="left" if col == "Finalist" else "right")
    for e in part_c_r1_horizons:
        tr, cy = e["trailing"], e["calendar_years"]
        def _fmt(v: Dict[str, Any]) -> str:
            return f"{v['net_pnl_usd']:+.1f}" + ("*" if v["floor_hit"] else "")
        tc1.add_row(
            e["finalist"], _fmt(tr["1Y"]), _fmt(tr["2Y"]), _fmt(tr["3Y"]), _fmt(tr["4Y"]), _fmt(tr["5Y"]),
            f"{tr['5Y']['max_dd_pct']:.1f}%", str(tr["5Y"]["losing_streak"]),
            _fmt(cy["2022"]), _fmt(cy["2023"]), _fmt(cy["2024"]), _fmt(cy["2025"]), _fmt(cy["2026"]), f"{e['pos_years_count']}/5",
        )
    console.print(tc1)

    tc2 = Table(title="EXP-011 Part C2: Stage 1 Risk 1.0% / 1.5% / 2.0% Stress (5Y fapi, * = hit floor)")
    for col in ("Finalist", "Tier", "5Y Unh($)", "Unh PF", "Unh DD%", "5Y Flr($)", "Hit?", "1Y/3Y/5Y Hit", "2022", "2023", "2024", "2025", "2026"):
        tc2.add_column(col, justify="left" if col in ("Finalist", "Tier") else "right")
    for e in part_c_risk_stress:
        fu, ff, th, cy = e["five_y_unhalted"], e["five_y_floored"], e["trailing_floored"], e["calendar_years"]
        hits_str = f"{'Y' if th['1Y']['hit'] else 'N'}/{'Y' if th['3Y']['hit'] else 'N'}/{'Y' if th['5Y']['hit'] else 'N'}"
        tc2.add_row(
            e["finalist"], e["risk_tier"], f"{fu['net_pnl_usd']:+.1f}", f"{fu['profit_factor']:.2f}",
            f"{fu['max_dd_pct']:.1f}%", f"{ff['net_pnl_usd']:+.1f}", "YES" if ff["end_equity"] <= e["floor_usd"] else "NO",
            hits_str, f"{cy['2022']['net']:+.1f}", f"{cy['2023']['net']:+.1f}", f"{cy['2024']['net']:+.1f}",
            f"{cy['2025']['net']:+.1f}", f"{cy['2026']['net']:+.1f}",
        )
    console.print(tc2)

    # Persist both full output (gitignored) and compact Git-tracked summary
    payload: Dict[str, Any] = {
        "experiment": "EXP-011",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_sec": round(time.time() - t0, 1),
        "common_start_5y_utc": datetime.fromtimestamp(start_5y_ms / 1000.0, tz=timezone.utc).isoformat(),
        "common_end_utc": datetime.fromtimestamp(common_end_ms / 1000.0, tz=timezone.utc).isoformat(),
        "macro_calendar_counts": cal["counts"]["totals"],
        "universes": {"U3": U3, "U6": U6, "U8_NoADA": U8_NO_ADA},
        "equivalence_self_test": [eq_v0, eq_v6],
        "selected_best_cooldown": {
            "variant_id": best_cd_id,
            "portfolio_cooldown_minutes": best_port_m,
            "sym_max_consec_losses": best_sym_l,
            "sym_cooldown_hours": best_sym_h,
            "ranking": [{"variant": cid, "avg_net_over_dd": round(sc, 3)} for sc, cid in candidates_cd],
        },
        "part_a_cooldown_study": part_a_rows,
        "part_b_macro_blackout": {
            "attribution_pm2h": attribution_map,
            "policies": part_b_rows,
        },
        "part_c_finalists": {
            "risk_1pct_horizons": part_c_r1_horizons,
            "risk_tier_stress": part_c_risk_stress,
        },
    }
    raw_out = REPO_ROOT / "lab" / "output" / "exp011_symbol_cooldown_macro_blackout.json"
    raw_out.parent.mkdir(parents=True, exist_ok=True)
    raw_out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    git_out = REPO_ROOT / "lab" / "results" / "exp011_summary.json"
    git_out.parent.mkdir(parents=True, exist_ok=True)
    git_out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    console.print(f"\n[bold green]Saved raw:[/bold green] {raw_out}")
    console.print(f"[bold green]Saved Git summary:[/bold green] {git_out} (elapsed {time.time() - t0:.1f}s)")


if __name__ == "__main__":
    main()
