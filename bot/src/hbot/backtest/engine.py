from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd

from hbot.adaptive.bandit import StrategyBanditAllocator
from hbot.adaptive.playbook import AdaptiveScaler
from hbot.config import Settings
from hbot.models import AssetMeta, BacktestMetrics, EntryType, Regime, Side, Signal
from hbot.risk import RiskManager
from hbot.strategies.base import BaseStrategy
from hbot.strategies.registry import detect_rule_regime_from_row, filter_eligible_symbols_at_rows


@dataclass
class _SimPosition:
    symbol: str
    side: Side
    strategy: str
    regime: str
    entry_type: EntryType
    entry_price: float
    qty_initial: float
    qty_remaining: float
    qty_tp1: float
    notional_usd: float
    stop_loss: float
    tp1_price: float
    tp2_price: float
    entry_bar_idx: int
    opened_ms: int
    tp1_hit: bool = False
    realized_gross: float = 0.0
    fees_usd: float = 0.0
    funding_usd: float = 0.0
    exit_weighted_sum: float = 0.0
    exit_qty_sum: float = 0.0


@dataclass
class _PendingMaker:
    signal: Signal
    expires_at_ms: int


class WalkForwardBacktester:
    """
    Honest event-driven backtester for $100 crypto perpetual futures:
      - Zero look-ahead (signals fire strictly on closed candle `idx`)
      - Conservative intra-bar resolution: Stop Loss checked BEFORE TP1/TP2
      - Post-TP1 ATR trailing stop updates at END of bar (never peeks intra-bar)
      - Venue-aware fee profile (Hyperliquid 0.015%/0.045% vs Lighter 0%/0%)
      - Partial TP 60% Maker -> SL moved to Entry +/- 0.08% -> 40% TP2/Runner -> Time Stop
      - All circuit breakers enforced (3% daily loss, 3 consec losses 2h cooldown, $80 floor)
    """

    def __init__(self, settings: Settings, meta_map: Dict[str, AssetMeta]):
        self.settings = settings
        self.meta_map = meta_map
        self.risk = RiskManager(settings)

    def run(
        self,
        *,
        label: str,
        datasets: Dict[str, pd.DataFrame],
        strategies: Sequence[BaseStrategy],
        start_ms: Optional[int] = None,
        end_ms: Optional[int] = None,
        window_name: str = "FULL",
        bar_minutes: int = 5,
        runner_trail_atr_mult: float = 0.0,
        ignore_regime_filter: bool = False,
        adaptive: bool = False,
        playbook: Optional[Any] = None,
    ) -> BacktestMetrics:
        if playbook is not None:
            self.settings = self.settings.model_copy(update={"playbook": playbook})
            self.risk = RiskManager(self.settings)

        scaler = AdaptiveScaler() if adaptive else None
        bandit = StrategyBanditAllocator() if adaptive else None
        recent_outcomes: List[bool] = []
        active_trail_mult = runner_trail_atr_mult

        maker_fee, taker_fee, slip_bps = self.settings.effective_fee_profile()
        equity = self.settings.initial_capital
        peak_equity = equity
        max_dd_pct = 0.0
        day_key: Optional[str] = None
        day_start_equity = equity
        daily_pnl = 0.0
        consec_losses = 0
        cooldown_until_ms = 0
        bar_ms = bar_minutes * 60_000
        max_hold_bars = (
            self.settings.time_stop_minutes // bar_minutes
            if self.settings.time_stop_minutes > 0
            else 0
        )
        funding_bars_per_8h = 480.0 / float(bar_minutes)
        curve_stride = max(1, 60 // bar_minutes)  # ~1 point/hour

        idx_lookup: Dict[str, Dict[int, int]] = {}
        all_ts_set = set()
        for sym, df in datasets.items():
            sub = df
            if start_ms is not None:
                sub = sub[sub["open_time_ms"] >= start_ms]
            if end_ms is not None:
                sub = sub[sub["open_time_ms"] <= end_ms]
            mapping = {int(ts): int(i) for i, ts in zip(sub.index, sub["open_time_ms"])}
            idx_lookup[sym] = mapping
            all_ts_set.update(mapping.keys())

        timeline = sorted(all_ts_set)
        pos: Optional[_SimPosition] = None
        pending: Optional[_PendingMaker] = None
        trades: List[Dict] = []
        equity_curve: List[Dict] = []
        signals_generated = 0
        signals_skipped_unfilled = 0
        maker_signals = 0
        maker_filled = 0
        pending_risk_mult = 1.0
        pending_bandit_shadows: List[Tuple[int, str, str, Side, float]] = []

        for step, ts_ms in enumerate(timeline):
            dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
            cur_day = dt.strftime("%Y-%m-%d")
            if cur_day != day_key:
                day_key = cur_day
                day_start_equity = equity
                daily_pnl = 0.0

            # 0) Resolve due Bandit shadow outcomes strictly at current ts_ms (zero look-ahead)
            if bandit is not None and pending_bandit_shadows:
                still_pending_sh: List[Tuple[int, str, str, Side, float]] = []
                for due_ts_ms, b_sym, b_strat, b_side, b_entry in pending_bandit_shadows:
                    if ts_ms >= due_ts_ms:
                        b_idx = idx_lookup.get(b_sym, {}).get(ts_ms)
                        if b_idx is not None:
                            end_c = float(datasets[b_sym].loc[b_idx, "close"])
                            sh_pnl = (
                                (end_c - b_entry) / b_entry
                                if b_side == Side.LONG
                                else (b_entry - end_c) / b_entry
                            ) * 100.0
                            bandit.record_shadow(b_strat, sh_pnl)
                        else:
                            still_pending_sh.append((due_ts_ms, b_sym, b_strat, b_side, b_entry))
                    else:
                        still_pending_sh.append((due_ts_ms, b_sym, b_strat, b_side, b_entry))
                pending_bandit_shadows = still_pending_sh

            # 1) Manage pending Maker Limit order fill or expiration
            if pending is not None and pos is None:
                sym = pending.signal.symbol
                row_idx = idx_lookup.get(sym, {}).get(ts_ms)
                if row_idx is not None:
                    bar = datasets[sym].loc[row_idx]
                    sig = pending.signal
                    low = float(bar["low"])
                    high = float(bar["high"])
                    filled = (
                        (sig.side == Side.LONG and low <= sig.entry_price)
                        or (sig.side == Side.SHORT and high >= sig.entry_price)
                    )
                    if filled:
                        pos = self._open_sim_position(
                            sig, equity, step, ts_ms, is_maker=True,
                            maker_fee=maker_fee, taker_fee=taker_fee, slip_bps=slip_bps,
                            risk_mult=pending_risk_mult,
                        )
                        if pos is not None:
                            maker_filled += 1
                        pending = None
                    elif ts_ms >= pending.expires_at_ms:
                        signals_skipped_unfilled += 1
                        pending = None

            # 2) Manage open position (conservative SL-first)
            if pos is not None:
                row_idx = idx_lookup.get(pos.symbol, {}).get(ts_ms)
                if row_idx is not None:
                    bar = datasets[pos.symbol].loc[row_idx]
                    closed_trade = self._step_position(
                        pos, bar, step, ts_ms, max_hold_bars,
                        maker_fee=maker_fee,
                        taker_fee=taker_fee,
                        slip_bps=slip_bps,
                        funding_bars_per_8h=funding_bars_per_8h,
                        runner_trail_atr_mult=active_trail_mult,
                    )
                    if closed_trade is not None:
                        net = closed_trade["net_pnl"]
                        equity += net
                        daily_pnl += net
                        closed_trade["pnl_pct_equity"] = net / max(equity - net, 1.0)
                        trades.append(closed_trade)
                        recent_outcomes.append(net > 0)
                        if len(recent_outcomes) > 12:
                            recent_outcomes.pop(0)
                        if bandit is not None:
                            bandit.record_live(closed_trade["strategy"], net)
                        if net <= 0:
                            consec_losses += 1
                            if consec_losses >= self.settings.max_consec_losses:
                                cooldown_until_ms = ts_ms + self.settings.cooldown_minutes * 60_000
                        else:
                            consec_losses = 0
                        pos = None

            if step % curve_stride == 0 or step == len(timeline) - 1:
                if equity > peak_equity:
                    peak_equity = equity
                dd = (peak_equity - equity) / peak_equity if peak_equity > 0 else 0.0
                if dd > max_dd_pct:
                    max_dd_pct = dd
                equity_curve.append({"ts": dt.strftime("%Y-%m-%d %H:%M"), "equity": round(equity, 2)})

            if equity > peak_equity:
                peak_equity = equity
            dd_now = (peak_equity - equity) / peak_equity if peak_equity > 0 else 0.0
            if dd_now > max_dd_pct:
                max_dd_pct = dd_now

            # 3) Evaluate new entries if flat & no pending limit order
            if pos is not None or pending is not None:
                continue

            if equity <= self.settings.equity_floor_usd:
                break

            daily_limit = -abs(day_start_equity * self.settings.daily_loss_limit_pct)
            if daily_pnl <= daily_limit:
                continue
            if consec_losses >= self.settings.max_consec_losses and ts_ms < cooldown_until_ms:
                continue

            rows_at_ts: Dict[str, pd.Series] = {}
            regimes_at_ts: Dict[str, Regime] = {}
            idx_at_ts: Dict[str, int] = {}
            for sym, df in datasets.items():
                row_idx = idx_lookup.get(sym, {}).get(ts_ms)
                if row_idx is None:
                    continue
                row = df.loc[row_idx]
                rows_at_ts[sym] = row
                regimes_at_ts[sym] = detect_rule_regime_from_row(row)
                idx_at_ts[sym] = row_idx

            eligible_set = set(filter_eligible_symbols_at_rows(rows_at_ts, regimes_at_ts, self.settings))
            candidates: List[Signal] = []
            for sym, df in datasets.items():
                if sym not in eligible_set:
                    continue
                row_idx = idx_at_ts[sym]
                regime = regimes_at_ts[sym]
                if regime == Regime.HIGH_RISK:
                    continue
                for strat in strategies:
                    if not ignore_regime_filter and regime not in strat.allowed_regimes:
                        continue
                    sig = strat.generate_signal(df, row_idx, sym, regime, self.settings)
                    if sig is not None:
                        if bandit is not None:
                            weight = bandit.get_weight(sig.strategy)
                            if weight <= 0.0:
                                # Demoted strategy: queue shadow outcome 12 bars ahead (zero look-ahead)
                                pending_bandit_shadows.append(
                                    (ts_ms + 12 * bar_ms, sym, sig.strategy, sig.side, sig.entry_price)
                                )
                                continue
                            sig.score *= weight
                        candidates.append(sig)

            if not candidates:
                continue

            best = max(candidates, key=lambda s: s.score)
            signals_generated += 1

            risk_mult = 1.0
            active_trail_mult = runner_trail_atr_mult
            if scaler is not None:
                best_idx = idx_lookup[best.symbol][ts_ms]
                best_row = datasets[best.symbol].loc[best_idx]
                atr_rank = float(
                    best_row.get("atr_pct_rank_4h", best_row.get("atr_pct_rank_1h", 0.5)) or 0.5
                )
                recent_wr = (sum(recent_outcomes) / len(recent_outcomes)) if len(recent_outcomes) >= 4 else None
                adj = scaler.evaluate(
                    drawdown_pct=dd_now,
                    consec_losses=consec_losses,
                    atr_pct_rank=atr_rank,
                    recent_win_rate=recent_wr,
                )
                risk_mult = adj.risk_mult
                active_trail_mult = runner_trail_atr_mult * adj.trail_mult_adj
                orig_sl_dist = abs(best.entry_price - best.stop_loss)
                orig_rr = (
                    abs(best.tp1_price - best.entry_price) / orig_sl_dist
                    if orig_sl_dist > 0
                    else 1.8
                )
                min_dist = best.entry_price * self.settings.min_sl_pct_for(best.symbol)
                max_dist = best.entry_price * self.settings.effective_max_sl_pct()
                sl_dist = max(min_dist, min(max_dist, orig_sl_dist * adj.sl_mult_adj))
                if best.side == Side.LONG:
                    best.stop_loss = best.entry_price - sl_dist
                    best.tp1_price = best.entry_price + orig_rr * sl_dist
                else:
                    best.stop_loss = best.entry_price + sl_dist
                    best.tp1_price = best.entry_price - orig_rr * sl_dist

            if best.entry_type == EntryType.MAKER_LIMIT:
                maker_signals += 1
                pending_risk_mult = risk_mult
                pending = _PendingMaker(
                    signal=best,
                    expires_at_ms=ts_ms + best.ttl_bars * bar_ms,
                )
            else:
                pos = self._open_sim_position(
                    best, equity, step, ts_ms, is_maker=False,
                    maker_fee=maker_fee, taker_fee=taker_fee, slip_bps=slip_bps,
                    risk_mult=risk_mult,
                )

        if pos is not None:
            df = datasets[pos.symbol]
            sym_map = idx_lookup.get(pos.symbol, {})
            if sym_map:
                last_ts = max(sym_map.keys())
                last_row = df.loc[sym_map[last_ts]]
            else:
                last_row = df.iloc[-1]
                last_ts = int(last_row["open_time_ms"])
            closed_trade = self._close_remaining(
                pos, float(last_row["close"]), last_ts, "END_OF_TEST",
                is_maker=False, maker_fee=maker_fee, taker_fee=taker_fee,
            )
            net = closed_trade["net_pnl"]
            equity += net
            closed_trade["pnl_pct_equity"] = net / max(equity - net, 1.0)
            trades.append(closed_trade)

        return self._summarize(
            label=label,
            window=window_name,
            venue=self.settings.exchange_venue,
            start_equity=self.settings.initial_capital,
            end_equity=equity,
            max_dd_pct=max_dd_pct,
            trades=trades,
            equity_curve=equity_curve,
            signals_generated=signals_generated,
            signals_skipped_unfilled=signals_skipped_unfilled,
            maker_signals=maker_signals,
            maker_filled=maker_filled,
        )

    def _open_sim_position(
        self,
        sig: Signal,
        equity: float,
        bar_idx: int,
        ts_ms: int,
        is_maker: bool,
        maker_fee: float,
        taker_fee: float,
        slip_bps: float,
        risk_mult: float = 1.0,
    ) -> Optional[_SimPosition]:
        meta = self.meta_map.get(sig.symbol)
        if meta is None:
            return None
        plan, _status = self.risk.compute_position_size(sig, equity, meta, risk_mult=risk_mult)
        if plan is None:
            return None

        slip = slip_bps / 10_000.0
        if is_maker:
            fill_px = sig.entry_price
            fee_rate = maker_fee
        else:
            fill_px = sig.entry_price * (1.0 + slip) if sig.side == Side.LONG else sig.entry_price * (1.0 - slip)
            fee_rate = taker_fee

        entry_fee = plan.qty_total * fill_px * fee_rate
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
            entry_bar_idx=bar_idx,
            opened_ms=ts_ms,
            fees_usd=entry_fee,
        )

    def _step_position(
        self,
        pos: _SimPosition,
        bar: pd.Series,
        step: int,
        ts_ms: int,
        max_hold_bars: int,
        maker_fee: float,
        taker_fee: float,
        slip_bps: float,
        funding_bars_per_8h: float,
        runner_trail_atr_mult: float,
    ) -> Optional[Dict]:
        high = float(bar["high"])
        low = float(bar["low"])
        close = float(bar["close"])
        atr_val = float(bar["atr14"]) if "atr14" in bar.index and not pd.isna(bar["atr14"]) else 0.0
        slip = slip_bps / 10_000.0

        pos.funding_usd += (pos.qty_remaining * close) * (self.settings.funding_rate_8h / funding_bars_per_8h)

        if pos.side == Side.LONG:
            # 1) Conservative SL check FIRST
            if low <= pos.stop_loss:
                exit_px = pos.stop_loss * (1.0 - slip)
                return self._close_remaining(
                    pos, exit_px, ts_ms, "BE_STOP" if pos.tp1_hit else "SL",
                    is_maker=False, maker_fee=maker_fee, taker_fee=taker_fee,
                )
            # 2) Partial TP1 (60% Maker) -> move SL to Breakeven + fee buffer
            if not pos.tp1_hit and high >= pos.tp1_price:
                qty = min(pos.qty_tp1, pos.qty_remaining)
                pos.realized_gross += (pos.tp1_price - pos.entry_price) * qty
                pos.fees_usd += qty * pos.tp1_price * maker_fee
                pos.exit_weighted_sum += pos.tp1_price * qty
                pos.exit_qty_sum += qty
                pos.qty_remaining = max(0.0, pos.qty_remaining - qty)
                pos.tp1_hit = True
                pos.stop_loss = pos.entry_price * (1.0 + self.settings.be_fee_buffer_pct)
                if pos.qty_remaining <= 1e-12:
                    return self._finalize_record(pos, ts_ms, "TP1_FULL")
            # 3) Runner TP2 (40% Maker)
            if pos.tp1_hit and high >= pos.tp2_price:
                return self._close_remaining(
                    pos, pos.tp2_price, ts_ms, "TP2",
                    is_maker=True, maker_fee=maker_fee, taker_fee=taker_fee,
                )
            # 4) End-of-bar ATR trailing update (zero look-ahead for next bar)
            if pos.tp1_hit and runner_trail_atr_mult > 0 and atr_val > 0:
                pos.stop_loss = max(pos.stop_loss, high - runner_trail_atr_mult * atr_val)
        else:
            if high >= pos.stop_loss:
                exit_px = pos.stop_loss * (1.0 + slip)
                return self._close_remaining(
                    pos, exit_px, ts_ms, "BE_STOP" if pos.tp1_hit else "SL",
                    is_maker=False, maker_fee=maker_fee, taker_fee=taker_fee,
                )
            if not pos.tp1_hit and low <= pos.tp1_price:
                qty = min(pos.qty_tp1, pos.qty_remaining)
                pos.realized_gross += (pos.entry_price - pos.tp1_price) * qty
                pos.fees_usd += qty * pos.tp1_price * maker_fee
                pos.exit_weighted_sum += pos.tp1_price * qty
                pos.exit_qty_sum += qty
                pos.qty_remaining = max(0.0, pos.qty_remaining - qty)
                pos.tp1_hit = True
                pos.stop_loss = pos.entry_price * (1.0 - self.settings.be_fee_buffer_pct)
                if pos.qty_remaining <= 1e-12:
                    return self._finalize_record(pos, ts_ms, "TP1_FULL")
            if pos.tp1_hit and low <= pos.tp2_price:
                return self._close_remaining(
                    pos, pos.tp2_price, ts_ms, "TP2",
                    is_maker=True, maker_fee=maker_fee, taker_fee=taker_fee,
                )
            if pos.tp1_hit and runner_trail_atr_mult > 0 and atr_val > 0:
                pos.stop_loss = min(pos.stop_loss, low + runner_trail_atr_mult * atr_val)

        if max_hold_bars > 0 and (step - pos.entry_bar_idx) >= max_hold_bars:
            exit_px = close * (1.0 - slip) if pos.side == Side.LONG else close * (1.0 + slip)
            return self._close_remaining(
                pos, exit_px, ts_ms, "TIME_STOP",
                is_maker=False, maker_fee=maker_fee, taker_fee=taker_fee,
            )

        return None

    def _close_remaining(
        self,
        pos: _SimPosition,
        exit_px: float,
        ts_ms: int,
        reason: str,
        is_maker: bool,
        maker_fee: float,
        taker_fee: float,
    ) -> Dict:
        qty = pos.qty_remaining
        if pos.side == Side.LONG:
            pos.realized_gross += (exit_px - pos.entry_price) * qty
        else:
            pos.realized_gross += (pos.entry_price - exit_px) * qty
        fee_rate = maker_fee if is_maker else taker_fee
        pos.fees_usd += qty * exit_px * fee_rate
        pos.exit_weighted_sum += exit_px * qty
        pos.exit_qty_sum += qty
        pos.qty_remaining = 0.0
        return self._finalize_record(pos, ts_ms, reason)

    def _finalize_record(self, pos: _SimPosition, ts_ms: int, reason: str) -> Dict:
        avg_exit = pos.exit_weighted_sum / max(pos.exit_qty_sum, 1e-12)
        net = pos.realized_gross - pos.fees_usd - pos.funding_usd
        hold_mins = max(0.0, (ts_ms - pos.opened_ms) / 60_000.0)
        return {
            "symbol": pos.symbol,
            "side": pos.side.value,
            "strategy": pos.strategy,
            "regime": pos.regime,
            "entry_price": round(pos.entry_price, 6),
            "avg_exit_price": round(avg_exit, 6),
            "qty": pos.qty_initial,
            "notional_usd": round(pos.notional_usd, 2),
            "gross_pnl": round(pos.realized_gross, 4),
            "fee_usd": round(pos.fees_usd, 4),
            "funding_usd": round(pos.funding_usd, 4),
            "net_pnl": round(net, 4),
            "exit_reason": reason,
            "tp1_hit": pos.tp1_hit,
            "hold_minutes": round(hold_mins, 1),
            "opened_at": datetime.fromtimestamp(pos.opened_ms / 1000.0, tz=timezone.utc).isoformat(),
            "closed_at": datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat(),
        }

    def _summarize(
        self,
        *,
        label: str,
        window: str,
        venue: str,
        start_equity: float,
        end_equity: float,
        max_dd_pct: float,
        trades: List[Dict],
        equity_curve: List[Dict],
        signals_generated: int,
        signals_skipped_unfilled: int,
        maker_signals: int,
        maker_filled: int,
    ) -> BacktestMetrics:
        n = len(trades)
        wins = [t["net_pnl"] for t in trades if t["net_pnl"] > 0]
        losses = [t["net_pnl"] for t in trades if t["net_pnl"] <= 0]
        gross_win = sum(wins)
        gross_loss = abs(sum(losses))
        pf = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
        total_fee = sum(t["fee_usd"] for t in trades)
        total_funding = sum(t["funding_usd"] for t in trades)
        avg_hold = (sum(t["hold_minutes"] for t in trades) / n) if n > 0 else 0.0
        tp1_rate = (100.0 * sum(1 for t in trades if t["tp1_hit"]) / n) if n > 0 else 0.0
        maker_fill_rate = (100.0 * maker_filled / maker_signals) if maker_signals > 0 else 100.0
        net_pnl = end_equity - start_equity

        return BacktestMetrics(
            label=label,
            window=window,
            venue=venue,
            start_equity=round(start_equity, 2),
            end_equity=round(end_equity, 2),
            net_pnl_usd=round(net_pnl, 2),
            return_pct=round(100.0 * net_pnl / start_equity, 2),
            trades_count=n,
            wins=len(wins),
            losses=len(losses),
            win_rate_pct=round(100.0 * len(wins) / n, 1) if n > 0 else 0.0,
            profit_factor=round(pf, 2),
            max_drawdown_pct=round(100.0 * max_dd_pct, 2),
            total_fee_usd=round(total_fee, 2),
            total_funding_usd=round(total_funding, 3),
            avg_hold_minutes=round(avg_hold, 1),
            tp1_hit_rate_pct=round(tp1_rate, 1),
            maker_fill_rate_pct=round(maker_fill_rate, 1),
            signals_generated=signals_generated,
            signals_skipped_unfilled=signals_skipped_unfilled,
            equity_curve=equity_curve,
            trades=trades,
        )


def compute_walk_forward_split(datasets: Dict[str, pd.DataFrame], train_ratio: float = 0.70) -> Tuple[int, int, int]:
    all_ts = sorted({int(ts) for df in datasets.values() for ts in df["open_time_ms"].tolist()})
    if not all_ts:
        raise ValueError("Datasets are empty")
    split_idx = int(len(all_ts) * train_ratio)
    return all_ts[0], all_ts[split_idx], all_ts[-1]
