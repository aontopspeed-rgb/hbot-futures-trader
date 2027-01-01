from __future__ import annotations

import logging
import sys
import time

from hbot.adapters.binance import BinanceAPIError, BinanceFuturesAdapter
from hbot.config import Settings
from hbot.models import EntryType, PositionSizePlan, Regime, Side, Signal
from hbot.risk import floor_to_decimals, round_price_to_tick

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
for _noisy in ("httpx", "httpx2", "httpcore", "hpack"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)


def main() -> None:
    s = Settings()
    if s.exchange_venue != "binance" or s.exchange_mode != "testnet":
        raise SystemExit(
            f"ABORT: smoke test only runs with EXCHANGE_VENUE=binance and EXCHANGE_MODE=testnet "
            f"(got venue={s.exchange_venue}, mode={s.exchange_mode})"
        )

    adapter = BinanceFuturesAdapter(s, testnet=True)
    base_lower = adapter.base_url.lower()
    if "demo" not in base_lower and "testnet" not in base_lower:
        raise SystemExit(f"ABORT: refusing to run smoke test against non-demo URL: {adapter.base_url}")

    symbol = "SOL"
    existing_qty, _ = adapter.get_live_position_qty(symbol)
    if existing_qty > 0:
        raise SystemExit(f"ABORT: {symbol} already has an open position (qty={existing_qty}); refusing to interfere.")

    eq_before = adapter.get_equity()
    meta = adapter.get_meta()[symbol]
    mark_px = adapter.public_data.fetch_all_mids()[symbol]
    print(f"=== Binance Demo Smoke Test ({adapter.base_url}) ===")
    print(f"Equity before: ${eq_before:.2f} | {symbol} mark=${mark_px:.4f} | min_notional=${meta.min_notional:.2f}")

    # Phase A: Passive GTX Post-Only Limit Entry -> Query -> Cancel
    gtx_px = round_price_to_tick(mark_px * 0.90, meta)
    gtx_qty = max(meta.min_qty, floor_to_decimals(6.5 / gtx_px, meta.sz_decimals))
    sig_gtx = Signal(
        symbol=symbol,
        side=Side.LONG,
        strategy="smoke_test_gtx",
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.MAKER_LIMIT,
        entry_price=gtx_px,
        stop_loss=round_price_to_tick(gtx_px * 0.96, meta),
        tp1_price=round_price_to_tick(gtx_px * 1.04, meta),
        tp2_price=round_price_to_tick(gtx_px * 1.08, meta),
        score=1.0,
        reason="demo_smoke_test",
        timestamp_ms=int(time.time() * 1000),
    )
    plan_gtx = PositionSizePlan(
        symbol=symbol,
        side=Side.LONG,
        qty_total=gtx_qty,
        qty_tp1=gtx_qty,
        qty_tp2=0.0,
        notional_usd=gtx_qty * gtx_px,
        margin_usd=(gtx_qty * gtx_px) / 5,
        risk_usd=0.25,
        sl_pct=0.04,
        leverage=5,
    )
    ord_resp = adapter.place_maker_entry_order(sig_gtx, plan_gtx)
    ord_id = int(ord_resp["orderId"])
    status_placed = str(ord_resp.get("status", "")).upper()
    if status_placed != "NEW":
        raise RuntimeError(f"Expected GTX order status=NEW, got {status_placed}")
    ord_info = adapter.get_order(symbol, ord_id)
    print(f"[OK] Phase A GTX placed & queried: orderId={ord_id} status={ord_info.get('status')} px={ord_info.get('price')}")
    cancel_resp = adapter.cancel_order(symbol, ord_id)
    print(f"[OK] Phase A GTX canceled: orderId={ord_id} status={cancel_resp.get('status')}")

    # Phase B: MARKET -> Algo STOP_MARKET + TP1/TP2 reduceOnly -> move_stop_loss -> close -> userTrades reconcile
    qty_mkt = max(0.20, floor_to_decimals(12.5 / mark_px, meta.sz_decimals))
    qty_tp1 = floor_to_decimals(qty_mkt * s.tp1_close_ratio, meta.sz_decimals)
    qty_tp2 = floor_to_decimals(qty_mkt - qty_tp1, meta.sz_decimals)
    if qty_tp1 * mark_px < meta.min_notional or qty_tp2 * mark_px < meta.min_notional:
        qty_mkt = max(qty_mkt, floor_to_decimals((meta.min_notional * 2.6) / mark_px, meta.sz_decimals))
        qty_tp1 = floor_to_decimals(qty_mkt * s.tp1_close_ratio, meta.sz_decimals)
        qty_tp2 = floor_to_decimals(qty_mkt - qty_tp1, meta.sz_decimals)

    sig_mkt = Signal(
        symbol=symbol,
        side=Side.LONG,
        strategy="smoke_test_mkt",
        regime=Regime.TRENDING_UP,
        entry_type=EntryType.TAKER_MARKET,
        entry_price=mark_px,
        stop_loss=round_price_to_tick(mark_px * 0.96, meta),
        tp1_price=round_price_to_tick(mark_px * 1.04, meta),
        tp2_price=round_price_to_tick(mark_px * 1.08, meta),
        score=1.0,
        reason="demo_smoke_test",
        timestamp_ms=int(time.time() * 1000),
    )
    plan_mkt = PositionSizePlan(
        symbol=symbol,
        side=Side.LONG,
        qty_total=qty_mkt,
        qty_tp1=qty_tp1,
        qty_tp2=qty_tp2,
        notional_usd=qty_mkt * mark_px,
        margin_usd=(qty_mkt * mark_px) / 5,
        risk_usd=0.5,
        sl_pct=0.04,
        leverage=5,
    )

    pos = None
    try:
        pos = adapter.open_position(sig_mkt, plan_mkt, "RULE_ONLY", mark_px)
        if pos is None:
            raise RuntimeError("open_position returned None on MARKET smoke test")
        time.sleep(1.0)
        live_qty, live_entry = adapter.get_live_position_qty(symbol, Side.LONG)
        if live_qty <= 0:
            raise RuntimeError(f"Expected live {symbol} LONG position > 0, got {live_qty}")
        open_orders_before = adapter.get_open_orders(symbol)
        cids_before = [str(o.get("clientOrderId", "")) for o in open_orders_before]
        print(
            f"[OK] Phase B MARKET + protective placed: qty={live_qty} entry=${live_entry:.4f} "
            f"open_limit_orders={len(open_orders_before)} ids={[c[:9] for c in cids_before]}"
        )

        new_sl = round_price_to_tick(live_entry * 0.975, meta)
        adapter.move_stop_loss(pos, new_sl, meta)
        open_orders_after_move = adapter.get_open_orders(symbol)
        print(
            f"[OK] Phase B move_stop_loss -> ${pos.stop_loss:.4f} | "
            f"open_limit_orders_preserved={len(open_orders_after_move)}"
        )

        avg_exit = adapter.close_position_market(pos, mark_px, "SMOKE_TEST_DONE")
        net = pos.realized_gross_pnl - pos.fees_paid_usd - pos.funding_paid_usd
        print(
            f"[OK] Phase B closed & reconciled: avg_exit=${avg_exit:.4f} "
            f"gross=${pos.realized_gross_pnl:+.4f} fee=${pos.fees_paid_usd:.4f} net=${net:+.4f}"
        )
    except BinanceAPIError as exc:
        print(f"[ERROR] BinanceAPIError http={exc.status_code} code={exc.code} msg={exc.msg}", file=sys.stderr)
        raise
    finally:
        try:
            rem_qty, _ = adapter.get_live_position_qty(symbol)
            if rem_qty > 0 and pos is not None:
                adapter.close_position_market(pos, mark_px, "SMOKE_TEST_CLEANUP")
        finally:
            adapter.cancel_all_orders(symbol)

    time.sleep(0.5)
    final_qty, _ = adapter.get_live_position_qty(symbol)
    final_orders = adapter.get_open_orders(symbol)
    eq_after = adapter.get_equity()
    print(
        f"[OK] Cleanup verified: open_pos={final_qty} | open_orders={len(final_orders)} | "
        f"equity_after=${eq_after:.2f} (delta=${eq_after - eq_before:+.4f})"
    )
    if final_qty != 0.0 or final_orders:
        raise RuntimeError(f"Cleanup incomplete: final_qty={final_qty}, final_orders={len(final_orders)}")


if __name__ == "__main__":
    main()
