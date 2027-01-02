from __future__ import annotations

import argparse
import html
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import pandas as pd

from hbot.adapters.binance import BinanceAPIError, BinanceFuturesAdapter
from hbot.adapters.hyperliquid import HyperliquidAdapter
from hbot.adapters.lighter import LighterAdapter
from hbot.adapters.paper import PaperAdapter
from hbot.adaptive.bandit import StrategyBanditAllocator
from hbot.adaptive.playbook import AdaptiveScaler, DynamicPlaybook
from hbot.adaptive.tactical_ai import TacticalAiTrader
from hbot.ai.gemini_client import GeminiBrain
from hbot.ai.shadow_tracker import ShadowTracker
from hbot.config import Settings
from hbot.data.binance_data import BinanceFuturesPublicData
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
from hbot.models import (
    AIDecision,
    AIMode,
    EntryType,
    Position,
    PositionSizePlan,
    Regime,
    RegimeSnapshot,
    Side,
    Signal,
    TradeRecord,
)
from hbot.risk import RiskManager, round_price_to_tick
from hbot.strategies.registry import (
    detect_rule_regime_from_row,
    filter_eligible_symbols_at_rows,
    select_strategies_for_regime,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
for _noisy_logger in ("httpx", "httpx2", "httpcore", "hpack"):
    logging.getLogger(_noisy_logger).setLevel(logging.WARNING)
logger = logging.getLogger("hbot.runner")


@dataclass
class PendingMakerOrder:
    signal: Signal
    plan: PositionSizePlan
    ai_mode: str
    risk_mult: float
    trail_mult: float
    ai_decision: Optional[AIDecision]
    created_bar_ms: int
    expires_at: datetime
    exchange_order_id: Optional[int] = None
    placed_entry_price: Optional[float] = None
    placed_at: Optional[datetime] = None
    order_created_ms: int = 0


class TradingBotRunner:
    """Multi-Venue (Hyperliquid + Lighter 0% Fee + Binance USD-M Futures) runner with Bounded Adaptive Brain."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.playbook = settings.playbook or DynamicPlaybook(
            timeframe="1h" if settings.timeframe == "1h" else "15m"
        )
        self.settings.playbook = self.playbook
        if settings.exchange_venue == "binance":
            self.public = BinanceFuturesPublicData(
                testnet=(settings.exchange_mode == "testnet"),
                quote_asset=settings.binance_quote_asset,
                base_url=settings.binance_testnet_url if settings.exchange_mode == "testnet" else None,
            )
        else:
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
        elif settings.exchange_venue == "binance":
            self.adapter = BinanceFuturesAdapter(
                settings,
                testnet=(settings.exchange_mode == "testnet"),
                public_data=self.public,
            )
        elif settings.exchange_venue == "lighter":
            self.adapter = LighterAdapter(settings, testnet=(settings.exchange_mode == "testnet"))
        else:
            self.adapter = HyperliquidAdapter(settings, testnet=(settings.exchange_mode == "testnet"))

        self.meta_map = self.adapter.get_meta()
        self.active_position: Optional[Position] = None
        self.pending_order: Optional[PendingMakerOrder] = None
        self.ai_mode: str = settings.ai_mode
        self.adaptive_mode: str = settings.adaptive_mode
        self.is_paused: bool = False
        self.kill_switch: bool = False
        self.day_key: str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.cumulative_net_pnl: float = 0.0
        self.day_start_equity: float = self._effective_equity()
        self.daily_pnl: float = 0.0
        self.peak_equity: float = self.day_start_equity
        self.consec_losses: int = 0
        self.cooldown_until: Optional[datetime] = None
        self.last_regime_refresh_ts: float = 0.0
        self.regime_map: Dict[str, Regime] = {s: Regime.RANGING for s in settings.symbols}
        self.last_processed_bar_ms: int = 0
        self.last_trail_bar_ms: int = 0
        self.active_trail_mult: float = settings.runner_trail_atr_mult
        self._restore_state_from_store()

    def _effective_equity(self, raw_equity: Optional[float] = None) -> float:
        real_eq = self.adapter.get_equity() if raw_equity is None else float(raw_equity)
        cap = self.settings.equity_cap_usd
        if cap > 0:
            virtual_eq = max(0.0, cap + self.cumulative_net_pnl)
            return min(real_eq, virtual_eq)
        return real_eq

    def _strategy_defaults(self, strategy_name: str) -> tuple[float, float, float]:
        pb = self.playbook
        if "donchian" in strategy_name:
            return (pb.donchian_sl_atr_mult, pb.donchian_tp1_rr, pb.donchian_trail_atr_mult)
        return (pb.pullback_sl_atr_mult, pb.pullback_tp1_rr, pb.pullback_trail_atr_mult)

    def _restore_state_from_store(self) -> None:
        if not self.store.enabled:
            return

        epoch_iso = self.settings.stats_epoch_utc.strip()
        recent_trades = (
            self.store.fetch_recent_trades(limit=500, since_iso=epoch_iso)
            if epoch_iso
            else self.store.fetch_recent_trades(limit=500)
        )
        if isinstance(self.adapter, PaperAdapter):
            hb = self.store.fetch_heartbeat()
            if hb and str(hb.get("exchange_mode", "")) == "paper" and hb.get("current_equity") is not None:
                self.adapter.equity = float(hb["current_equity"])
            elif recent_trades:
                self.adapter.equity = self.settings.initial_capital + sum(
                    float(t.get("net_pnl", 0.0) or 0.0) for t in recent_trades
                )

        self.daily_pnl = 0.0
        self.cumulative_net_pnl = 0.0
        self.recent_outcomes = []
        for t in recent_trades:
            net = float(t.get("net_pnl", 0.0) or 0.0)
            self.cumulative_net_pnl += net
            strat = str(t.get("strategy", ""))
            if strat:
                self.bandit.record_live(strat, net)
            self.recent_outcomes.append(net > 0)
            if str(t.get("closed_at", ""))[:10] == self.day_key:
                self.daily_pnl += net
        self.recent_outcomes = self.recent_outcomes[-12:]

        cur_eq = self._effective_equity()
        self.day_start_equity = max(cur_eq - self.daily_pnl, 1e-6)

        streak = 0
        for t in reversed(recent_trades):
            if float(t.get("net_pnl", 0.0) or 0.0) <= 0:
                streak += 1
            else:
                break
        self.consec_losses = streak
        if self.consec_losses >= self.settings.max_consec_losses and recent_trades:
            last_closed_raw = str(recent_trades[-1].get("closed_at", "") or "")
            if last_closed_raw:
                try:
                    last_closed = datetime.fromisoformat(last_closed_raw.replace("Z", "+00:00"))
                    if last_closed.tzinfo is None:
                        last_closed = last_closed.replace(tzinfo=timezone.utc)
                    cd = last_closed + timedelta(minutes=self.settings.cooldown_minutes)
                    if cd > datetime.now(timezone.utc):
                        self.cooldown_until = cd
                except ValueError:
                    pass

        if self.settings.equity_cap_usd > 0:
            running = self.settings.equity_cap_usd
            hist_peak = running
            for t in recent_trades:
                running += float(t.get("net_pnl", 0.0) or 0.0)
                hist_peak = max(hist_peak, running)
            self.peak_equity = max(cur_eq, self.day_start_equity, hist_peak)
        else:
            db_peak = (
                self.store.fetch_peak_equity(since_iso=epoch_iso)
                if epoch_iso
                else self.store.fetch_peak_equity()
            )
            self.peak_equity = max(cur_eq, self.day_start_equity, db_peak or 0.0)

        row = self.store.fetch_open_position()
        if row and isinstance(self.adapter, (PaperAdapter, BinanceFuturesAdapter)):
            try:
                side = Side(str(row["side"]))
                entry_px = float(row["entry_price"])
                qty_init = float(row["qty_initial"])
                qty_rem = float(row["qty_remaining"])
                tp1_px = float(row["tp1_price"])
                tp2_px = float(row["tp2_price"])
                tp1_filled = bool(row.get("tp1_filled", False))
                strat_name = str(row["strategy"])
                entry_type = (
                    EntryType.TAKER_MARKET
                    if ("donchian" in strat_name or "breakout" in strat_name)
                    else EntryType.MAKER_LIMIT
                )
                maker_fee, taker_fee, _ = self.settings.effective_fee_profile()
                entry_fee = qty_init * entry_px * (
                    maker_fee if entry_type == EntryType.MAKER_LIMIT else taker_fee
                )
                realized_gross = 0.0
                fees_paid = entry_fee
                exit_w_sum = 0.0
                exit_q_sum = 0.0
                if tp1_filled and qty_init > qty_rem:
                    qty_tp1_done = qty_init - qty_rem
                    realized_gross = (
                        (tp1_px - entry_px) if side == Side.LONG else (entry_px - tp1_px)
                    ) * qty_tp1_done
                    fees_paid += qty_tp1_done * tp1_px * maker_fee
                    exit_w_sum = tp1_px * qty_tp1_done
                    exit_q_sum = qty_tp1_done

                opened_at = datetime.fromisoformat(str(row["opened_at"]).replace("Z", "+00:00"))
                if opened_at.tzinfo is None:
                    opened_at = opened_at.replace(tzinfo=timezone.utc)
                time_stop_at = datetime.fromisoformat(str(row["time_stop_at"]).replace("Z", "+00:00"))
                if time_stop_at.tzinfo is None:
                    time_stop_at = time_stop_at.replace(tzinfo=timezone.utc)

                lev = int(row.get("leverage", self.settings.leverage))
                self.active_position = Position(
                    symbol=str(row["symbol"]),
                    side=side,
                    strategy=strat_name,
                    ai_mode=AIMode(str(row.get("ai_mode", self.ai_mode))),
                    regime=self.regime_map.get(str(row["symbol"]), Regime.RANGING),
                    entry_type=entry_type,
                    entry_price=entry_px,
                    qty_initial=qty_init,
                    qty_remaining=qty_rem,
                    notional_usd=float(row.get("notional_usd", qty_init * entry_px)),
                    margin_usd=float(row.get("margin_usd", (qty_init * entry_px) / max(lev, 1))),
                    leverage=lev,
                    stop_loss=float(row["stop_loss"]),
                    tp1_price=tp1_px,
                    tp2_price=tp2_px,
                    opened_at=opened_at,
                    time_stop_at=time_stop_at,
                    tp1_filled=tp1_filled,
                    be_moved=bool(row.get("be_moved", False)),
                    realized_gross_pnl=realized_gross,
                    fees_paid_usd=fees_paid,
                    exit_weighted_sum=exit_w_sum,
                    exit_qty_sum=exit_q_sum,
                    current_price=float(row.get("current_price") or entry_px),
                    db_id=int(row["id"]),
                )
                self.active_trail_mult = self._strategy_defaults(strat_name)[2]
            except Exception as exc:
                logger.warning("Failed to restore open position from Supabase: %s", exc)

        if isinstance(self.adapter, BinanceFuturesAdapter):
            try:
                all_open = self.adapter.get_open_orders()
                for ord_row in all_open:
                    cid = str(ord_row.get("clientOrderId", ""))
                    if not cid.startswith("hbot_ent_"):
                        continue
                    pair = str(ord_row.get("symbol", "")).upper()
                    base = self.adapter.public_data.from_pair(pair)
                    oid = ord_row.get("orderId")
                    if base and oid is not None:
                        try:
                            self.adapter.cancel_order(base, int(oid))
                            logger.warning(
                                "Startup cleanup canceled orphan Binance entry order: %s %s orderId=%s",
                                base,
                                cid,
                                oid,
                            )
                        except BinanceAPIError as cancel_exc:
                            if cancel_exc.code != -2011:
                                logger.warning(
                                    "Startup orphan cancel warning for %s orderId=%s: %s",
                                    base,
                                    oid,
                                    cancel_exc,
                                )
            except Exception as exc:
                logger.warning("Startup orphan hbot_ent_* sweep warning: %s", exc)

            if self.active_position is not None:
                pos = self.active_position
                try:
                    live_qty, live_entry = self.adapter.get_live_position_qty(pos.symbol, pos.side)
                    if live_qty <= 1e-12:
                        self.adapter.cancel_all_orders(pos.symbol)
                        self.adapter.reconcile_position_fills(pos, expect_close=True)
                        self._finalize_closed_position(pos, "EXCHANGE_CLOSE_WHILE_OFFLINE", pos.entry_price)
                    else:
                        pos.qty_remaining = live_qty
                        if live_entry > 0:
                            pos.entry_price = live_entry
                except Exception as exc:
                    logger.warning("Startup Binance position sync warning: %s", exc)
            else:
                try:
                    risk_rows = self.adapter.get_position_risk()
                    for r in risk_rows:
                        pair = str(r.get("symbol", "")).upper()
                        base = self.adapter.public_data.from_pair(pair)
                        if not base or base not in self.settings.symbols:
                            continue
                        amt = float(r.get("positionAmt", 0.0) or 0.0)
                        if abs(amt) <= 1e-12:
                            continue
                        live_side = Side.LONG if amt > 0 else Side.SHORT
                        live_qty = abs(amt)
                        live_entry = float(r.get("entryPrice", 0.0) or 0.0)
                        lev = int(float(r.get("leverage", self.settings.leverage) or self.settings.leverage))
                        now = datetime.now(timezone.utc)
                        sl_fallback = live_entry * (0.98 if live_side == Side.LONG else 1.02)
                        tp_fallback = live_entry * (1.03 if live_side == Side.LONG else 0.97)
                        meta = self.meta_map.get(base)
                        if meta is not None:
                            sl_fallback = round_price_to_tick(sl_fallback, meta)
                            tp_fallback = round_price_to_tick(tp_fallback, meta)
                        self.active_position = Position(
                            symbol=base,
                            side=live_side,
                            strategy="recovered_live",
                            ai_mode=AIMode(self.ai_mode),
                            regime=self.regime_map.get(base, Regime.RANGING),
                            entry_type=EntryType.TAKER_MARKET,
                            entry_price=live_entry,
                            qty_initial=live_qty,
                            qty_remaining=live_qty,
                            notional_usd=live_qty * live_entry,
                            margin_usd=(live_qty * live_entry) / max(lev, 1),
                            leverage=lev,
                            stop_loss=sl_fallback,
                            tp1_price=tp_fallback,
                            tp2_price=tp_fallback,
                            opened_at=now,
                            time_stop_at=now + timedelta(minutes=self.settings.time_stop_minutes),
                            current_price=float(r.get("markPrice", live_entry) or live_entry),
                            order_created_ms=int(now.timestamp() * 1000),
                        )
                        if meta is not None:
                            try:
                                close_side = "SELL" if live_side == Side.LONG else "BUY"
                                self.adapter._cancel_stop_orders(pair)
                                self.adapter._place_stop_market(
                                    pair,
                                    close_side,
                                    self.adapter.format_price(sl_fallback, meta),
                                )
                            except Exception as sl_exc:
                                logger.warning(
                                    "Failed placing fallback STOP_MARKET on recovered_live %s: %s",
                                    base,
                                    sl_exc,
                                )
                        self.store.insert_position(self.active_position)
                        logger.warning(
                            "Adopted unexpected live Binance position on startup: %s %s qty=%s entry=%.4f",
                            base,
                            live_side.value,
                            live_qty,
                            live_entry,
                        )
                        break
                except Exception as exc:
                    logger.warning("Startup Binance orphan position check failed: %s", exc)

        logger.info(
            "Restored state from Supabase | equity=$%.2f | peak=$%.2f | trades=%d | open_pos=%s | consec_losses=%d",
            self._effective_equity(),
            self.peak_equity,
            len(recent_trades),
            self.active_position.symbol if self.active_position else None,
            self.consec_losses,
        )

    def _fetch_datasets(self) -> Dict[str, object]:
        datasets = {}
        for sym in self.settings.symbols:
            if self.settings.timeframe == "1h":
                df1h = enrich_1h_entry(self.public.fetch_candles(sym, "1h", lookback_days=14.0))
                df4h_raw = self.public.fetch_candles(sym, "4h", lookback_days=200.0)
                df4h = enrich_4h_context(df4h_raw)
                df1d = resample_4h_to_1d(df4h_raw)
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

    def _latest_closed_index(self, df: pd.DataFrame, now_ms: int) -> Optional[int]:
        for idx in range(len(df) - 1, -1, -1):
            if int(df.iloc[idx]["close_time_ms"]) <= now_ms:
                return idx
        return None

    def _find_synchronized_closed_indices(
        self,
        datasets: Dict[str, object],
        now_ms: int,
        min_idx: int = 60,
    ) -> Optional[Tuple[int, Dict[str, int]]]:
        """Ensure every configured symbol shares the exact same latest closed candle before Top-K ranking."""
        idx_map: Dict[str, int] = {}
        closed_ms_map: Dict[str, int] = {}
        for sym in self.settings.symbols:
            df = datasets.get(sym)
            if not isinstance(df, pd.DataFrame) or len(df) <= min_idx:
                return None
            idx = self._latest_closed_index(df, now_ms)
            if idx is None or idx < min_idx:
                return None
            idx_map[sym] = idx
            closed_ms_map[sym] = int(df.iloc[idx]["close_time_ms"])
        unique_ts = set(closed_ms_map.values())
        if len(unique_ts) != 1:
            logger.info("Waiting for synchronized bar close across symbols: %s", closed_ms_map)
            return None
        return next(iter(unique_ts)), idx_map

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
                    self._cancel_pending_order_if_live()
                    self.store.update_config({"is_paused": True})
                    msg = "พักบอทชั่วคราวแล้ว"
                elif action == "RESUME":
                    self.is_paused = False
                    self.store.update_config({"is_paused": False})
                    msg = "เปิดบอทกลับมาทำงานต่อแล้ว"
                elif action == "KILL":
                    self.kill_switch = True
                    self._cancel_pending_order_if_live()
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
                self.tg.send(f"🤖 <b>คำสั่งสำเร็จ:</b> {html.escape(msg)}")
            except Exception as exc:
                self.store.resolve_command(cmd_id, "FAILED", str(exc))

    def _cancel_pending_order_if_live(self) -> None:
        pending = self.pending_order
        if pending is None:
            return
        if isinstance(self.adapter, BinanceFuturesAdapter) and pending.exchange_order_id is not None:
            try:
                self.adapter.cancel_order(pending.signal.symbol, pending.exchange_order_id)
            except BinanceAPIError as exc:
                if exc.code != -2011:
                    logger.warning("Failed canceling pending Binance order %s: %s", pending.exchange_order_id, exc)
            except Exception as exc:
                logger.warning("Failed canceling pending Binance order %s: %s", pending.exchange_order_id, exc)
        self.pending_order = None

    def _record_opened_position(
        self,
        pos: Position,
        signal: Signal,
        risk_mult: float,
        trail_mult: float,
        ai_decision: Optional[AIDecision],
        df_sym: Optional[pd.DataFrame],
    ) -> Position:
        self.active_position = pos
        self.active_trail_mult = trail_mult
        if df_sym is not None and len(df_sym) >= 2:
            c_idx = self._latest_closed_index(df_sym, int(datetime.now(timezone.utc).timestamp() * 1000))
            if c_idx is None:
                c_idx = len(df_sym) - 2
            self.last_trail_bar_ms = int(df_sym.iloc[c_idx]["close_time_ms"])
        else:
            self.last_trail_bar_ms = 0
        self.store.insert_position(pos)
        if ai_decision is not None:
            self.store.insert_ai_decision(ai_decision, executed=True)

        self.tg.send(
            f"🚀 <b>เปิดไม้ [{html.escape(self.settings.exchange_venue.upper())}] "
            f"{html.escape(signal.symbol)} {html.escape(signal.side.value)}</b> "
            f"({html.escape(self.adaptive_mode)})\n"
            f"กลยุทธ์: {html.escape(signal.strategy)} | risk_mult={risk_mult:.2f}x\n"
            f"เข้า: {pos.entry_price:.4f} | ขนาด: ${pos.notional_usd:.1f} (Margin ${pos.margin_usd:.1f})\n"
            f"SL: {pos.stop_loss:.4f} | TP1: {pos.tp1_price:.4f} | Trail: {self.active_trail_mult:.2f}x ATR"
        )
        return pos

    def _adopt_filled_binance_order(
        self,
        pending: PendingMakerOrder,
        ord_info: Dict[str, object],
        cur_px: float,
        df_sym: Optional[pd.DataFrame],
    ) -> None:
        sig = pending.signal
        meta = self.meta_map[sig.symbol]
        exec_qty = float(ord_info.get("executedQty", 0.0) or 0.0)
        if exec_qty <= 0:
            return
        fill_px = (
            float(ord_info.get("avgPrice", 0.0) or 0.0)
            or float(ord_info.get("price", 0.0) or 0.0)
            or pending.placed_entry_price
            or sig.entry_price
        )
        upd_ms = int(ord_info.get("updateTime", 0) or 0)
        ord_ms = int(
            ord_info.get("time", 0)
            or pending.order_created_ms
            or (int(pending.placed_at.timestamp() * 1000) if pending.placed_at else 0)
        )
        opened_dt = datetime.fromtimestamp(upd_ms / 1000.0, tz=timezone.utc) if upd_ms > 0 else None
        pos = self.adapter.build_position_from_fill(
            symbol=sig.symbol,
            side=sig.side,
            strategy=sig.strategy,
            ai_mode=pending.ai_mode,
            regime=sig.regime,
            entry_type=sig.entry_type,
            fill_price=fill_px,
            executed_qty=exec_qty,
            leverage=pending.plan.leverage,
            stop_loss=sig.stop_loss,
            tp1_price=sig.tp1_price,
            tp2_price=sig.tp2_price,
            current_market_price=cur_px,
            opened_at=opened_dt,
            order_created_ms=ord_ms,
        )
        self.adapter.place_protective_orders(pos, meta)
        self._record_opened_position(pos, sig, pending.risk_mult, pending.trail_mult, pending.ai_decision, df_sym)

    def _process_pending_order(
        self,
        mids: Dict[str, float],
        datasets: Dict[str, object],
        now: datetime,
        equity: float,
    ) -> None:
        pending = self.pending_order
        if pending is None:
            return
        sig = pending.signal
        cur_px = mids.get(sig.symbol, sig.entry_price)
        df_sym = datasets.get(sig.symbol)
        df_frame = df_sym if isinstance(df_sym, pd.DataFrame) else None

        if isinstance(self.adapter, BinanceFuturesAdapter) and pending.exchange_order_id is not None:
            if self.kill_switch or self.is_paused:
                try:
                    cancel_resp = self.adapter.cancel_order(sig.symbol, pending.exchange_order_id)
                except BinanceAPIError as exc:
                    cancel_resp = {} if exc.code == -2011 else {"executedQty": 0}
                exec_qty = float((cancel_resp or {}).get("executedQty", 0.0) or 0.0)
                if exec_qty > 0:
                    self._adopt_filled_binance_order(pending, cancel_resp, cur_px, df_frame)
                self.pending_order = None
                return

            try:
                ord_info = self.adapter.get_order(sig.symbol, pending.exchange_order_id)
            except BinanceAPIError as exc:
                if exc.code == -2011:
                    self.pending_order = None
                    return
                raise

            st = str(ord_info.get("status", "")).upper()
            exec_qty = float(ord_info.get("executedQty", 0.0) or 0.0)
            if st == "FILLED" and exec_qty > 0:
                self._adopt_filled_binance_order(pending, ord_info, cur_px, df_frame)
                self.pending_order = None
            elif st in ("CANCELED", "EXPIRED", "REJECTED"):
                if exec_qty > 0:
                    self._adopt_filled_binance_order(pending, ord_info, cur_px, df_frame)
                self.pending_order = None
            elif st == "PARTIALLY_FILLED" and exec_qty > 0:
                final_info = ord_info
                try:
                    cancel_resp = self.adapter.cancel_order(sig.symbol, pending.exchange_order_id)
                    if float(cancel_resp.get("executedQty", 0.0) or 0.0) >= exec_qty:
                        final_info = cancel_resp
                except BinanceAPIError as exc:
                    if exc.code == -2011:
                        final_info = self.adapter.get_order(sig.symbol, pending.exchange_order_id)
                    else:
                        logger.warning(
                            "Failed canceling remainder of partial GTX order %s: %s",
                            pending.exchange_order_id,
                            exc,
                        )
                self._adopt_filled_binance_order(pending, final_info, cur_px, df_frame)
                self.pending_order = None
            elif now >= pending.expires_at:
                try:
                    cancel_resp = self.adapter.cancel_order(sig.symbol, pending.exchange_order_id)
                    c_qty = float(cancel_resp.get("executedQty", 0.0) or 0.0)
                    if c_qty > 0:
                        self._adopt_filled_binance_order(pending, cancel_resp, cur_px, df_frame)
                except BinanceAPIError as exc:
                    if exc.code == -2011:
                        latest = self.adapter.get_order(sig.symbol, pending.exchange_order_id)
                        if float(latest.get("executedQty", 0.0) or 0.0) > 0:
                            self._adopt_filled_binance_order(pending, latest, cur_px, df_frame)
                    else:
                        logger.warning("Failed expiring Binance GTX order %s: %s", pending.exchange_order_id, exc)
                logger.info(
                    "Pending Binance GTX expired: %s %s orderId=%s",
                    sig.symbol,
                    sig.side.value,
                    pending.exchange_order_id,
                )
                self.pending_order = None
            return

        if self.kill_switch or self.is_paused:
            self.pending_order = None
            return

        wick_low = cur_px
        wick_high = cur_px
        if df_frame is not None and not df_frame.empty:
            after = df_frame[df_frame["open_time_ms"] > pending.created_bar_ms]
            if not after.empty:
                wick_low = min(wick_low, float(after["low"].min()))
                wick_high = max(wick_high, float(after["high"].max()))

        filled = (
            (sig.side == Side.LONG and wick_low <= sig.entry_price)
            or (sig.side == Side.SHORT and wick_high >= sig.entry_price)
        )
        if filled:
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
            if can_open:
                self._execute_open(
                    sig,
                    pending.plan,
                    pending.ai_mode,
                    cur_px,
                    pending.risk_mult,
                    pending.trail_mult,
                    pending.ai_decision,
                    df_frame,
                )
            else:
                logger.info("Pending MAKER_LIMIT skipped on fill (%s): %s %s", reason, sig.symbol, sig.side.value)
            self.pending_order = None
        elif now >= pending.expires_at:
            logger.info(
                "Pending MAKER_LIMIT expired unfilled: %s %s @ %.4f",
                sig.symbol,
                sig.side.value,
                sig.entry_price,
            )
            self.pending_order = None

    def _execute_open(
        self,
        signal: Signal,
        plan: PositionSizePlan,
        ai_mode: str,
        cur_px: float,
        risk_mult: float,
        trail_mult: float,
        ai_decision: Optional[AIDecision],
        df_sym: Optional[pd.DataFrame],
    ) -> Optional[Position]:
        pos = self.adapter.open_position(signal, plan, ai_mode, cur_px)
        if pos is None:
            return None
        return self._record_opened_position(pos, signal, risk_mult, trail_mult, ai_decision, df_sym)

    def run_cycle(self) -> None:
        now = datetime.now(timezone.utc)
        today = now.strftime("%Y-%m-%d")
        equity = self._effective_equity()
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
                last_regime=self.regime_map.get(self.settings.symbols[0], Regime.RANGING).value,
            )
        mids = self.public.fetch_all_mids()
        asset_ctxs = self.public.fetch_asset_contexts()
        datasets = self._fetch_datasets()

        now_ms = int(now.timestamp() * 1000)
        is_rule_only = self.ai_mode == AIMode.RULE_ONLY.value
        need_regime_persist = (time.time() - self.last_regime_refresh_ts) >= self.settings.regime_refresh_minutes * 60
        if is_rule_only:
            for sym, df in datasets.items():
                if not isinstance(df, pd.DataFrame) or len(df) < 5:
                    continue
                c_idx = self._latest_closed_index(df, now_ms)
                if c_idx is None:
                    c_idx = len(df) - 2
                row = df.iloc[c_idx]
                reg = detect_rule_regime_from_row(row)
                self.regime_map[sym] = reg
                if need_regime_persist:
                    self.store.record_regime(
                        RegimeSnapshot(
                            symbol=sym,
                            regime=reg,
                            confidence=0.70,
                            summary_th="ประเมินตามกฎ EMA/ATR อัตโนมัติ (RULE_ONLY)",
                            source="RULE_PROXY",
                            metrics={
                                "timeframe": self.settings.timeframe,
                                "spread_1d_pct": round(float(row.get("trend_spread_1d", 0.0) or 0.0) * 100, 3),
                                "spread_4h_pct": round(float(row.get("trend_spread_4h", 0.0) or 0.0) * 100, 3),
                                "adx4h": round(float(row.get("adx14_4h", 0.0) or 0.0), 1),
                                "adx1d": round(float(row.get("adx14_1d", 0.0) or 0.0), 1),
                            },
                        )
                    )
            if need_regime_persist:
                self.last_regime_refresh_ts = time.time()
        elif need_regime_persist:
            for sym, df in datasets.items():
                if not isinstance(df, pd.DataFrame) or len(df) < 5:
                    continue
                c_idx = self._latest_closed_index(df, now_ms)
                row = df.iloc[c_idx if c_idx is not None else len(df) - 2]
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

        if self.pending_order is not None and self.active_position is None:
            self._process_pending_order(mids, datasets, now, equity)

        if self.active_position is not None:
            sym = self.active_position.symbol
            cur_px = mids.get(sym, self.active_position.entry_price)
            self.active_position.current_price = cur_px
            df_sym = datasets.get(sym)
            if isinstance(self.adapter, PaperAdapter):
                self._manage_paper_position(
                    cur_px,
                    df_sym if isinstance(df_sym, pd.DataFrame) else None,
                    now,
                )
            elif isinstance(self.adapter, BinanceFuturesAdapter):
                self._manage_binance_position(
                    cur_px,
                    df_sym if isinstance(df_sym, pd.DataFrame) else None,
                    now,
                )
            elif self.settings.time_stop_minutes > 0 and now >= self.active_position.time_stop_at:
                self._close_active_position(cur_px, "TIME_STOP")

        for ev in self.shadow.evaluate_due(datasets):
            if ev.source == "BANDIT_DEMOTED":
                self.bandit.record_shadow(ev.strategy, ev.hypothetical_net_pnl)
            else:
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

        sync_closed = self._find_synchronized_closed_indices(datasets, now_ms)
        if sync_closed is None:
            return
        closed_ms, closed_idx_map = sync_closed
        if closed_ms <= self.last_processed_bar_ms:
            return
        self.last_processed_bar_ms = closed_ms

        if self.pending_order is not None:
            logger.info("Skip scan (PENDING_MAKER_ORDER) | venue=%s | Equity=$%.2f", self.settings.exchange_venue, equity)
            return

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

        rows_for_gate = {s: datasets[s].iloc[closed_idx_map[s]] for s in self.settings.symbols}
        eligible_syms = filter_eligible_symbols_at_rows(rows_for_gate, self.regime_map, self.settings)
        eligible_set = set(eligible_syms)

        candidates = []
        for sym in self.settings.symbols:
            if sym not in eligible_set:
                continue
            df = datasets[sym]
            regime = self.regime_map.get(sym, Regime.RANGING)
            if regime == Regime.HIGH_RISK:
                continue
            for strat in select_strategies_for_regime(regime, self.settings.active_strategies):
                sig = strat.generate_signal(df, closed_idx_map[sym], sym, regime, self.settings)
                if sig is not None:
                    if self.adaptive_mode != "STATIC":
                        w = self.bandit.get_weight(sig.strategy)
                        if w <= 0.0:
                            self.shadow.enqueue(None, sig, source="BANDIT_DEMOTED")
                            logger.info("Bandit shadow-only queued %s (%s) for recovery audit", sym, sig.strategy)
                            continue
                        sig.score *= w
                    candidates.append(sig)

        if not candidates:
            logger.info(
                "Cycle clean — no signal | venue=%s tf=%s adaptive=%s TopK=%s | Equity=$%.2f | Regimes=%s",
                self.settings.exchange_venue,
                self.settings.timeframe,
                self.adaptive_mode,
                eligible_syms,
                equity,
                {k: v.value for k, v in self.regime_map.items()},
            )
            return

        best: Signal = max(candidates, key=lambda s: s.score)
        meta = self.meta_map.get(best.symbol)
        if meta is None:
            return

        # Layer 1 & 2: Strategy-aware Bounded Adaptive Volatility + Drawdown Sizing
        base_sl_atr, base_tp1_rr, base_trail_atr = self._strategy_defaults(best.strategy)
        orig_sl_dist = abs(best.entry_price - best.stop_loss)
        orig_rr = (
            abs(best.tp1_price - best.entry_price) / orig_sl_dist
            if orig_sl_dist > 0
            else base_tp1_rr
        )
        min_dist = best.entry_price * self.settings.min_sl_pct_for(best.symbol)
        max_dist = best.entry_price * self.settings.effective_max_sl_pct()

        risk_mult = 1.0
        sl_adj = 1.0
        trail_mult = (
            self.settings.runner_trail_atr_mult
            if (self.adaptive_mode == "STATIC" and self.settings.runner_trail_atr_mult > 0)
            else base_trail_atr
        )
        sym_df = datasets[best.symbol]
        last_row = sym_df.iloc[closed_idx_map[best.symbol]]
        atr_val = float(last_row.get("atr14", 0.0) or 0.0)
        if self.adaptive_mode != "STATIC":
            atr_rank = float(last_row.get("atr_pct_rank_4h", last_row.get("atr_pct_rank_1h", 0.5)) or 0.5)
            recent_wr = (sum(self.recent_outcomes) / len(self.recent_outcomes)) if len(self.recent_outcomes) >= 4 else None
            adj = self.scaler.evaluate(
                drawdown_pct=dd_pct,
                consec_losses=self.consec_losses,
                atr_pct_rank=atr_rank,
                recent_win_rate=recent_wr,
            )
            risk_mult = adj.risk_mult
            sl_adj = adj.sl_mult_adj
            trail_mult = base_trail_atr * adj.trail_mult_adj
            sl_dist = max(min_dist, min(max_dist, orig_sl_dist * sl_adj))
            if best.side == Side.LONG:
                best.stop_loss = best.entry_price - sl_dist
                best.tp1_price = best.entry_price + orig_rr * sl_dist
            else:
                best.stop_loss = best.entry_price + sl_dist
                best.tp1_price = best.entry_price - orig_rr * sl_dist
            logger.info("AdaptiveScaler: %s (risk_mult=%.2f, sl_adj=%.2f)", adj.reason_th, risk_mult, adj.sl_mult_adj)

        # Layer 3: Tactical AI Trader Plan (bounded parameters inside safety rails)
        ai_decision: Optional[AIDecision] = None
        if self.ai_mode == AIMode.AI_HYBRID.value:
            ctx = asset_ctxs.get(best.symbol, {})
            plan_ai = self.tactical.evaluate(
                best,
                default_sl_atr=round(base_sl_atr * sl_adj, 2),
                default_tp1_rr=round(orig_rr, 2),
                default_trail_atr=round(trail_mult, 2),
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
                self.shadow.enqueue(dec_id, best, source="AI_REJECT")
                self.tg.send(
                    f"🧠 <b>AI ข้ามสัญญาณ</b> [{html.escape(self.settings.exchange_venue)}] "
                    f"{html.escape(best.symbol)} {html.escape(best.side.value)}\n"
                    f"เหตุผล: {html.escape(plan_ai.thesis_th)}"
                )
                return
            risk_mult = max(0.35, min(1.25, risk_mult * plan_ai.risk_multiplier))
            trail_mult = plan_ai.trail_atr_mult
            if self.adaptive_mode != "STATIC" and atr_val > 0:
                ai_sl_dist = max(min_dist, min(max_dist, plan_ai.sl_atr_mult * atr_val))
                if best.side == Side.LONG:
                    best.stop_loss = best.entry_price - ai_sl_dist
                    best.tp1_price = best.entry_price + plan_ai.tp1_rr * ai_sl_dist
                else:
                    best.stop_loss = best.entry_price + ai_sl_dist
                    best.tp1_price = best.entry_price - plan_ai.tp1_rr * ai_sl_dist

        plan, size_status = self.risk.compute_position_size(best, equity, meta, risk_mult=risk_mult)
        if plan is None:
            logger.info("Signal rejected by RiskManager: %s", size_status)
            return

        cur_px = mids.get(best.symbol, best.entry_price)
        if isinstance(self.adapter, BinanceFuturesAdapter) and best.entry_type == EntryType.MAKER_LIMIT:
            order_resp = self.adapter.place_maker_entry_order(best, plan)
            status_ord = str(order_resp.get("status", "")).upper()
            exec_qty = float(order_resp.get("executedQty", 0.0) or 0.0)
            if status_ord == "FILLED" and exec_qty > 0:
                fill_px = (
                    float(order_resp.get("avgPrice", 0.0) or 0.0)
                    or float(order_resp.get("price", 0.0) or 0.0)
                    or best.entry_price
                )
                ord_ms = int(order_resp.get("time", 0) or order_resp.get("updateTime", 0) or int(now.timestamp() * 1000))
                upd_ms = int(order_resp.get("updateTime", 0) or 0)
                opened_dt = datetime.fromtimestamp(upd_ms / 1000.0, tz=timezone.utc) if upd_ms > 0 else None
                pos = self.adapter.build_position_from_fill(
                    symbol=best.symbol,
                    side=best.side,
                    strategy=best.strategy,
                    ai_mode=self.ai_mode,
                    regime=best.regime,
                    entry_type=best.entry_type,
                    fill_price=fill_px,
                    executed_qty=exec_qty,
                    leverage=plan.leverage,
                    stop_loss=best.stop_loss,
                    tp1_price=best.tp1_price,
                    tp2_price=best.tp2_price,
                    current_market_price=cur_px,
                    opened_at=opened_dt,
                    order_created_ms=ord_ms,
                )
                self.adapter.place_protective_orders(pos, meta)
                self._record_opened_position(pos, best, risk_mult, trail_mult, ai_decision, sym_df)
            elif status_ord in ("NEW", "PARTIALLY_FILLED") and order_resp.get("orderId") is not None:
                bar_minutes = {"5m": 5, "15m": 15, "1h": 60}.get(self.settings.timeframe, 60)
                expires_at = now + timedelta(minutes=bar_minutes * max(1, best.ttl_bars))
                placed_px = float(order_resp.get("price", 0.0) or best.entry_price)
                ord_ms = int(order_resp.get("time", 0) or int(now.timestamp() * 1000))
                pending_obj = PendingMakerOrder(
                    signal=best,
                    plan=plan,
                    ai_mode=self.ai_mode,
                    risk_mult=risk_mult,
                    trail_mult=trail_mult,
                    ai_decision=ai_decision,
                    created_bar_ms=int(last_row["open_time_ms"]),
                    expires_at=expires_at,
                    exchange_order_id=int(order_resp["orderId"]),
                    placed_entry_price=placed_px,
                    placed_at=now,
                    order_created_ms=ord_ms,
                )
                if status_ord == "PARTIALLY_FILLED" and exec_qty > 0:
                    final_info = order_resp
                    try:
                        cancel_resp = self.adapter.cancel_order(best.symbol, int(order_resp["orderId"]))
                        if float(cancel_resp.get("executedQty", 0.0) or 0.0) >= exec_qty:
                            final_info = cancel_resp
                    except BinanceAPIError as exc:
                        if exc.code == -2011:
                            final_info = self.adapter.get_order(best.symbol, int(order_resp["orderId"]))
                        else:
                            logger.warning("Failed canceling immediate partial GTX %s: %s", order_resp["orderId"], exc)
                    self._adopt_filled_binance_order(pending_obj, final_info, cur_px, sym_df)
                else:
                    self.pending_order = pending_obj
                    logger.info(
                        "Tracking live Binance GTX order: %s %s orderId=%s px=%.4f (expires=%s)",
                        best.symbol,
                        best.side.value,
                        order_resp["orderId"],
                        placed_px,
                        expires_at.isoformat(),
                    )
            return

        if isinstance(self.adapter, PaperAdapter) and best.entry_type == EntryType.MAKER_LIMIT:
            crossed_now = (
                (best.side == Side.LONG and cur_px <= best.entry_price)
                or (best.side == Side.SHORT and cur_px >= best.entry_price)
            )
            if not crossed_now:
                bar_minutes = {"5m": 5, "15m": 15, "1h": 60}.get(self.settings.timeframe, 60)
                expires_at = now + timedelta(minutes=bar_minutes * max(1, best.ttl_bars))
                self.pending_order = PendingMakerOrder(
                    signal=best,
                    plan=plan,
                    ai_mode=self.ai_mode,
                    risk_mult=risk_mult,
                    trail_mult=trail_mult,
                    ai_decision=ai_decision,
                    created_bar_ms=int(last_row["open_time_ms"]),
                    expires_at=expires_at,
                )
                logger.info(
                    "Queued pending MAKER_LIMIT: %s %s @ %.4f (cur=%.4f, expires=%s)",
                    best.symbol,
                    best.side.value,
                    best.entry_price,
                    cur_px,
                    expires_at.isoformat(),
                )
                return

        self._execute_open(
            best,
            plan,
            self.ai_mode,
            cur_px,
            risk_mult,
            trail_mult,
            ai_decision,
            sym_df,
        )

    def _manage_paper_position(
        self,
        cur_px: float,
        df_sym: Optional[pd.DataFrame],
        now: datetime,
    ) -> None:
        pos = self.active_position
        if pos is None:
            return
        meta = self.meta_map[pos.symbol]
        trail_mult = self.active_trail_mult
        be_pct = self.settings.be_fee_buffer_pct * 100.0
        if pos.side.value == "LONG":
            if cur_px <= pos.stop_loss:
                self._close_active_position(cur_px, "BE_STOP" if pos.tp1_filled else "SL")
            elif not pos.tp1_filled and cur_px >= pos.tp1_price:
                qty_tp1 = pos.qty_initial * self.settings.tp1_close_ratio
                self.adapter.apply_partial_tp1(pos, pos.tp1_price, qty_tp1)
                self.adapter.move_stop_loss(pos, pos.entry_price * (1.0 + self.settings.be_fee_buffer_pct), meta)
                self.store.update_position(pos, status="OPEN")
                self.tg.send(
                    f"🎯 <b>TP1 สำเร็จ!</b> {html.escape(pos.symbol)} เลื่อน SL กันทุน +{be_pct:.2f}% + ATR Trail"
                )
            elif pos.tp1_filled and cur_px >= pos.tp2_price:
                self._close_active_position(pos.tp2_price, "TP2")
            elif self.settings.time_stop_minutes > 0 and now >= pos.time_stop_at:
                self._close_active_position(cur_px, "TIME_STOP")
            elif pos.tp1_filled and trail_mult > 0 and df_sym is not None and len(df_sym) >= 2:
                c_idx = self._latest_closed_index(df_sym, int(now.timestamp() * 1000))
                if c_idx is None:
                    c_idx = len(df_sym) - 2
                closed_row = df_sym.iloc[c_idx]
                closed_ms = int(closed_row["close_time_ms"])
                atr_val = float(closed_row.get("atr14", 0.0) or 0.0)
                if (
                    atr_val > 0
                    and closed_ms > self.last_trail_bar_ms
                    and closed_ms >= int(pos.opened_at.timestamp() * 1000)
                ):
                    self.last_trail_bar_ms = closed_ms
                    candidate_sl = float(closed_row["high"]) - trail_mult * atr_val
                    if candidate_sl > pos.stop_loss and candidate_sl < cur_px:
                        self.adapter.move_stop_loss(pos, candidate_sl, meta)
                        self.store.update_position(pos, status="OPEN")
        else:
            if cur_px >= pos.stop_loss:
                self._close_active_position(cur_px, "BE_STOP" if pos.tp1_filled else "SL")
            elif not pos.tp1_filled and cur_px <= pos.tp1_price:
                qty_tp1 = pos.qty_initial * self.settings.tp1_close_ratio
                self.adapter.apply_partial_tp1(pos, pos.tp1_price, qty_tp1)
                self.adapter.move_stop_loss(pos, pos.entry_price * (1.0 - self.settings.be_fee_buffer_pct), meta)
                self.store.update_position(pos, status="OPEN")
                self.tg.send(
                    f"🎯 <b>TP1 สำเร็จ!</b> {html.escape(pos.symbol)} เลื่อน SL กันทุน +{be_pct:.2f}% + ATR Trail"
                )
            elif pos.tp1_filled and cur_px <= pos.tp2_price:
                self._close_active_position(pos.tp2_price, "TP2")
            elif self.settings.time_stop_minutes > 0 and now >= pos.time_stop_at:
                self._close_active_position(cur_px, "TIME_STOP")
            elif pos.tp1_filled and trail_mult > 0 and df_sym is not None and len(df_sym) >= 2:
                c_idx = self._latest_closed_index(df_sym, int(now.timestamp() * 1000))
                if c_idx is None:
                    c_idx = len(df_sym) - 2
                closed_row = df_sym.iloc[c_idx]
                closed_ms = int(closed_row["close_time_ms"])
                atr_val = float(closed_row.get("atr14", 0.0) or 0.0)
                if (
                    atr_val > 0
                    and closed_ms > self.last_trail_bar_ms
                    and closed_ms >= int(pos.opened_at.timestamp() * 1000)
                ):
                    self.last_trail_bar_ms = closed_ms
                    candidate_sl = float(closed_row["low"]) + trail_mult * atr_val
                    if candidate_sl < pos.stop_loss and candidate_sl > cur_px:
                        self.adapter.move_stop_loss(pos, candidate_sl, meta)
                        self.store.update_position(pos, status="OPEN")

    def _manage_binance_position(
        self,
        cur_px: float,
        df_sym: Optional[pd.DataFrame],
        now: datetime,
    ) -> None:
        pos = self.active_position
        if pos is None or not isinstance(self.adapter, BinanceFuturesAdapter):
            return
        meta = self.meta_map[pos.symbol]
        trail_mult = self.active_trail_mult
        be_pct = self.settings.be_fee_buffer_pct * 100.0

        live_qty, _live_entry = self.adapter.get_live_position_qty(pos.symbol, pos.side)
        if live_qty <= 1e-12:
            self.adapter.cancel_all_orders(pos.symbol)
            close_count = self.adapter.reconcile_position_fills(pos, expect_close=True)
            avg_exit = (
                pos.exit_weighted_sum / pos.exit_qty_sum
                if pos.exit_qty_sum > 0
                else cur_px
            )
            if (pos.side == Side.LONG and avg_exit >= pos.tp2_price * 0.9985) or (
                pos.side == Side.SHORT and avg_exit <= pos.tp2_price * 1.0015
            ):
                reason = "TP2"
            elif (
                not pos.tp1_filled
                and (
                    (pos.side == Side.LONG and avg_exit >= pos.tp1_price * 0.9985)
                    or (pos.side == Side.SHORT and avg_exit <= pos.tp1_price * 1.0015)
                )
            ):
                pos.tp1_filled = True
                reason = "TP1"
            elif pos.tp1_filled or pos.be_moved:
                if pos.side == Side.LONG:
                    be_ref = pos.entry_price * (1.0 + self.settings.be_fee_buffer_pct * 1.5)
                    reason = "TRAIL_STOP" if pos.stop_loss > be_ref else "BE_STOP"
                else:
                    be_ref = pos.entry_price * (1.0 - self.settings.be_fee_buffer_pct * 1.5)
                    reason = "TRAIL_STOP" if pos.stop_loss < be_ref else "BE_STOP"
            else:
                reason = "SL"

            if close_count == 0 and pos.qty_remaining > 0:
                if reason == "TP2":
                    fb_px = pos.tp2_price
                elif reason == "TP1":
                    fb_px = pos.tp1_price
                elif reason in ("SL", "BE_STOP", "TRAIL_STOP"):
                    fb_px = pos.stop_loss
                else:
                    fb_px = cur_px
                qty_fb = pos.qty_remaining
                gross_fb = (
                    (fb_px - pos.entry_price)
                    if pos.side == Side.LONG
                    else (pos.entry_price - fb_px)
                ) * qty_fb
                maker_fee, taker_fee, _ = self.settings.effective_fee_profile()
                exit_fee_rate = maker_fee if reason in ("TP1", "TP2") else taker_fee
                pos.realized_gross_pnl += gross_fb
                pos.fees_paid_usd += qty_fb * fb_px * exit_fee_rate
                pos.exit_weighted_sum += fb_px * qty_fb
                pos.exit_qty_sum += qty_fb
                pos.qty_remaining = 0.0
                logger.warning(
                    "Exchange close for %s had 0 userTrades after retry; applied fallback exit=%s @ %.4f",
                    pos.symbol,
                    reason,
                    fb_px,
                )

            self._finalize_closed_position(pos, reason, cur_px)
            return

        if not pos.tp1_filled:
            tp1_gone = False
            if live_qty < pos.qty_initial - 1e-9:
                try:
                    open_orders = self.adapter.get_open_orders(pos.symbol)
                    tp1_gone = not any(
                        str(o.get("clientOrderId", "")).startswith("hbot_tp1_") for o in open_orders
                    )
                except Exception as exc:
                    logger.warning("get_open_orders warning during TP1 check on %s: %s", pos.symbol, exc)
            if live_qty < pos.qty_initial * 0.85 or tp1_gone:
                pos.qty_remaining = live_qty
                pos.tp1_filled = True
                be_sl = (
                    pos.entry_price * (1.0 + self.settings.be_fee_buffer_pct)
                    if pos.side == Side.LONG
                    else pos.entry_price * (1.0 - self.settings.be_fee_buffer_pct)
                )
                self.adapter.move_stop_loss(pos, be_sl, meta)
                if pos.qty_remaining <= 1e-12:
                    self._finalize_closed_position(pos, "BE_STOP", cur_px)
                    return
                self.store.update_position(pos, status="OPEN")
                self.tg.send(
                    f"🎯 <b>TP1 สำเร็จ!</b> [BINANCE] {html.escape(pos.symbol)} เลื่อน SL กันทุน +{be_pct:.2f}% + ATR Trail"
                )
                return

        if self.settings.time_stop_minutes > 0 and now >= pos.time_stop_at:
            self._close_active_position(cur_px, "TIME_STOP")
            return

        if pos.tp1_filled and trail_mult > 0 and df_sym is not None and len(df_sym) >= 2:
            c_idx = self._latest_closed_index(df_sym, int(now.timestamp() * 1000))
            if c_idx is None:
                c_idx = len(df_sym) - 2
            closed_row = df_sym.iloc[c_idx]
            closed_ms = int(closed_row["close_time_ms"])
            atr_val = float(closed_row.get("atr14", 0.0) or 0.0)
            if (
                atr_val > 0
                and closed_ms > self.last_trail_bar_ms
                and closed_ms >= int(pos.opened_at.timestamp() * 1000)
            ):
                self.last_trail_bar_ms = closed_ms
                min_step = (meta.tick_size or 0.0) * 0.5
                if pos.side == Side.LONG:
                    candidate_sl = round_price_to_tick(float(closed_row["high"]) - trail_mult * atr_val, meta)
                    if candidate_sl > pos.stop_loss + min_step and candidate_sl < cur_px:
                        self.adapter.move_stop_loss(pos, candidate_sl, meta)
                        if pos.qty_remaining <= 1e-12:
                            self._finalize_closed_position(pos, "TRAIL_STOP", cur_px)
                            return
                        self.store.update_position(pos, status="OPEN")
                else:
                    candidate_sl = round_price_to_tick(float(closed_row["low"]) + trail_mult * atr_val, meta)
                    if candidate_sl < pos.stop_loss - min_step and candidate_sl > cur_px:
                        self.adapter.move_stop_loss(pos, candidate_sl, meta)
                        if pos.qty_remaining <= 1e-12:
                            self._finalize_closed_position(pos, "TRAIL_STOP", cur_px)
                            return
                        self.store.update_position(pos, status="OPEN")

    def _finalize_closed_position(self, pos: Position, reason: str, fallback_exit_price: float) -> None:
        closed_at = datetime.now(timezone.utc)
        net = pos.realized_gross_pnl - pos.fees_paid_usd - pos.funding_paid_usd
        avg_exit = (
            pos.exit_weighted_sum / pos.exit_qty_sum
            if pos.exit_qty_sum > 0
            else fallback_exit_price
        )
        hold_mins = max(0.0, (closed_at - pos.opened_at).total_seconds() / 60.0)
        self.cumulative_net_pnl += net
        equity_after = self._effective_equity()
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
            f"{icon} <b>ปิดไม้ [{html.escape(self.settings.exchange_venue.upper())}] "
            f"{html.escape(pos.symbol)} {html.escape(pos.side.value)}</b> ({html.escape(reason)})\n"
            f"สุทธิ: <b>{net:+.2f} USD</b> (Fee ${pos.fees_paid_usd:.3f})\n"
            f"ถือ: {hold_mins:.1f} นาที | Equity: ${equity_after:.2f}"
        )
        self.active_position = None

    def _close_active_position(self, price: float, reason: str) -> None:
        pos = self.active_position
        if pos is None:
            return
        self.adapter.close_position_market(pos, price, reason)
        self._finalize_closed_position(pos, reason, price)


def main() -> None:
    parser = argparse.ArgumentParser(description="Multi-Venue Adaptive Trader Bot Runner")
    parser.add_argument("--venue", choices=["hyperliquid", "lighter", "binance"], default=None)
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

    cap_note = f" (cap=${settings.equity_cap_usd:.2f})" if settings.equity_cap_usd > 0 else ""
    logger.info(
        "Starting hbot loop | venue=%s | mode=%s | tf=%s | ai=%s | adaptive=%s | equity=$%.2f%s",
        settings.exchange_venue,
        settings.exchange_mode,
        settings.timeframe,
        runner.ai_mode,
        runner.adaptive_mode,
        runner._effective_equity(),
        cap_note,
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
