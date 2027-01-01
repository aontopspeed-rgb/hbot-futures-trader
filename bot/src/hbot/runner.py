from __future__ import annotations

import argparse
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from hbot.adapters.hyperliquid import HyperliquidAdapter
from hbot.adapters.lighter import LighterAdapter
from hbot.adapters.paper import PaperAdapter
from hbot.adaptive.bandit import StrategyBanditAllocator
from hbot.adaptive.playbook import AdaptiveScaler, DynamicPlaybook
from hbot.adaptive.tactical_ai import TacticalAiTrader
from hbot.ai.gemini_client import GeminiBrain
from hbot.ai.shadow_tracker import ShadowTracker
from hbot.config import Settings
from hbot.data.hyperliquid_data import HyperliquidPublicData
from hbot.indicators import (
    align_15m_to_5m,
    align_htf_to_15m,
    align_htf_to_1h,
    enrich_15m,
    enrich_15m_entry,
    enrich_1h,
    enrich_1h_entry,
    enrich_4h,
    enrich_4h_context,
    enrich_5m,
    resample_4h_to_1d,
)
from hbot.integrations.supabase_store import SupabaseStore
from hbot.integrations.telegram_notify import TelegramNotifier
from hbot.models import AIDecision, AIMode, Position, Regime, Signal, TradeRecord
from hbot.risk import RiskManager
from hbot.strategies.registry import detect_rule_regime_from_row, select_strategies_for_regime

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("hbot.runner")


class TradingBotRunner:
    """Dual-Venue (Hyperliquid + Lighter 0% Fee) runner with Bounded Adaptive Trader Brain."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.playbook = settings.playbook or DynamicPlaybook(
            timeframe="1h" if settings.timeframe == "1h" else "15m"
        )
        self.settings.playbook = self.playbook
        self.public = HyperliquidPublicData(testnet=(settings.exchange_mode == "testnet"))
        self.risk = RiskManager(settings)
        self.ai = GeminiBrain(settings)
        self.tactical = TacticalAiTrader(self.ai, settings)
        self.scaler = AdaptiveScaler()
        self.bandit = StrategyBanditAllocator()
        self.shadow = ShadowTracker(settings)
        self.store = SupabaseStore(settings)
        self.tg = TelegramNotifier(settings)
        self.recent_outcomes: List[bool] = []

        if settings.exchange_mode == "paper":
            self.adapter = PaperAdapter(settings, self.public)
        elif settings.exchange_venue == "lighter":
            self.adapter = LighterAdapter(settings, testnet=(settings.exchange_mode == "testnet"))
        else:
            self.adapter = HyperliquidAdapter(settings, testnet=(settings.exchange_mode == "testnet"))

        self.meta_map = self.adapter.get_meta()
        self.active_position: Optional[Position] = None
        self.ai_mode: str = settings.ai_mode
        self.adaptive_mode: str = settings.adaptive_mode
        self.is_paused: bool = False
        self.kill_switch: bool = False
        self.day_key: str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.day_start_equity: float = self.adapter.get_equity()
        self.daily_pnl: float = 0.0
        self.peak_equity: float = self.day_start_equity
        self.consec_losses: int = 0
        self.cooldown_until: Optional[datetime] = None
        self.last_regime_refresh_ts: float = 0.0
        self.regime_map: Dict[str, Regime] = {s: Regime.RANGING for s in settings.symbols}
        self.last_processed_bar_ms: int = 0
        self.active_trail_mult: float = settings.runner_trail_atr_mult

    def _fetch_datasets(self) -> Dict[str, object]:
        datasets = {}
        for sym in self.settings.symbols:
            if self.settings.timeframe == "1h":
                df1h = enrich_1h_entry(self.public.fetch_candles(sym, "1h", lookback_days=14.0))
                df4h = enrich_4h_context(self.public.fetch_candles(sym, "4h", lookback_days=35.0))
                df1d = resample_4h_to_1d(self.public.fetch_candles(sym, "4h", lookback_days=120.0))
                datasets[sym] = align_htf_to_1h(df1h, df4h, df1d)
            elif self.settings.timeframe == "15m":
                df15 = enrich_15m_entry(self.public.fetch_candles(sym, "15m", lookback_days=4.0))
                df1h = enrich_1h(self.public.fetch_candles(sym, "1h", lookback_days=12.0))
                df4h = enrich_4h(self.public.fetch_candles(sym, "4h", lookback_days=30.0))
                datasets[sym] = align_htf_to_15m(df15, df1h, df4h)
            else:
                df5 = enrich_5m(self.public.fetch_candles(sym, "5m", lookback_days=2.0))
                df15 = enrich_15m(self.public.fetch_candles(sym, "15m", lookback_days=5.0))
                datasets[sym] = align_15m_to_5m(df5, df15)
        return datasets

    def sync_config_and_commands(self) -> None:
        cfg = self.store.fetch_config()
        if cfg:
            self.ai_mode = str(cfg.get("ai_mode", self.ai_mode))
            self.adaptive_mode = str(cfg.get("adaptive_mode", self.adaptive_mode))
            self.is_paused = bool(cfg.get("is_paused", self.is_paused))
            self.kill_switch = bool(cfg.get("kill_switch", self.kill_switch))

        for cmd in self.store.fetch_pending_commands():
            cmd_id = int(cmd["id"])
            action = str(cmd.get("command", "")).upper()
            try:
                if action == "PAUSE":
                    self.is_paused = True
                    self.store.update_config({"is_paused": True})
                    msg = "พักบอทชั่วคราวแล้ว"
                elif action == "RESUME":
                    self.is_paused = False
                    self.store.update_config({"is_paused": False})
                    msg = "เปิดบอทกลับมาทำงานต่อแล้ว"
                elif action == "KILL":
                    self.kill_switch = True
                    self.store.update_config({"kill_switch": True, "is_paused": True})
                    if self.active_position is not None:
                        mids = self.public.fetch_all_mids()
                        px = mids.get(self.active_position.symbol, self.active_position.entry_price)
                        self._close_active_position(px, "KILL_SWITCH")
                    msg = "เปิด Kill Switch และปิดโพซิชันฉุกเฉินแล้ว"
                elif action in ("MODE_HYBRID", "MODE_RULE"):
                    self.ai_mode = AIMode.AI_HYBRID.value if action == "MODE_HYBRID" else AIMode.RULE_ONLY.value
                    self.store.update_config({"ai_mode": self.ai_mode})
                    msg = f"สลับโหมดเป็น {self.ai_mode} แล้ว"
                else:
                    msg = f"ไม่รู้จักคำสั่ง: {action}"
                self.store.resolve_command(cmd_id, "PROCESSED", msg)
                self.tg.send(f"🤖 <b>คำสั่งสำเร็จ:</b> {msg}")
            except Exception as exc:
                self.store.resolve_command(cmd_id, "FAILED", str(exc))

    def run_cycle(self) -> None:
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        equity = self.adapter.get_equity()
        if today != self.day_key:
            self.day_key = today
            self.day_start_equity = equity
            self.daily_pnl = 0.0
        self.peak_equity = max(self.peak_equity, equity)
        dd_pct = (self.peak_equity - equity) / self.peak_equity if self.peak_equity > 0 else 0.0

        self.sync_config_and_commands()
        if self.last_regime_refresh_ts == 0.0:
            self.store.upsert_heartbeat(
                status="PAUSED" if self.is_paused else ("KILLED" if self.kill_switch else "ONLINE"),
                exchange_mode=self.settings.exchange_mode,
                ai_mode=self.ai_mode,
                current_equity=equity,
                open_positions_count=1 if self.active_position else 0,
                last_regime=self.regime_map.get("BTC", Regime.RANGING).value,
            )
        mids = self.public.fetch_all_mids()
        asset_ctxs = self.public.fetch_asset_contexts()
        datasets = self._fetch_datasets()

        if (time.time() - self.last_regime_refresh_ts) >= self.settings.regime_refresh_minutes * 60:
            for sym, df in datasets.items():
                if len(df) < 5:
                    continue
                row = df.iloc[-2]
                fallback = detect_rule_regime_from_row(row)
                ctx = asset_ctxs.get(sym, {})
                metrics = {
                    "timeframe": self.settings.timeframe,
                    "spread_1d_pct": round(float(row.get("trend_spread_1d", 0.0) or 0.0) * 100, 3),
                    "spread_4h_pct": round(float(row.get("trend_spread_4h", 0.0) or 0.0) * 100, 3),
                    "adx4h": round(float(row.get("adx14_4h", 0.0) or 0.0), 1),
                    "funding_rate": round(float(ctx.get("funding", 0.0) or 0.0), 6),
                }
                snap = self.ai.detect_regime(sym, metrics, fallback)
                self.regime_map[sym] = snap.regime
                self.store.record_regime(snap)
            self.last_regime_refresh_ts = time.time()

        if self.active_position is not None:
            sym = self.active_position.symbol
            cur_px = mids.get(sym, self.active_position.entry_price)
            self.active_position.current_price = cur_px
            df_sym = datasets.get(sym)
            atr_val = float(df_sym.iloc[-2]["atr14"]) if df_sym is not None and len(df_sym) >= 2 else 0.0
            if isinstance(self.adapter, PaperAdapter):
                self._manage_paper_position(cur_px, atr_val, now)
            elif self.settings.time_stop_minutes > 0 and now >= self.active_position.time_stop_at:
                self._close_active_position(cur_px, "TIME_STOP")

        for ev in self.shadow.evaluate_due(datasets):
            self.store.insert_shadow_eval(ev)

        status = (
            "KILLED" if self.kill_switch
            else "PAUSED" if self.is_paused
            else "COOLDOWN" if (self.cooldown_until and now < self.cooldown_until)
            else "ONLINE"
        )
        primary_regime = self.regime_map.get(self.settings.symbols[0], Regime.RANGING).value
        self.store.upsert_heartbeat(
            status=status,
            exchange_mode=self.settings.exchange_mode,
            ai_mode=self.ai_mode,
            current_equity=equity,
            open_positions_count=1 if self.active_position else 0,
            last_regime=primary_regime,
        )
        self.store.record_equity(equity, self.daily_pnl, dd_pct, 1 if self.active_position else 0)

        sample_df = datasets.get(self.settings.symbols[0])
        if sample_df is None or len(sample_df) < 65:
            return
        closed_idx = len(sample_df) - 2
        closed_ms = int(sample_df.iloc[closed_idx]["close_time_ms"])
        if closed_ms <= self.last_processed_bar_ms:
            return
        self.last_processed_bar_ms = closed_ms

        can_open, reason = self.risk.check_can_open(
            equity=equity,
            day_start_equity=self.day_start_equity,
            daily_pnl=self.daily_pnl,
            consec_losses=self.consec_losses,
            cooldown_until=self.cooldown_until,
            now=now,
            open_positions_count=1 if self.active_position else 0,
            kill_switch=self.kill_switch,
            is_paused=self.is_paused,
        )
        if not can_open:
            logger.info("Skip scan (%s) | venue=%s | Equity=$%.2f", reason, self.settings.exchange_venue, equity)
            return

        candidates = []
        for sym, df in datasets.items():
            if len(df) < 65:
                continue
            regime = self.regime_map.get(sym, Regime.RANGING)
            if regime == Regime.HIGH_RISK:
                continue
            for strat in select_strategies_for_regime(regime, self.settings.active_strategies):
                sig = strat.generate_signal(df, len(df) - 2, sym, regime, self.settings)
                if sig is not None:
                    if self.adaptive_mode != "STATIC":
                        w = self.bandit.get_weight(sig.strategy)
                        if w <= 0.0:
                            logger.info("Bandit shadow-only skipped %s (%s)", sym, sig.strategy)
                            continue
                        sig.score *= w
                    candidates.append(sig)

        if not candidates:
            logger.info(
                "Cycle clean — no signal | venue=%s tf=%s adaptive=%s | Equity=$%.2f | Regimes=%s",
                self.settings.exchange_venue,
                self.settings.timeframe,
                self.adaptive_mode,
                equity,
                {k: v.value for k, v in self.regime_map.items()},
            )
            return

        best: Signal = max(candidates, key=lambda s: s.score)
        meta = self.meta_map.get(best.symbol)
        if meta is None:
            return

        # Layer 1 & 2: Bounded Adaptive Volatility + Drawdown Sizing
        risk_mult = 1.0
        self.active_trail_mult = self.settings.runner_trail_atr_mult
        if self.adaptive_mode != "STATIC":
            sym_df = datasets[best.symbol]
            last_row = sym_df.iloc[-2]
            atr_rank = float(last_row.get("atr_pct_rank_4h", last_row.get("atr_pct_rank_1h", 0.5)) or 0.5)
            recent_wr = (sum(self.recent_outcomes) / len(self.recent_outcomes)) if len(self.recent_outcomes) >= 4 else None
            adj = self.scaler.evaluate(
                drawdown_pct=dd_pct,
                consec_losses=self.consec_losses,
                atr_pct_rank=atr_rank,
                recent_win_rate=recent_wr,
            )
            risk_mult = adj.risk_mult
            self.active_trail_mult = self.settings.runner_trail_atr_mult * adj.trail_mult_adj
            sl_dist = abs(best.entry_price - best.stop_loss) * adj.sl_mult_adj
            best.stop_loss = best.entry_price - sl_dist if best.side.value == "LONG" else best.entry_price + sl_dist
            logger.info("AdaptiveScaler: %s (risk_mult=%.2f, sl_adj=%.2f)", adj.reason_th, risk_mult, adj.sl_mult_adj)

        # Layer 3: Tactical AI Trader Plan (bounded parameters inside safety rails)
        ai_decision: Optional[AIDecision] = None
        if self.ai_mode == AIMode.AI_HYBRID.value:
            ctx = asset_ctxs.get(best.symbol, {})
            plan_ai = self.tactical.evaluate(
                best,
                default_sl_atr=self.playbook.pullback_sl_atr_mult,
                default_tp1_rr=self.playbook.pullback_tp1_rr,
                default_trail_atr=self.active_trail_mult,
                extra_context={"funding_rate": ctx.get("funding", 0.0), "venue": self.settings.exchange_venue},
            )
            ai_decision = AIDecision(
                symbol=best.symbol,
                side=best.side,
                strategy=best.strategy,
                regime=best.regime.value,
                model_name=plan_ai.model_name,
                decision="APPROVE" if plan_ai.action == "ENTER" else "REJECT",
                confidence=plan_ai.confidence,
                latency_ms=plan_ai.latency_ms,
                reason_th=plan_ai.thesis_th,
                context={
                    **best.context,
                    "risk_multiplier": plan_ai.risk_multiplier,
                    "sl_atr_mult": plan_ai.sl_atr_mult,
                    "tp1_rr": plan_ai.tp1_rr,
                    "trail_atr_mult": plan_ai.trail_atr_mult,
                },
            )
            if plan_ai.action != "ENTER":
                dec_id = self.store.insert_ai_decision(ai_decision, executed=False)
                self.shadow.enqueue(dec_id, best)
                self.tg.send(
                    f"🧠 <b>AI ข้ามสัญญาณ</b> [{self.settings.exchange_venue}] {best.symbol} {best.side.value}\n"
                    f"เหตุผล: {plan_ai.thesis_th}"
                )
                return
            risk_mult = max(0.35, min(1.25, risk_mult * plan_ai.risk_multiplier))
            self.active_trail_mult = plan_ai.trail_atr_mult

        plan, size_status = self.risk.compute_position_size(best, equity, meta, risk_mult=risk_mult)
        if plan is None:
            logger.info("Signal rejected by RiskManager: %s", size_status)
            return

        cur_px = mids.get(best.symbol, best.entry_price)
        pos = self.adapter.open_position(best, plan, self.ai_mode, cur_px)
        if pos is None:
            return
        self.active_position = pos
        self.store.insert_position(pos)
        if ai_decision is not None:
            self.store.insert_ai_decision(ai_decision, executed=True)

        self.tg.send(
            f"🚀 <b>เปิดไม้ [{self.settings.exchange_venue.upper()}] {best.symbol} {best.side.value}</b> ({self.adaptive_mode})\n"
            f"กลยุทธ์: {best.strategy} | risk_mult={risk_mult:.2f}x\n"
            f"เข้า: {pos.entry_price:.4f} | ขนาด: ${pos.notional_usd:.1f} (Margin ${pos.margin_usd:.1f})\n"
            f"SL: {pos.stop_loss:.4f} | TP1: {pos.tp1_price:.4f} | Trail: {self.active_trail_mult:.2f}x ATR"
        )

    def _manage_paper_position(self, cur_px: float, atr_val: float, now: datetime) -> None:
        pos = self.active_position
        if pos is None:
            return
        meta = self.meta_map[pos.symbol]
        trail_mult = self.active_trail_mult
        if pos.side.value == "LONG":
            if cur_px <= pos.stop_loss:
                self._close_active_position(cur_px, "BE_STOP" if pos.tp1_filled else "SL")
            elif not pos.tp1_filled and cur_px >= pos.tp1_price:
                qty_tp1 = pos.qty_initial * self.settings.tp1_close_ratio
                self.adapter.apply_partial_tp1(pos, pos.tp1_price, qty_tp1)
                self.adapter.move_stop_loss(pos, pos.entry_price * (1.0 + self.settings.be_fee_buffer_pct), meta)
                self.store.update_position(pos, status="OPEN")
                self.tg.send(f"🎯 <b>TP1 สำเร็จ!</b> {pos.symbol} เลื่อน SL กันทุน +0.10% + ATR Trail")
            elif pos.tp1_filled and cur_px >= pos.tp2_price:
                self._close_active_position(pos.tp2_price, "TP2")
            elif self.settings.time_stop_minutes > 0 and now >= pos.time_stop_at:
                self._close_active_position(cur_px, "TIME_STOP")
            elif pos.tp1_filled and trail_mult > 0 and atr_val > 0:
                candidate_sl = cur_px - trail_mult * atr_val
                if candidate_sl > pos.stop_loss:
                    self.adapter.move_stop_loss(pos, candidate_sl, meta)
        else:
            if cur_px >= pos.stop_loss:
                self._close_active_position(cur_px, "BE_STOP" if pos.tp1_filled else "SL")
            elif not pos.tp1_filled and cur_px <= pos.tp1_price:
                qty_tp1 = pos.qty_initial * self.settings.tp1_close_ratio
                self.adapter.apply_partial_tp1(pos, pos.tp1_price, qty_tp1)
                self.adapter.move_stop_loss(pos, pos.entry_price * (1.0 - self.settings.be_fee_buffer_pct), meta)
                self.store.update_position(pos, status="OPEN")
                self.tg.send(f"🎯 <b>TP1 สำเร็จ!</b> {pos.symbol} เลื่อน SL กันทุน +0.10% + ATR Trail")
            elif pos.tp1_filled and cur_px <= pos.tp2_price:
                self._close_active_position(pos.tp2_price, "TP2")
            elif self.settings.time_stop_minutes > 0 and now >= pos.time_stop_at:
                self._close_active_position(cur_px, "TIME_STOP")
            elif pos.tp1_filled and trail_mult > 0 and atr_val > 0:
                candidate_sl = cur_px + trail_mult * atr_val
                if candidate_sl < pos.stop_loss:
                    self.adapter.move_stop_loss(pos, candidate_sl, meta)

    def _close_active_position(self, price: float, reason: str) -> None:
        pos = self.active_position
        if pos is None:
            return
        self.adapter.close_position_market(pos, price, reason)
        closed_at = datetime.now(timezone.utc)
        net = pos.realized_gross_pnl - pos.fees_paid_usd - pos.funding_paid_usd
        avg_exit = pos.exit_weighted_sum / max(pos.exit_qty_sum, 1e-12)
        hold_mins = max(0.0, (closed_at - pos.opened_at).total_seconds() / 60.0)
        equity_after = self.adapter.get_equity()
        trade = TradeRecord(
            symbol=pos.symbol,
            side=pos.side,
            strategy=pos.strategy,
            ai_mode=pos.ai_mode,
            regime=pos.regime.value,
            entry_price=pos.entry_price,
            avg_exit_price=avg_exit,
            qty=pos.qty_initial,
            notional_usd=pos.notional_usd,
            gross_pnl=pos.realized_gross_pnl,
            fee_usd=pos.fees_paid_usd,
            funding_usd=pos.funding_paid_usd,
            net_pnl=net,
            pnl_pct_equity=net / max(equity_after - net, 1.0),
            exit_reason=reason,
            tp1_hit=pos.tp1_filled,
            hold_minutes=hold_mins,
            opened_at=pos.opened_at,
            closed_at=closed_at,
            position_id=pos.db_id,
        )
        self.store.update_position(pos, status="CLOSED")
        self.store.insert_trade(trade)
        self.daily_pnl += net
        self.recent_outcomes.append(net > 0)
        if len(self.recent_outcomes) > 12:
            self.recent_outcomes.pop(0)
        self.bandit.record_live(pos.strategy, net)
        if net <= 0:
            self.consec_losses += 1
            if self.consec_losses >= self.settings.max_consec_losses:
                self.cooldown_until = closed_at + timedelta(minutes=self.settings.cooldown_minutes)
        else:
            self.consec_losses = 0

        icon = "✅" if net > 0 else "🛑"
        self.tg.send(
            f"{icon} <b>ปิดไม้ [{self.settings.exchange_venue.upper()}] {pos.symbol} {pos.side.value}</b> ({reason})\n"
            f"สุทธิ: <b>{net:+.2f} USD</b> (Fee ${pos.fees_paid_usd:.3f})\n"
            f"ถือ: {hold_mins:.1f} นาที | Equity: ${equity_after:.2f}"
        )
        self.active_position = None


def main() -> None:
    parser = argparse.ArgumentParser(description="Dual-Venue Adaptive Trader Bot Runner")
    parser.add_argument("--venue", choices=["hyperliquid", "lighter"], default=None)
    parser.add_argument("--mode", choices=["paper", "testnet", "mainnet"], default=None)
    parser.add_argument("--ai-mode", choices=["RULE_ONLY", "AI_HYBRID"], default=None)
    parser.add_argument("--adaptive-mode", choices=["STATIC", "APPROVAL_REQUIRED", "AUTO_ADAPT"], default=None)
    parser.add_argument("--timeframe", choices=["5m", "15m", "1h"], default=None)
    parser.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    parser.add_argument("--poll-sec", type=int, default=60)
    args = parser.parse_args()

    settings = Settings()
    if args.venue:
        settings.exchange_venue = args.venue
    if args.mode:
        settings.exchange_mode = args.mode
    if args.ai_mode:
        settings.ai_mode = args.ai_mode
    if args.adaptive_mode:
        settings.adaptive_mode = args.adaptive_mode
    if args.timeframe:
        settings.timeframe = args.timeframe

    runner = TradingBotRunner(settings)
    if args.once:
        runner.run_cycle()
        return

    logger.info(
        "Starting hbot loop | venue=%s | mode=%s | tf=%s | ai=%s | adaptive=%s | equity=$%.2f",
        settings.exchange_venue,
        settings.exchange_mode,
        settings.timeframe,
        runner.ai_mode,
        runner.adaptive_mode,
        runner.adapter.get_equity(),
    )
    while True:
        try:
            runner.run_cycle()
        except KeyboardInterrupt:
            logger.info("Stopping hbot gracefully.")
            break
        except Exception as exc:
            logger.exception("Cycle error: %s", exc)
        time.sleep(args.poll_sec)


if __name__ == "__main__":
    main()
