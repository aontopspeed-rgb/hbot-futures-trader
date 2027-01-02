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
from lab.multi_year_cli import (
    GatedStrategyWrapper,
    ResearchRiskManager,
    build_topk_and_macro_masks,
    longest_losing_streak,
    make_research_settings,
    per_symbol_stats,
    winning_months,
)

U6 = ["ETH", "SOL", "BNB", "AVAX", "ADA", "LINK"]
U8_NO_ADA = ["ETH", "SOL", "BNB", "AVAX", "LINK", "DOGE", "XRP", "DOT"]
U9_PLUS_BTC = U8_NO_ADA + ["BTC"]
ALL_SYMBOLS = sorted(set(U6 + U8_NO_ADA + ["BTC"]))

HOUR_MS = 3_600_000


@dataclass
class _FastBar:
    high: float
    low: float
    close: float
    atr14: float


@dataclass
class MultiSlotResult:
    metrics: BacktestMetrics
    max_dd_mtm_pct: float
    overlap2_bars: int
    overlap2_pct: float
    same_side2_bars: int
    same_side2_pct: float
    same_day_double_sl: int
    same_bar_double_sl: int
    risk_rejects: int
    margin_rejects: int
    floor_hit: bool
    floor_net_usd: float


class MultiSlotFastBacktester:
    """
    Zero-lookahead multi-slot mirror of production WalkForwardBacktester for 1h CTA:
      - Exact 1-slot parity verified against WalkForwardBacktester on startup.
      - Enforces at most 1 open/pending position per symbol (Binance One-Way Mode).
      - Supports FREE, RUNNER_UNLOCK (add slot 2 only after TP1 BE), and OPPOSITE_OR_BE.
      - Enforces total portfolio margin cap (default 70% of realized equity).
      - Tracks both realized equity MaxDD and mark-to-market (bar-close unrealized) MaxDD.
    """

    def __init__(self, datasets: Dict[str, pd.DataFrame], meta_map: Dict[str, AssetMeta]):
        self.datasets = datasets
        self.sym_order: List[str] = list(datasets.keys())
        self.meta_map = meta_map
        self.bar_lookup: Dict[str, Dict[int, _FastBar]] = {}
        self.day_keys: Dict[int, str] = {}

        all_ts_set = set()
        for sym, df in datasets.items():
            opens = df["open_time_ms"].astype("int64").tolist()
            highs = df["high"].astype("float64").tolist()
            lows = df["low"].astype("float64").tolist()
            closes = df["close"].astype("float64").tolist()
            atrs = (
                df["atr14"].fillna(0.0).astype("float64").tolist()
                if "atr14" in df.columns
                else [0.0] * len(opens)
            )
            self.bar_lookup[sym] = {
                ts: _FastBar(h, lo, c, a) for ts, h, lo, c, a in zip(opens, highs, lows, closes, atrs)
            }
            all_ts_set.update(opens)

        self.all_ts_sorted = sorted(all_ts_set)
        for ts in self.all_ts_sorted:
            self.day_keys[ts] = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")

    def precompute_signals(
        self,
        symbols: Sequence[str],
        strategies: Sequence[BaseStrategy],
        settings_for_sig: Settings,
        start_ms: int,
        end_ms: int,
    ) -> Dict[int, List[Signal]]:
        """Precompute candidate signals ordered by symbol insertion order then strategy order."""
        regimes_by_sym: Dict[str, Dict[int, Tuple[int, Regime]]] = {}
        for sym in symbols:
            df = self.datasets[sym]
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
            for sym in symbols:
                info = regimes_by_sym[sym].get(ts)
                if info is None:
                    continue
                row_idx, reg = info
                df = self.datasets[sym]
                for strat in strategies:
                    if reg not in strat.allowed_regimes:
                        continue
                    sig = strat.generate_signal(df, row_idx, sym, reg, settings_for_sig)
                    if sig is not None:
                        cands.append(sig)
            if cands:
                sig_map[ts] = cands
        return sig_map

    def run(
        self,
        *,
        label: str,
        sig_map: Dict[int, List[Signal]],
        settings: Settings,
        start_ms: int,
        end_ms: int,
        window_name: str = "FULL",
        max_open_positions: int = 1,
        slot2_mode: str = "FREE",
        max_total_margin_pct: float = 0.70,
        use_research_rm: bool = True,
    ) -> MultiSlotResult:
        risk = ResearchRiskManager(settings) if use_research_rm else RiskManager(settings)
        maker_fee, taker_fee, slip_bps = settings.effective_fee_profile()
        slip = slip_bps / 10_000.0
        funding_bars_per_8h = 8.0
        runner_trail_atr_mult = settings.runner_trail_atr_mult
        be_buf = settings.be_fee_buffer_pct
        funding_rate = settings.funding_rate_8h
        lev_default = settings.leverage

        equity = settings.initial_capital
        peak_eq_real = equity
        max_dd_real = 0.0
        peak_eq_mtm = equity
        max_dd_mtm = 0.0

        day_key: Optional[str] = None
        day_start_equity = equity
        daily_pnl = 0.0
        consec_losses = 0
        cooldown_until_ms = 0

        open_positions: Dict[str, _SimPosition] = {}
        pending_orders: Dict[str, _PendingMaker] = {}
        pending_margins: Dict[str, float] = {}

        trades: List[Dict[str, Any]] = []
        signals_generated = 0
        signals_skipped_unfilled = 0
        maker_signals = 0
        maker_filled = 0
        risk_rejects = 0
        margin_rejects = 0
        overlap2_bars = 0
        same_side2_bars = 0
        sl_by_day: Dict[str, int] = defaultdict(int)
        sl_by_bar: Dict[int, int] = defaultdict(int)
        floor_hit = False
        floor_net_usd = 0.0

        lo_i = bisect.bisect_left(self.all_ts_sorted, start_ms)
        hi_i = bisect.bisect_right(self.all_ts_sorted, end_ms)
        timeline = self.all_ts_sorted[lo_i:hi_i]

        def _used_margin(exclude_pending: Optional[str] = None) -> float:
            m_open = sum(
                (p.qty_remaining * p.entry_price) / max(min(lev_default, self.meta_map[p.symbol].max_leverage), 1)
                for p in open_positions.values()
                if p.symbol in self.meta_map
            )
            m_pend = sum(
                v for k, v in pending_margins.items() if k != exclude_pending
            )
            return m_open + m_pend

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

        def _open_pos(
            sig: Signal,
            cur_eq: float,
            step_i: int,
            ts_ms: int,
            is_maker: bool,
            exclude_pending: Optional[str] = None,
        ) -> Optional[_SimPosition]:
            nonlocal risk_rejects, margin_rejects
            meta = self.meta_map.get(sig.symbol)
            if meta is None:
                return None
            plan, _status = risk.compute_position_size(sig, cur_eq, meta, risk_mult=1.0)
            if plan is None:
                risk_rejects += 1
                return None
            if max_open_positions > 1 and (_used_margin(exclude_pending=exclude_pending) + plan.margin_usd) > cur_eq * max_total_margin_pct:
                risk_rejects += 1
                margin_rejects += 1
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

        def _record_closed(trade: Dict[str, Any], ts_ms: int, day_k: str) -> None:
            nonlocal equity, daily_pnl, consec_losses, cooldown_until_ms, floor_hit, floor_net_usd
            net = float(trade["net_pnl"])
            equity += net
            daily_pnl += net
            trade["pnl_pct_equity"] = net / max(equity - net, 1.0)
            trades.append(trade)
            if trade["exit_reason"] == "SL":
                sl_by_day[day_k] += 1
                sl_by_bar[ts_ms] += 1
            if net <= 0:
                consec_losses += 1
                if consec_losses >= settings.max_consec_losses:
                    cooldown_until_ms = ts_ms + settings.cooldown_minutes * 60_000
            else:
                consec_losses = 0
            if not floor_hit and settings.equity_floor_usd > 0 and equity <= settings.equity_floor_usd:
                floor_hit = True
                floor_net_usd = round(equity - settings.initial_capital, 2)

        def _slot2_allowed(cand: Signal) -> bool:
            if slot2_mode == "FREE":
                return True
            all_be = (len(pending_orders) == 0) and all(p.tp1_hit for p in open_positions.values())
            if slot2_mode == "RUNNER_UNLOCK":
                return all_be
            if slot2_mode == "OPPOSITE_OR_BE":
                if all_be:
                    return True
                blocking_sides = {p.side for p in open_positions.values() if not p.tp1_hit}
                blocking_sides.update(po.signal.side for po in pending_orders.values())
                return bool(blocking_sides) and all(cand.side != bs for bs in blocking_sides)
            raise ValueError(f"Unknown slot2_mode: {slot2_mode}")

        for step, ts_ms in enumerate(timeline):
            cur_day = self.day_keys[ts_ms]
            if cur_day != day_key:
                day_key = cur_day
                day_start_equity = equity
                daily_pnl = 0.0

            # 1) Manage pending Maker Limit orders
            for sym in list(pending_orders.keys()):
                if sym in open_positions:
                    pending_orders.pop(sym, None)
                    pending_margins.pop(sym, None)
                    continue
                if len(open_positions) >= max_open_positions:
                    continue
                pend = pending_orders[sym]
                bar = self.bar_lookup[sym].get(ts_ms)
                if bar is None:
                    continue
                sig = pend.signal
                filled = (
                    (sig.side == Side.LONG and bar.low <= sig.entry_price)
                    or (sig.side == Side.SHORT and bar.high >= sig.entry_price)
                )
                if filled:
                    new_pos = _open_pos(sig, equity, step, ts_ms, is_maker=True, exclude_pending=sym)
                    if new_pos is not None:
                        open_positions[sym] = new_pos
                        maker_filled += 1
                    pending_orders.pop(sym, None)
                    pending_margins.pop(sym, None)
                elif ts_ms >= pend.expires_at_ms:
                    signals_skipped_unfilled += 1
                    pending_orders.pop(sym, None)
                    pending_margins.pop(sym, None)

            # 2) Manage open positions (conservative SL-first)
            to_close: List[str] = []
            for sym, pos in open_positions.items():
                bar = self.bar_lookup[sym].get(ts_ms)
                if bar is None:
                    continue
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
                    _record_closed(closed_trade, ts_ms, cur_day)
                    to_close.append(sym)
            for sym in to_close:
                open_positions.pop(sym, None)

            # 3) Track realized & mark-to-market drawdown + concurrency stats
            if equity > peak_eq_real:
                peak_eq_real = equity
            dd_r = (peak_eq_real - equity) / peak_eq_real if peak_eq_real > 0 else 0.0
            if dd_r > max_dd_real:
                max_dd_real = dd_r

            unrealized = 0.0
            for sym, pos in open_positions.items():
                bar = self.bar_lookup[sym].get(ts_ms)
                if bar is not None:
                    diff = (bar.close - pos.entry_price) if pos.side == Side.LONG else (pos.entry_price - bar.close)
                    unrealized += diff * pos.qty_remaining
            mtm_eq = equity + unrealized
            if mtm_eq > peak_eq_mtm:
                peak_eq_mtm = mtm_eq
            dd_m = (peak_eq_mtm - mtm_eq) / peak_eq_mtm if peak_eq_mtm > 0 else 0.0
            if dd_m > max_dd_mtm:
                max_dd_mtm = dd_m

            if len(open_positions) >= 2:
                overlap2_bars += 1
                sides = {p.side for p in open_positions.values()}
                if len(sides) == 1:
                    same_side2_bars += 1

            # 4) Equity floor check (block new entries; cancel pending; halt once flat)
            if settings.equity_floor_usd > 0 and equity <= settings.equity_floor_usd:
                if not floor_hit:
                    floor_hit = True
                    floor_net_usd = round(equity - settings.initial_capital, 2)
                if pending_orders:
                    signals_skipped_unfilled += len(pending_orders)
                    pending_orders.clear()
                    pending_margins.clear()
                if not open_positions:
                    break
                continue

            # 5) Check free slots & portfolio circuit breakers
            free_slots = max_open_positions - len(open_positions) - len(pending_orders)
            if free_slots <= 0:
                continue
            daily_limit = -abs(day_start_equity * settings.daily_loss_limit_pct)
            if daily_pnl <= daily_limit:
                continue
            if consec_losses >= settings.max_consec_losses and ts_ms < cooldown_until_ms:
                continue

            raw_cands = sig_map.get(ts_ms)
            if not raw_cands:
                continue

            # Preserve exact max()-style tie-breaking (highest score, earliest symbol/strategy on ties)
            occupied = set(open_positions.keys()) | set(pending_orders.keys())
            ranked = sorted(
                (s for s in raw_cands if s.symbol not in occupied),
                key=lambda s: s.score,
                reverse=True,
            )
            if not ranked:
                continue

            picked_syms = set()
            for cand in ranked:
                if free_slots <= 0:
                    break
                if cand.symbol in picked_syms:
                    continue
                if (len(open_positions) + len(pending_orders)) >= 1 and not _slot2_allowed(cand):
                    continue

                if max_open_positions > 1:
                    meta = self.meta_map.get(cand.symbol)
                    if meta is None:
                        continue
                    plan_check, _st = risk.compute_position_size(cand, equity, meta, risk_mult=1.0)
                    if plan_check is None:
                        risk_rejects += 1
                        continue
                    if (_used_margin() + plan_check.margin_usd) > equity * max_total_margin_pct:
                        risk_rejects += 1
                        margin_rejects += 1
                        continue
                    est_margin = plan_check.margin_usd
                else:
                    est_margin = 0.0

                signals_generated += 1
                picked_syms.add(cand.symbol)
                if cand.entry_type == EntryType.MAKER_LIMIT:
                    maker_signals += 1
                    pending_orders[cand.symbol] = _PendingMaker(
                        signal=cand,
                        expires_at_ms=ts_ms + cand.ttl_bars * HOUR_MS,
                    )
                    if est_margin > 0.0:
                        pending_margins[cand.symbol] = est_margin
                else:
                    new_pos = _open_pos(cand, equity, step, ts_ms, is_maker=False)
                    if new_pos is not None:
                        open_positions[cand.symbol] = new_pos
                free_slots -= 1

        # Close any remaining open positions at END_OF_TEST
        for sym in list(open_positions.keys()):
            pos = open_positions.pop(sym)
            sym_bars = self.bar_lookup[sym]
            last_ts = max(t for t in timeline if t in sym_bars)
            closed_trade = _close_rem(pos, sym_bars[last_ts].close, last_ts, "END_OF_TEST", False)
            _record_closed(closed_trade, last_ts, self.day_keys[last_ts])

        n = len(trades)
        wins = [t["net_pnl"] for t in trades if t["net_pnl"] > 0]
        losses = [t["net_pnl"] for t in trades if t["net_pnl"] <= 0]
        gw = sum(wins)
        gl = abs(sum(losses))
        pf = (gw / gl) if gl > 0 else (99.0 if gw > 0 else 0.0)
        net_pnl = equity - settings.initial_capital
        tot_bars = max(len(timeline), 1)
        metrics = BacktestMetrics(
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
            max_drawdown_pct=round(100.0 * max_dd_real, 2),
            total_fee_usd=round(sum(t["fee_usd"] for t in trades), 2),
            total_funding_usd=round(sum(t["funding_usd"] for t in trades), 3),
            avg_hold_minutes=round(sum(t["hold_minutes"] for t in trades) / n, 1) if n > 0 else 0.0,
            tp1_hit_rate_pct=round(100.0 * sum(1 for t in trades if t["tp1_hit"]) / n, 1) if n > 0 else 0.0,
            maker_fill_rate_pct=round(100.0 * maker_filled / maker_signals, 1) if maker_signals > 0 else 100.0,
            signals_generated=signals_generated,
            signals_skipped_unfilled=signals_skipped_unfilled,
            trades=trades,
        )
        return MultiSlotResult(
            metrics=metrics,
            max_dd_mtm_pct=round(100.0 * max_dd_mtm, 2),
            overlap2_bars=overlap2_bars,
            overlap2_pct=round(100.0 * overlap2_bars / tot_bars, 2),
            same_side2_bars=same_side2_bars,
            same_side2_pct=round(100.0 * same_side2_bars / tot_bars, 2),
            same_day_double_sl=sum(1 for c in sl_by_day.values() if c >= 2),
            same_bar_double_sl=sum(1 for c in sl_by_bar.values() if c >= 2),
            risk_rejects=risk_rejects,
            margin_rejects=margin_rejects,
            floor_hit=floor_hit,
            floor_net_usd=floor_net_usd if floor_hit else round(net_pnl, 2),
        )


def make_m5a_settings(
    *,
    capital: float,
    risk_pct: float,
    floor_usd: float,
    max_notional_usd: float,
    daily_loss_limit_pct: float = 0.03,
    top_k_symbols: int = 0,
    macro_min_adx_1d: float = 0.0,
    macro_min_spread_1d: float = 0.0,
    macro_require_1d_slope: bool = False,
) -> Settings:
    return Settings(
        _env_file=None,
        timeframe="1h",
        exchange_venue="binance",
        binance_quote_asset="USDT",
        initial_capital=capital,
        leverage=5,
        risk_per_trade_pct=risk_pct,
        max_notional_usd=max_notional_usd,
        max_open_positions=1,
        daily_loss_limit_pct=daily_loss_limit_pct,
        max_consec_losses=3,
        cooldown_minutes=1440,
        equity_floor_usd=floor_usd,
        tp1_close_ratio=0.45,
        be_fee_buffer_pct=0.0010,
        time_stop_minutes=0,
        runner_trail_atr_mult=2.3,
        donchian_min_adx_4h=22.0,
        top_k_symbols=top_k_symbols,
        macro_min_adx_1d=macro_min_adx_1d,
        macro_min_spread_1d=macro_min_spread_1d,
        macro_require_1d_slope=macro_require_1d_slope,
    )


def verify_production_parity(
    all_ds: Dict[str, pd.DataFrame],
    meta_map: Dict[str, AssetMeta],
    start_ms: int,
    end_ms: int,
) -> Dict[str, Any]:
    ds_u8 = {s: all_ds[s] for s in U8_NO_ADA}
    prod_s = make_m5a_settings(
        capital=100.0,
        risk_pct=0.01,
        floor_usd=80.0,
        max_notional_usd=250.0,
        top_k_symbols=2,
        macro_min_adx_1d=20.0,
        macro_min_spread_1d=0.010,
        macro_require_1d_slope=True,
    )
    strats = [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]
    prod_m = WalkForwardBacktester(prod_s, meta_map).run(
        label="PARITY_PROD",
        datasets=ds_u8,
        strategies=strats,
        start_ms=start_ms,
        end_ms=end_ms,
        window_name="FULL",
        bar_minutes=60,
        runner_trail_atr_mult=2.3,
        adaptive=False,
    )

    masks = build_topk_and_macro_masks(
        ds_u8,
        top_k=2,
        min_adx_1d=20.0,
        min_abs_spread_1d=0.010,
        require_1d_slope=True,
    )
    gated = [GatedStrategyWrapper(st, allowed_masks=masks, require_1d_slope=True) for st in strats]
    fast_bt = MultiSlotFastBacktester(ds_u8, meta_map)
    sig_map = fast_bt.precompute_signals(U8_NO_ADA, gated, prod_s, start_ms, end_ms)
    fast_res = fast_bt.run(
        label="PARITY_FAST",
        sig_map=sig_map,
        settings=prod_s,
        start_ms=start_ms,
        end_ms=end_ms,
        max_open_positions=1,
        slot2_mode="FREE",
        use_research_rm=False,
    )
    fm = fast_res.metrics

    assert prod_m.trades_count == fm.trades_count, f"trades {prod_m.trades_count} != {fm.trades_count}"
    assert prod_m.end_equity == fm.end_equity, f"end_eq {prod_m.end_equity} != {fm.end_equity}"
    assert prod_m.profit_factor == fm.profit_factor, f"pf {prod_m.profit_factor} != {fm.profit_factor}"
    assert prod_m.max_drawdown_pct == fm.max_drawdown_pct, f"dd {prod_m.max_drawdown_pct} != {fm.max_drawdown_pct}"
    for i, (tp, tf) in enumerate(zip(prod_m.trades, fm.trades)):
        for k in ("symbol", "opened_at", "closed_at", "net_pnl"):
            assert tp[k] == tf[k], f"trade #{i} mismatch on {k}: {tp[k]} != {tf[k]}"

    return {
        "status": "EXACT_MATCH",
        "trades": prod_m.trades_count,
        "end_equity": prod_m.end_equity,
        "net_pnl_usd": prod_m.net_pnl_usd,
        "profit_factor": prod_m.profit_factor,
        "max_dd_pct": prod_m.max_drawdown_pct,
        "max_dd_mtm_pct": fast_res.max_dd_mtm_pct,
    }


def eval_variant(
    *,
    label: str,
    bt: MultiSlotFastBacktester,
    sig_map: Dict[int, List[Signal]],
    start_5y_ms: int,
    end_ms: int,
    capital: float,
    risk_pct: float,
    floor_usd: float,
    max_notional_usd: float,
    max_open_positions: int,
    slot2_mode: str,
    daily_loss_limit_pct: float = 0.03,
    include_annual: bool = True,
) -> Dict[str, Any]:
    s_unh = make_m5a_settings(
        capital=capital,
        risk_pct=risk_pct,
        floor_usd=0.0,
        max_notional_usd=max_notional_usd,
        daily_loss_limit_pct=daily_loss_limit_pct,
    )
    s_flr = make_m5a_settings(
        capital=capital,
        risk_pct=risk_pct,
        floor_usd=floor_usd,
        max_notional_usd=max_notional_usd,
        daily_loss_limit_pct=daily_loss_limit_pct,
    )

    res_unh = bt.run(
        label=label,
        sig_map=sig_map,
        settings=s_unh,
        start_ms=start_5y_ms,
        end_ms=end_ms,
        window_name="FULL",
        max_open_positions=max_open_positions,
        slot2_mode=slot2_mode,
    )
    res_flr = bt.run(
        label=f"{label}_FLR",
        sig_map=sig_map,
        settings=s_flr,
        start_ms=start_5y_ms,
        end_ms=end_ms,
        window_name="FULL",
        max_open_positions=max_open_positions,
        slot2_mode=slot2_mode,
    )

    is_end_ms = start_5y_ms + int((end_ms - start_5y_ms) * 0.70) - 1
    oos_start_ms = is_end_ms + 1
    res_is = bt.run(
        label=f"{label}_IS",
        sig_map=sig_map,
        settings=s_unh,
        start_ms=start_5y_ms,
        end_ms=is_end_ms,
        window_name="IN_SAMPLE",
        max_open_positions=max_open_positions,
        slot2_mode=slot2_mode,
    )
    res_oos = bt.run(
        label=f"{label}_OOS",
        sig_map=sig_map,
        settings=s_unh,
        start_ms=oos_start_ms,
        end_ms=end_ms,
        window_name="OUT_OF_SAMPLE",
        max_open_positions=max_open_positions,
        slot2_mode=slot2_mode,
    )

    m = res_unh.metrics
    win_mo, tot_mo = winning_months(m.trades)
    cagr = ((m.end_equity / m.start_equity) ** (1.0 / 5.0) - 1.0) * 100.0 if m.end_equity > 0 else -100.0

    row: Dict[str, Any] = {
        "label": label,
        "capital": capital,
        "slots": max_open_positions,
        "slot2_mode": slot2_mode,
        "risk_pct": round(risk_pct * 100.0, 2),
        "floor_usd": floor_usd,
        "trades": m.trades_count,
        "trades_per_week": round(m.trades_count / (5.0 * 52.1429), 2),
        "win_rate_pct": m.win_rate_pct,
        "end_equity": m.end_equity,
        "net_pnl_usd": m.net_pnl_usd,
        "return_pct": m.return_pct,
        "cagr_pct": round(cagr, 2),
        "profit_factor": m.profit_factor,
        "net_over_dd": round(m.return_pct / max(m.max_drawdown_pct, 0.1), 2),
        "max_dd_pct": m.max_drawdown_pct,
        "max_dd_mtm_pct": res_unh.max_dd_mtm_pct,
        "losing_streak": longest_losing_streak(m.trades),
        "fee_usd": m.total_fee_usd,
        "funding_usd": round(m.total_funding_usd, 2),
        "win_months": f"{win_mo}/{tot_mo}",
        "is_pf": res_is.metrics.profit_factor,
        "oos_pf": res_oos.metrics.profit_factor,
        "oos_net_pnl": res_oos.metrics.net_pnl_usd,
        "oos_dd_pct": res_oos.metrics.max_drawdown_pct,
        "floor_hit": res_flr.floor_hit,
        "floor_net_usd": res_flr.metrics.net_pnl_usd,
        "overlap2_pct": res_unh.overlap2_pct,
        "same_side2_pct": res_unh.same_side2_pct,
        "same_day_double_sl": res_unh.same_day_double_sl,
        "same_bar_double_sl": res_unh.same_bar_double_sl,
        "risk_rejects": res_unh.risk_rejects,
        "margin_rejects": res_unh.margin_rejects,
        "per_symbol": per_symbol_stats(m.trades),
    }

    if include_annual:
        annual: Dict[str, Any] = {}
        win_yrs = 0
        for yr in (2022, 2023, 2024, 2025, 2026):
            y_start = int(datetime(yr, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
            y_end = min(end_ms, int(datetime(yr + 1, 1, 1, tzinfo=timezone.utc).timestamp() * 1000) - 1)
            y_res = bt.run(
                label=f"{label}_{yr}",
                sig_map=sig_map,
                settings=s_unh,
                start_ms=y_start,
                end_ms=y_end,
                window_name=f"Y{yr}",
                max_open_positions=max_open_positions,
                slot2_mode=slot2_mode,
            )
            if y_res.metrics.net_pnl_usd > 0:
                win_yrs += 1
            annual[str(yr)] = {
                "trades": y_res.metrics.trades_count,
                "net_pnl_usd": y_res.metrics.net_pnl_usd,
                "pf": y_res.metrics.profit_factor,
                "max_dd_pct": y_res.metrics.max_drawdown_pct,
            }
        row["annual"] = annual
        row["winning_years"] = f"{win_yrs}/5"
    return row


def print_table(console: Console, title: str, rows: List[Dict[str, Any]], show_annual: bool = True) -> None:
    tbl = Table(title=title, show_lines=False)
    for col, just in [
        ("Variant", "left"),
        ("Tr", "right"),
        ("Net($)", "right"),
        ("Ret%", "right"),
        ("PF", "right"),
        ("DD%", "right"),
        ("MTM%", "right"),
        ("Ret/DD", "right"),
        ("LStr", "right"),
        ("IS/OOS", "right"),
        ("Flr?", "center"),
    ]:
        tbl.add_column(col, justify=just)
    if show_annual:
        for yr in ("22", "23", "24", "25", "26", "+Yr"):
            tbl.add_column(yr, justify="right")

    for r in rows:
        flr_txt = f"HIT({r['floor_net_usd']:+.1f})" if r["floor_hit"] else "OK"
        base_cells = [
            r["label"],
            str(r["trades"]),
            f"{r['net_pnl_usd']:+.2f}",
            f"{r['return_pct']:+.1f}%",
            f"{r['profit_factor']:.2f}",
            f"{r['max_dd_pct']:.1f}%",
            f"{r['max_dd_mtm_pct']:.1f}%",
            f"{r['net_over_dd']:.2f}",
            str(r["losing_streak"]),
            f"{r['is_pf']:.2f}/{r['oos_pf']:.2f}",
            flr_txt,
        ]
        if show_annual and "annual" in r:
            ann = r["annual"]
            base_cells.extend([
                f"{ann['2022']['net_pnl_usd']:+.1f}",
                f"{ann['2023']['net_pnl_usd']:+.1f}",
                f"{ann['2024']['net_pnl_usd']:+.1f}",
                f"{ann['2025']['net_pnl_usd']:+.1f}",
                f"{ann['2026']['net_pnl_usd']:+.1f}",
                r["winning_years"],
            ])
        tbl.add_row(*base_cells)
    console.print(tbl)


def print_forensics_table(console: Console, title: str, rows: List[Dict[str, Any]]) -> None:
    tbl = Table(title=title)
    for col, just in [
        ("Variant", "left"),
        ("Ov2%", "right"),
        ("SameS%", "right"),
        ("Day2SL", "right"),
        ("Bar2SL", "right"),
        ("DD_Real", "right"),
        ("DD_MTM", "right"),
        ("RiskRej", "right"),
        ("MargRej", "right"),
        ("Fee+Fund($)", "right"),
    ]:
        tbl.add_column(col, justify=just)
    for r in rows:
        tbl.add_row(
            r["label"],
            f"{r['overlap2_pct']:.1f}%",
            f"{r['same_side2_pct']:.1f}%",
            str(r["same_day_double_sl"]),
            str(r["same_bar_double_sl"]),
            f"{r['max_dd_pct']:.1f}%",
            f"{r['max_dd_mtm_pct']:.1f}%",
            str(r["risk_rejects"]),
            str(r["margin_rejects"]),
            f"{r['fee_usd'] + r['funding_usd']:.2f}",
        )
    console.print(tbl)


def main() -> None:
    t0 = time.time()
    console = Console(width=170)
    meta_map = fetch_binance_meta()
    all_ds = load_enriched_1h_datasets(
        ALL_SYMBOLS,
        source="fapi",
        days_1h=1850,
        days_4h=1950,
        allow_vision_fallback=False,
    )

    # Anchor common_end_ms on U6+U8_NO_ADA to preserve exact timestamp parity with EXP-011
    ref_syms = sorted(set(U6 + U8_NO_ADA))
    common_end_ms = min(int(all_ds[s]["open_time_ms"].iloc[-1]) for s in ref_syms)
    start_5y_ms = common_end_ms - 365 * 5 * 86_400_000
    console.print(
        f"[cyan]Window: {datetime.fromtimestamp(start_5y_ms/1000, timezone.utc).date()} "
        f"-> {datetime.fromtimestamp(common_end_ms/1000, timezone.utc).date()} (5Y fapi)[/cyan]"
    )

    # Mandatory exact parity check against production WalkForwardBacktester
    parity = verify_production_parity(all_ds, meta_map, start_5y_ms, common_end_ms)
    console.print(f"[bold green]PARITY CHECK: {parity}[/bold green]")

    bt_all = MultiSlotFastBacktester(all_ds, meta_map)
    strats = [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]
    sig_cfg = make_m5a_settings(capital=100.0, risk_pct=0.01, floor_usd=0.0, max_notional_usd=250.0)

    def _build_sig_map(symbols: List[str], top_k: int) -> Dict[int, List[Signal]]:
        sub_ds = {s: all_ds[s] for s in symbols}
        masks = build_topk_and_macro_masks(
            sub_ds,
            top_k=top_k,
            min_adx_1d=20.0,
            min_abs_spread_1d=0.010,
            require_1d_slope=True,
        )
        gated = [GatedStrategyWrapper(st, allowed_masks=masks, require_1d_slope=True) for st in strats]
        return bt_all.precompute_signals(symbols, gated, sig_cfg, start_5y_ms, common_end_ms)

    console.print("[cyan]Precomputing causal signals for U8_K2, U8_K3, U9_BTC_K2, U6_K2, U6_K3...[/cyan]")
    sig_u8_k2 = _build_sig_map(U8_NO_ADA, 2)
    sig_u8_k3 = _build_sig_map(U8_NO_ADA, 3)
    sig_u9_k2 = _build_sig_map(U9_PLUS_BTC, 2)
    sig_u6_k2 = _build_sig_map(U6, 2)
    sig_u6_k3 = _build_sig_map(U6, 3)

    # Part A: $100 Capital (U8_NoADA + M5a)
    part_a_specs = [
        ("S1_1Slot_R1.0_K2", sig_u8_k2, 0.010, 80.0, 0.03, 1, "FREE"),
        ("S1_1Slot_R1.5_K2", sig_u8_k2, 0.015, 70.0, 0.045, 1, "FREE"),
        ("S1_1Slot_R2.0_K2", sig_u8_k2, 0.020, 65.0, 0.06, 1, "FREE"),
        ("S2A_Free_R1.0_K2_F80", sig_u8_k2, 0.010, 80.0, 0.03, 2, "FREE"),
        ("S2A_Free_R1.0_K2_F65", sig_u8_k2, 0.010, 65.0, 0.06, 2, "FREE"),
        ("S2B_Split_R0.5_K2", sig_u8_k2, 0.005, 80.0, 0.03, 2, "FREE"),
        ("S2C_Mid_R0.75_K2_F80", sig_u8_k2, 0.0075, 80.0, 0.03, 2, "FREE"),
        ("S2C_Mid_R0.75_K2_F70", sig_u8_k2, 0.0075, 70.0, 0.045, 2, "FREE"),
        ("S2D_RunUnl_R1.0_K2", sig_u8_k2, 0.010, 80.0, 0.03, 2, "RUNNER_UNLOCK"),
        ("S2D_RunUnl_R1.5_K2", sig_u8_k2, 0.015, 70.0, 0.045, 2, "RUNNER_UNLOCK"),
        ("S2D_RunUnl_R2.0_K2", sig_u8_k2, 0.020, 65.0, 0.06, 2, "RUNNER_UNLOCK"),
        ("S2E_OppOrBE_R1.0_K2", sig_u8_k2, 0.010, 80.0, 0.03, 2, "OPPOSITE_OR_BE"),
        ("S2F_Free_R1.0_K3", sig_u8_k3, 0.010, 80.0, 0.03, 2, "FREE"),
        ("S2F_RunUnl_R1.0_K3", sig_u8_k3, 0.010, 80.0, 0.03, 2, "RUNNER_UNLOCK"),
    ]
    part_a: List[Dict[str, Any]] = []
    for lbl, sm, r_pct, flr, dlim, slots, mode in part_a_specs:
        part_a.append(
            eval_variant(
                label=lbl,
                bt=bt_all,
                sig_map=sm,
                start_5y_ms=start_5y_ms,
                end_ms=common_end_ms,
                capital=100.0,
                risk_pct=r_pct,
                floor_usd=flr,
                max_notional_usd=250.0,
                max_open_positions=slots,
                slot2_mode=mode,
                daily_loss_limit_pct=dlim,
            )
        )
    print_table(console, "Part A: $100 Capital (U8_NoADA + M5a, 5Y fapi 2022-2026)", part_a)

    # Part B: Stage 2 $300 Capital (U8_NoADA vs U9_NoADA+BTC)
    part_b_u8: List[Dict[str, Any]] = []
    part_b_u9: List[Dict[str, Any]] = []
    s300_specs = [
        ("1Slot_R1.0", 0.010, 240.0, 0.03, 1, "FREE"),
        ("1Slot_R1.5", 0.015, 210.0, 0.045, 1, "FREE"),
        ("1Slot_R2.0", 0.020, 210.0, 0.06, 1, "FREE"),
        ("2Slot_Free_R0.5", 0.005, 240.0, 0.03, 2, "FREE"),
        ("2Slot_Free_R0.75", 0.0075, 210.0, 0.045, 2, "FREE"),
        ("2Slot_Free_R1.0", 0.010, 240.0, 0.03, 2, "FREE"),
        ("2Slot_RunUnl_R1.0", 0.010, 240.0, 0.03, 2, "RUNNER_UNLOCK"),
        ("2Slot_RunUnl_R1.5", 0.015, 210.0, 0.045, 2, "RUNNER_UNLOCK"),
        ("2Slot_RunUnl_R2.0", 0.020, 210.0, 0.06, 2, "RUNNER_UNLOCK"),
        ("2Slot_OppOrBE_R1.0", 0.010, 240.0, 0.03, 2, "OPPOSITE_OR_BE"),
    ]
    for sfx, r_pct, flr, dlim, slots, mode in s300_specs:
        part_b_u8.append(
            eval_variant(
                label=f"300_U8K2_{sfx}",
                bt=bt_all,
                sig_map=sig_u8_k2,
                start_5y_ms=start_5y_ms,
                end_ms=common_end_ms,
                capital=300.0,
                risk_pct=r_pct,
                floor_usd=flr,
                max_notional_usd=750.0,
                max_open_positions=slots,
                slot2_mode=mode,
                daily_loss_limit_pct=dlim,
            )
        )
        part_b_u9.append(
            eval_variant(
                label=f"300_U9BTCK2_{sfx}",
                bt=bt_all,
                sig_map=sig_u9_k2,
                start_5y_ms=start_5y_ms,
                end_ms=common_end_ms,
                capital=300.0,
                risk_pct=r_pct,
                floor_usd=flr,
                max_notional_usd=750.0,
                max_open_positions=slots,
                slot2_mode=mode,
                daily_loss_limit_pct=dlim,
            )
        )
    print_table(console, "Part B1: Stage 2 $300 Capital (U8_NoADA Top-2 + M5a, 5Y fapi)", part_b_u8)
    print_table(console, "Part B2: Stage 2 $300 Capital (U9_NoADA+BTC Top-2 + M5a, 5Y fapi)", part_b_u9)

    # Part C: Cross-Universe Overfit Check (U6 Top-2 & Top-3)
    part_c: List[Dict[str, Any]] = []
    u6_specs = [
        ("U6K2_1Slot_R1.0", sig_u6_k2, 100.0, 0.010, 80.0, 250.0, 0.03, 1, "FREE"),
        ("U6K2_1Slot_R2.0", sig_u6_k2, 100.0, 0.020, 65.0, 250.0, 0.06, 1, "FREE"),
        ("U6K2_2Slot_Free_R1.0", sig_u6_k2, 100.0, 0.010, 80.0, 250.0, 0.03, 2, "FREE"),
        ("U6K2_2Slot_Split_R0.5", sig_u6_k2, 100.0, 0.005, 80.0, 250.0, 0.03, 2, "FREE"),
        ("U6K2_2Slot_RunUnl_R1.0", sig_u6_k2, 100.0, 0.010, 80.0, 250.0, 0.03, 2, "RUNNER_UNLOCK"),
        ("U6K2_2Slot_OppOrBE_R1.0", sig_u6_k2, 100.0, 0.010, 80.0, 250.0, 0.03, 2, "OPPOSITE_OR_BE"),
        ("U6K3_1Slot_R1.0", sig_u6_k3, 100.0, 0.010, 80.0, 250.0, 0.03, 1, "FREE"),
        ("U6K3_2Slot_Free_R1.0", sig_u6_k3, 100.0, 0.010, 80.0, 250.0, 0.03, 2, "FREE"),
        ("U6K3_2Slot_RunUnl_R1.0", sig_u6_k3, 100.0, 0.010, 80.0, 250.0, 0.03, 2, "RUNNER_UNLOCK"),
        ("U6K3_300_1Slot_R1.0", sig_u6_k3, 300.0, 0.010, 240.0, 750.0, 0.03, 1, "FREE"),
        ("U6K3_300_2Slot_Free_R1.0", sig_u6_k3, 300.0, 0.010, 240.0, 750.0, 0.03, 2, "FREE"),
        ("U6K3_300_2Slot_RunUnl_R1.0", sig_u6_k3, 300.0, 0.010, 240.0, 750.0, 0.03, 2, "RUNNER_UNLOCK"),
    ]
    for lbl, sm, cap, r_pct, flr, max_n, dlim, slots, mode in u6_specs:
        part_c.append(
            eval_variant(
                label=lbl,
                bt=bt_all,
                sig_map=sm,
                start_5y_ms=start_5y_ms,
                end_ms=common_end_ms,
                capital=cap,
                risk_pct=r_pct,
                floor_usd=flr,
                max_notional_usd=max_n,
                max_open_positions=slots,
                slot2_mode=mode,
                daily_loss_limit_pct=dlim,
            )
        )
    print_table(console, "Part C: Cross-Universe Check (U6 incl. ADA, 5Y fapi)", part_c)

    # Part D: Forensics for 2-slot variants across Part A + B
    forensic_rows = [r for r in (part_a + part_b_u8 + part_b_u9) if r["slots"] >= 2]
    print_forensics_table(console, "Part D: Correlation & Tail-Risk Forensics (All 2-Slot Variants)", forensic_rows)

    out_path = REPO_ROOT / "lab" / "results" / "exp014_multislot_summary.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "experiment": "EXP-014",
        "date": "2027-01-02",
        "source": "fapi",
        "window_start": datetime.fromtimestamp(start_5y_ms / 1000, timezone.utc).isoformat(),
        "window_end": datetime.fromtimestamp(common_end_ms / 1000, timezone.utc).isoformat(),
        "parity_check": parity,
        "part_a_100_u8_noada": part_a,
        "part_b1_300_u8_noada": part_b_u8,
        "part_b2_300_u9_plus_btc": part_b_u9,
        "part_c_u6_cross_check": part_c,
        "runtime_sec": round(time.time() - t0, 2),
    }
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    console.print(f"\n[bold green]Saved {out_path} in {time.time() - t0:.1f}s[/bold green]")


if __name__ == "__main__":
    main()
