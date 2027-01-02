from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from hbot.config import Settings
from hbot.models import AIDecision, Position, RegimeSnapshot, ShadowEval, TradeRecord

logger = logging.getLogger(__name__)


class SupabaseStore:
    """Syncs bot telemetry, trades, AI logs, shadow audits, and control commands with Supabase Pro."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.owner_id = settings.bot_owner_id
        self.client = None
        if settings.supabase_url and settings.supabase_service_role_key and self.owner_id:
            try:
                from supabase import create_client

                self.client = create_client(settings.supabase_url, settings.supabase_service_role_key)
            except Exception as exc:  # pragma: no cover
                logger.warning("Supabase client init failed (running local-only): %s", exc)

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def fetch_config(self) -> Optional[Dict[str, Any]]:
        if not self.enabled:
            return None
        try:
            resp = (
                self.client.table("bot_config")
                .select("*")
                .eq("owner_id", self.owner_id)
                .maybe_single()
                .execute()
            )
            return resp.data
        except Exception as exc:
            logger.warning("fetch_config failed: %s", exc)
            return None

    def update_config(self, patch: Dict[str, Any]) -> None:
        if not self.enabled:
            return
        try:
            self.client.table("bot_config").update(patch).eq("owner_id", self.owner_id).execute()
        except Exception as exc:
            logger.warning("update_config failed: %s", exc)

    def upsert_heartbeat(
        self,
        *,
        status: str,
        exchange_mode: str,
        ai_mode: str,
        current_equity: float,
        open_positions_count: int,
        last_regime: str,
        last_error: Optional[str] = None,
    ) -> None:
        if not self.enabled:
            return
        try:
            self.client.table("bot_heartbeat").upsert(
                {
                    "owner_id": self.owner_id,
                    "bot_instance": self.settings.bot_instance,
                    "status": status,
                    "exchange_mode": exchange_mode,
                    "ai_mode": ai_mode,
                    "current_equity": round(current_equity, 4),
                    "open_positions_count": open_positions_count,
                    "last_regime": last_regime,
                    "last_error": last_error,
                    "last_seen_at": datetime.now(timezone.utc).isoformat(),
                },
                on_conflict="owner_id,bot_instance",
            ).execute()
        except Exception as exc:
            logger.warning("upsert_heartbeat failed: %s", exc)

    def record_regime(self, snap: RegimeSnapshot) -> None:
        if not self.enabled:
            return
        try:
            self.client.table("regime_snapshots").insert(
                {
                    "owner_id": self.owner_id,
                    "symbol": snap.symbol,
                    "regime": snap.regime.value,
                    "confidence": round(snap.confidence, 4),
                    "source": snap.source,
                    "summary_th": snap.summary_th,
                    "metrics_json": snap.metrics,
                }
            ).execute()
        except Exception as exc:
            logger.warning("record_regime failed: %s", exc)

    def insert_position(self, pos: Position) -> Optional[int]:
        if not self.enabled:
            return None
        try:
            resp = self.client.table("positions").insert(
                {
                    "owner_id": self.owner_id,
                    "symbol": pos.symbol,
                    "side": pos.side.value,
                    "strategy": pos.strategy,
                    "ai_mode": pos.ai_mode.value,
                    "entry_price": pos.entry_price,
                    "current_price": pos.current_price or pos.entry_price,
                    "qty_initial": pos.qty_initial,
                    "qty_remaining": pos.qty_remaining,
                    "notional_usd": round(pos.notional_usd, 4),
                    "margin_usd": round(pos.margin_usd, 4),
                    "leverage": pos.leverage,
                    "stop_loss": pos.stop_loss,
                    "tp1_price": pos.tp1_price,
                    "tp2_price": pos.tp2_price,
                    "tp1_filled": pos.tp1_filled,
                    "be_moved": pos.be_moved,
                    "status": "OPEN",
                    "opened_at": pos.opened_at.isoformat(),
                    "time_stop_at": pos.time_stop_at.isoformat(),
                }
            ).execute()
            if resp.data:
                pos.db_id = int(resp.data[0]["id"])
                return pos.db_id
        except Exception as exc:
            logger.warning("insert_position failed: %s", exc)
        return None

    def update_position(self, pos: Position, status: str = "OPEN") -> None:
        if not self.enabled or pos.db_id is None:
            return
        try:
            payload: Dict[str, Any] = {
                "current_price": pos.current_price,
                "qty_remaining": pos.qty_remaining,
                "stop_loss": pos.stop_loss,
                "tp1_filled": pos.tp1_filled,
                "be_moved": pos.be_moved,
                "status": status,
            }
            if status == "CLOSED":
                payload["closed_at"] = datetime.now(timezone.utc).isoformat()
            self.client.table("positions").update(payload).eq("id", pos.db_id).execute()
        except Exception as exc:
            logger.warning("update_position failed: %s", exc)

    def insert_trade(self, trade: TradeRecord) -> Optional[int]:
        if not self.enabled:
            return None
        try:
            resp = self.client.table("trades").insert(
                {
                    "owner_id": self.owner_id,
                    "position_id": trade.position_id,
                    "symbol": trade.symbol,
                    "side": trade.side.value,
                    "strategy": trade.strategy,
                    "ai_mode": trade.ai_mode.value,
                    "regime": trade.regime,
                    "entry_price": trade.entry_price,
                    "avg_exit_price": trade.avg_exit_price,
                    "qty": trade.qty,
                    "notional_usd": round(trade.notional_usd, 4),
                    "gross_pnl": round(trade.gross_pnl, 6),
                    "fee_usd": round(trade.fee_usd, 6),
                    "funding_usd": round(trade.funding_usd, 6),
                    "net_pnl": round(trade.net_pnl, 6),
                    "pnl_pct_equity": round(trade.pnl_pct_equity, 6),
                    "exit_reason": trade.exit_reason,
                    "tp1_hit": trade.tp1_hit,
                    "hold_minutes": round(trade.hold_minutes, 2),
                    "opened_at": trade.opened_at.isoformat(),
                    "closed_at": trade.closed_at.isoformat(),
                }
            ).execute()
            if resp.data:
                trade.db_id = int(resp.data[0]["id"])
                return trade.db_id
        except Exception as exc:
            logger.warning("insert_trade failed: %s", exc)
        return None

    def insert_ai_decision(self, decision: AIDecision, executed: bool, trade_id: Optional[int] = None) -> Optional[int]:
        if not self.enabled:
            return None
        try:
            resp = self.client.table("ai_decisions").insert(
                {
                    "owner_id": self.owner_id,
                    "symbol": decision.symbol,
                    "side": decision.side.value,
                    "strategy": decision.strategy,
                    "regime": decision.regime,
                    "model_name": decision.model_name,
                    "decision": decision.decision,
                    "confidence": round(decision.confidence, 4),
                    "latency_ms": decision.latency_ms,
                    "reason_th": decision.reason_th,
                    "context_json": decision.context,
                    "executed": executed,
                    "trade_id": trade_id,
                }
            ).execute()
            if resp.data:
                decision.db_id = int(resp.data[0]["id"])
                return decision.db_id
        except Exception as exc:
            logger.warning("insert_ai_decision failed: %s", exc)
        return None

    def insert_shadow_eval(self, ev: ShadowEval) -> None:
        if not self.enabled or ev.ai_decision_id is None:
            return
        try:
            self.client.table("shadow_evaluations").insert(
                {
                    "owner_id": self.owner_id,
                    "ai_decision_id": ev.ai_decision_id,
                    "symbol": ev.symbol,
                    "side": ev.side.value,
                    "strategy": ev.strategy,
                    "entry_price": ev.entry_price,
                    "stop_loss": ev.stop_loss,
                    "tp1_price": ev.tp1_price,
                    "tp2_price": ev.tp2_price,
                    "hypothetical_exit_price": ev.hypothetical_exit_price,
                    "hypothetical_exit_reason": ev.hypothetical_exit_reason,
                    "hypothetical_net_pnl": round(ev.hypothetical_net_pnl, 6),
                    "ai_was_right": ev.ai_was_right,
                }
            ).execute()
        except Exception as exc:
            logger.warning("insert_shadow_eval failed: %s", exc)

    def record_equity(self, equity_usd: float, daily_pnl_usd: float, drawdown_pct: float, open_positions: int) -> None:
        if not self.enabled:
            return
        try:
            self.client.table("equity_snapshots").insert(
                {
                    "owner_id": self.owner_id,
                    "equity_usd": round(equity_usd, 4),
                    "daily_pnl_usd": round(daily_pnl_usd, 4),
                    "drawdown_pct": round(drawdown_pct, 6),
                    "open_positions": open_positions,
                }
            ).execute()
        except Exception as exc:
            logger.warning("record_equity failed: %s", exc)

    def fetch_pending_commands(self) -> List[Dict[str, Any]]:
        if not self.enabled:
            return []
        try:
            resp = (
                self.client.table("bot_commands")
                .select("*")
                .eq("owner_id", self.owner_id)
                .eq("status", "PENDING")
                .order("created_at", desc=False)
                .limit(20)
                .execute()
            )
            return resp.data or []
        except Exception as exc:
            logger.warning("fetch_pending_commands failed: %s", exc)
            return []

    def resolve_command(self, cmd_id: int, status: str, result_text: str) -> None:
        if not self.enabled:
            return
        try:
            self.client.table("bot_commands").update(
                {
                    "status": status,
                    "result_text": result_text,
                    "processed_at": datetime.now(timezone.utc).isoformat(),
                }
            ).eq("id", cmd_id).execute()
        except Exception as exc:
            logger.warning("resolve_command failed: %s", exc)

    def fetch_heartbeat(self) -> Optional[Dict[str, Any]]:
        if not self.enabled:
            return None
        try:
            resp = (
                self.client.table("bot_heartbeat")
                .select("*")
                .eq("owner_id", self.owner_id)
                .eq("bot_instance", self.settings.bot_instance)
                .maybe_single()
                .execute()
            )
            return resp.data if resp else None
        except Exception as exc:
            logger.warning("fetch_heartbeat failed: %s", exc)
            return None

    def fetch_open_position(self) -> Optional[Dict[str, Any]]:
        if not self.enabled:
            return None
        try:
            resp = (
                self.client.table("positions")
                .select("*")
                .eq("owner_id", self.owner_id)
                .eq("status", "OPEN")
                .order("opened_at", desc=True)
                .limit(1)
                .maybe_single()
                .execute()
            )
            return resp.data if resp else None
        except Exception as exc:
            logger.warning("fetch_open_position failed: %s", exc)
            return None

    def fetch_recent_trades(self, limit: int = 50, since_iso: Optional[str] = None) -> List[Dict[str, Any]]:
        if not self.enabled:
            return []
        try:
            q = self.client.table("trades").select("*").eq("owner_id", self.owner_id)
            if since_iso and since_iso.strip():
                q = q.gte("closed_at", since_iso.strip())
            resp = q.order("closed_at", desc=True).limit(limit).execute()
            return list(reversed(resp.data or []))
        except Exception as exc:
            logger.warning("fetch_recent_trades failed: %s", exc)
            return []

    def fetch_peak_equity(self, since_iso: Optional[str] = None) -> Optional[float]:
        if not self.enabled:
            return None
        try:
            q = self.client.table("equity_snapshots").select("equity_usd").eq("owner_id", self.owner_id)
            if since_iso and since_iso.strip():
                q = q.gte("recorded_at", since_iso.strip())
            resp = q.order("equity_usd", desc=True).limit(1).execute()
            if resp.data:
                return float(resp.data[0]["equity_usd"])
            return None
        except Exception as exc:
            logger.warning("fetch_peak_equity failed: %s", exc)
            return None
