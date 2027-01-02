from __future__ import annotations

import bisect
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import numpy as np
import pandas as pd
from rich.console import Console

from hbot.backtest.engine import _PendingMaker, _SimPosition
from hbot.data.binance_data import _klines_to_df, decimals_from_step
from hbot.data.historical_data import INTERVAL_MS
from hbot.indicators import adx, align_htf_to_1h, enrich_1h_entry, enrich_4h_context, resample_4h_to_1d
from hbot.models import AssetMeta, Side, Signal
from hbot.strategies.registry import ALL_STRATEGIES
from lab.data_loader import (
    DEFAULT_CACHE_DIR,
    REPO_ROOT,
    fetch_binance_meta,
    load_enriched_1h_datasets,
)
from lab.exp014_multislot_study import U8_NO_ADA, MultiSlotFastBacktester, make_m5a_settings
from lab.multi_year_cli import (
    GatedStrategyWrapper,
    ResearchRiskManager,
    build_topk_and_macro_masks,
    longest_losing_streak,
)

BASE_URL = "https://fapi.binance.com"
U7_USDC = ["ETH", "SOL", "BNB", "AVAX", "LINK", "DOGE", "XRP"]


def _vwap_slip_bps(levels: List[List[str]], notional_usd: float, mid: float, is_buy: bool) -> float:
    rem = notional_usd
    cost = 0.0
    qty_sum = 0.0
    for px_s, qty_s in levels:
        px = float(px_s)
        qty = float(qty_s)
        lvl_usd = px * qty
        take_usd = min(rem, lvl_usd)
        cost += take_usd
        qty_sum += take_usd / px
        rem -= take_usd
        if rem <= 1e-9:
            break
    if qty_sum <= 0 or mid <= 0:
        return 999.0
    if rem > 1e-6:
        # Exhausted top-20 depth
        return 999.0
    vwap = cost / qty_sum
    if is_buy:
        return max(0.0, (vwap - mid) / mid * 10_000.0)
    return max(0.0, (mid - vwap) / mid * 10_000.0)


def _depth_within_bps(levels: List[List[str]], mid: float, bps: float, is_ask: bool) -> float:
    total = 0.0
    for px_s, qty_s in levels:
        px = float(px_s)
        qty = float(qty_s)
        dist = ((px - mid) / mid * 10_000.0) if is_ask else ((mid - px) / mid * 10_000.0)
        if dist <= bps + 1e-9:
            total += px * qty
    return total


def fetch_part_a_microstructure() -> Tuple[List[Dict[str, Any]], Dict[str, AssetMeta]]:
    rows: List[Dict[str, Any]] = []
    usdc_meta: Dict[str, AssetMeta] = {}

    with httpx.Client(timeout=15.0) as client:
        info = client.get(f"{BASE_URL}/fapi/v1/exchangeInfo").json()
        sym_map = {s["symbol"]: s for s in info.get("symbols", [])}
        tickers = {t["symbol"]: t for t in client.get(f"{BASE_URL}/fapi/v1/ticker/24hr").json()}

        for base in U7_USDC:
            rec: Dict[str, Any] = {"symbol": base}
            for quote in ("USDT", "USDC"):
                pair = f"{base}{quote}"
                si = sym_map[pair]
                tk = tickers[pair]
                depth = client.get(f"{BASE_URL}/fapi/v1/depth", params={"symbol": pair, "limit": 20}).json()
                bids = depth.get("bids", [])
                asks = depth.get("asks", [])
                best_bid = float(bids[0][0])
                best_ask = float(asks[0][0])
                mid = (best_bid + best_ask) / 2.0
                spread_bps = (best_ask - best_bid) / mid * 10_000.0

                top_bid_usd = best_bid * float(bids[0][1])
                top_ask_usd = best_ask * float(asks[0][1])
                d5_bid = _depth_within_bps(bids, mid, 5.0, is_ask=False)
                d5_ask = _depth_within_bps(asks, mid, 5.0, is_ask=True)
                d10_bid = _depth_within_bps(bids, mid, 10.0, is_ask=False)
                d10_ask = _depth_within_bps(asks, mid, 10.0, is_ask=True)

                imp_250 = 0.5 * (
                    _vwap_slip_bps(asks, 250.0, mid, is_buy=True)
                    + _vwap_slip_bps(bids, 250.0, mid, is_buy=False)
                )
                imp_750 = 0.5 * (
                    _vwap_slip_bps(asks, 750.0, mid, is_buy=True)
                    + _vwap_slip_bps(bids, 750.0, mid, is_buy=False)
                )

                f_map = {str(f.get("filterType", "")): f for f in si.get("filters", [])}
                lot = f_map.get("LOT_SIZE", {})
                pf = f_map.get("PRICE_FILTER", {})
                mn = f_map.get("MIN_NOTIONAL") or f_map.get("NOTIONAL") or {}
                step_s = str(lot.get("stepSize", "0.01"))
                tick_s = str(pf.get("tickSize", "0.01"))

                if quote == "USDC":
                    usdc_meta[base] = AssetMeta(
                        symbol=base,
                        sz_decimals=decimals_from_step(step_s),
                        max_leverage=20,
                        min_notional=float(mn.get("notional") or mn.get("minNotional") or 5.0),
                        price_decimals=decimals_from_step(tick_s),
                        tick_size=float(tick_s),
                        min_qty=float(lot.get("minQty", step_s)),
                    )

                rec[quote.lower()] = {
                    "pair": pair,
                    "onboard_date": datetime.fromtimestamp(si["onboardDate"] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d"),
                    "vol_24h_musd": round(float(tk.get("quoteVolume", 0.0)) / 1e6, 2),
                    "spread_bps": round(spread_bps, 2),
                    "top_book_min_usd": round(min(top_bid_usd, top_ask_usd), 0),
                    "depth_5bps_min_usd": round(min(d5_bid, d5_ask), 0),
                    "depth_10bps_min_usd": round(min(d10_bid, d10_ask), 0),
                    "impact_250_bps": round(imp_250, 2),
                    "impact_750_bps": round(imp_750, 2),
                    "step_size": float(step_s),
                    "min_notional": float(mn.get("notional") or mn.get("minNotional") or 5.0),
                }
                time.sleep(0.05)

            rec["vol_ratio_usdc_pct"] = round(
                rec["usdc"]["vol_24h_musd"] / max(rec["usdt"]["vol_24h_musd"], 0.01) * 100.0, 2
            )
            rec["spread_diff_bps"] = round(rec["usdc"]["spread_bps"] - rec["usdt"]["spread_bps"], 2)
            rows.append(rec)

    return rows, usdc_meta


def fetch_part_b_funding() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with httpx.Client(timeout=15.0) as client:
        for base in U7_USDC:
            r_usdt = client.get(f"{BASE_URL}/fapi/v1/fundingRate", params={"symbol": f"{base}USDT", "limit": 1000}).json()
            time.sleep(0.05)
            r_usdc = client.get(f"{BASE_URL}/fapi/v1/fundingRate", params={"symbol": f"{base}USDC", "limit": 1000}).json()
            time.sleep(0.05)

            m_usdt = {int(x["fundingTime"]): float(x["fundingRate"]) for x in r_usdt}
            m_usdc = {int(x["fundingTime"]): float(x["fundingRate"]) for x in r_usdc}
            # Align by exact fundingTime rounded to nearest minute (all on 00:00/08:00/16:00 UTC)
            k_usdt = {round(t / 60000): v for t, v in m_usdt.items()}
            k_usdc = {round(t / 60000): v for t, v in m_usdc.items()}
            common = sorted(set(k_usdt.keys()) & set(k_usdc.keys()))

            a_usdt = np.array([k_usdt[k] for k in common], dtype=float)
            a_usdc = np.array([k_usdc[k] for k in common], dtype=float)
            diff = a_usdc - a_usdt

            # Note: 3 settlements per day * 365 = 1095 settlements/year
            rows.append(
                {
                    "symbol": base,
                    "n_settlements": len(common),
                    "days_span": round(len(common) / 3.0, 1),
                    "usdt_mean_bps_8h": round(float(np.mean(a_usdt) * 10_000.0), 3),
                    "usdc_mean_bps_8h": round(float(np.mean(a_usdc) * 10_000.0), 3),
                    "diff_mean_bps_8h": round(float(np.mean(diff) * 10_000.0), 3),
                    "usdt_ann_pct": round(float(np.mean(a_usdt) * 1095.0 * 100.0), 2),
                    "usdc_ann_pct": round(float(np.mean(a_usdc) * 1095.0 * 100.0), 2),
                    "diff_ann_pct": round(float(np.mean(diff) * 1095.0 * 100.0), 2),
                    "usdc_abs_mean_bps_8h": round(float(np.mean(np.abs(a_usdc)) * 10_000.0), 3),
                    "usdt_abs_mean_bps_8h": round(float(np.mean(np.abs(a_usdt)) * 10_000.0), 3),
                    "usdc_p95_abs_bps": round(float(np.percentile(np.abs(a_usdc), 95) * 10_000.0), 3),
                    "usdt_p95_abs_bps": round(float(np.percentile(np.abs(a_usdt), 95) * 10_000.0), 3),
                    "corr": round(float(np.corrcoef(a_usdt, a_usdc)[0, 1]), 4) if len(common) > 10 else 0.0,
                }
            )
    return rows


def fetch_usdc_klines_cached(
    base: str,
    interval: str,
    start_ms: int,
    end_ms: int,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    cache_ttl_sec: int = 86400 * 7,
) -> pd.DataFrame:
    cache_dir.mkdir(parents=True, exist_ok=True)
    pair = f"{base.upper()}USDC"
    cache_path = cache_dir / f"fapi_{pair}_{interval}_usdc_real.json"

    if cache_path.exists() and (time.time() - cache_path.stat().st_mtime) < cache_ttl_sec:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        return _klines_to_df(raw)

    step_ms = INTERVAL_MS[interval]
    cursor = start_ms
    all_rows: Dict[int, List[Any]] = {}

    with httpx.Client(timeout=20.0) as client:
        while cursor <= end_ms:
            resp = client.get(
                f"{BASE_URL}/fapi/v1/klines",
                params={
                    "symbol": pair,
                    "interval": interval,
                    "startTime": cursor,
                    "endTime": end_ms,
                    "limit": 1500,
                },
            )
            if resp.status_code in (429, 418):
                time.sleep(3.0 if resp.status_code == 429 else 15.0)
                continue
            resp.raise_for_status()
            batch = resp.json()
            if not batch:
                break
            for row in batch:
                all_rows[int(row[0])] = row
            last_open = int(batch[-1][0])
            if last_open < cursor or len(batch) < 1500:
                break
            cursor = last_open + step_ms
            time.sleep(0.05)

    ordered = [all_rows[k] for k in sorted(all_rows.keys())]
    if ordered:
        cache_path.write_text(json.dumps(ordered), encoding="utf-8")
    return _klines_to_df(ordered)


def load_real_usdc_datasets(start_fetch_ms: int, end_ms: int) -> Dict[str, pd.DataFrame]:
    datasets: Dict[str, pd.DataFrame] = {}
    for sym in U7_USDC:
        df1h = enrich_1h_entry(fetch_usdc_klines_cached(sym, "1h", start_fetch_ms, end_ms))
        df4h_raw = fetch_usdc_klines_cached(sym, "4h", start_fetch_ms, end_ms)
        df4h = enrich_4h_context(df4h_raw)
        df1d = resample_4h_to_1d(df4h_raw)
        if "adx14_1d" not in df1d.columns:
            df1d["adx14_1d"] = adx(df1d, 14)
        df1d["adx14_1d_delta"] = df1d["adx14_1d"] - df1d["adx14_1d"].shift(1)
        df1d["adx14_1d_rising"] = df1d["adx14_1d_delta"] > 0.0

        merged = align_htf_to_1h(df1h, df4h, df1d)
        extra_cols = ["close_time_ms", "adx14_1d_delta", "adx14_1d_rising"]
        merged = pd.merge_asof(
            merged.sort_values("close_time_ms").reset_index(drop=True),
            df1d[extra_cols].sort_values("close_time_ms").reset_index(drop=True),
            on="close_time_ms",
            direction="backward",
        ).reset_index(drop=True)
        datasets[sym] = merged
        t0 = datetime.fromtimestamp(int(merged.iloc[0]["open_time_ms"]) / 1000.0, tz=timezone.utc)
        t1 = datetime.fromtimestamp(int(merged.iloc[-1]["open_time_ms"]) / 1000.0, tz=timezone.utc)
        print(f"  REAL USDC {sym:4s}: {len(merged):5d} bars | {t0:%Y-%m-%d} -> {t1:%Y-%m-%d}", flush=True)
    return datasets


def analyze_kline_divergence(
    usdt_ds: Dict[str, pd.DataFrame],
    usdc_ds: Dict[str, pd.DataFrame],
    start_ms: int,
    end_ms: int,
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for sym in U7_USDC:
        a = usdt_ds[sym][["close_time_ms", "open", "high", "low", "close"]].copy()
        b = usdc_ds[sym][["close_time_ms", "open", "high", "low", "close"]].copy()
        a = a[(a["close_time_ms"] >= start_ms) & (a["close_time_ms"] <= end_ms)]
        b = b[(b["close_time_ms"] >= start_ms) & (b["close_time_ms"] <= end_ms)]
        m = pd.merge(a, b, on="close_time_ms", suffixes=("_t", "_c"))
        if m.empty:
            continue
        close_diff_bps = np.abs(m["close_c"] - m["close_t"]) / m["close_t"] * 10_000.0
        # Extra outward wick on USDC vs USDT (high_c > high_t or low_c < low_t)
        hi_excess_bps = np.maximum(0.0, (m["high_c"] - m["high_t"]) / m["close_t"] * 10_000.0)
        lo_excess_bps = np.maximum(0.0, (m["low_t"] - m["low_c"]) / m["close_t"] * 10_000.0)
        max_wick_excess_bps = np.maximum(hi_excess_bps, lo_excess_bps)
        range_diff_bps = ((m["high_c"] - m["low_c"]) - (m["high_t"] - m["low_t"])) / m["close_t"] * 10_000.0

        rows.append(
            {
                "symbol": sym,
                "bars": int(len(m)),
                "close_diff_med_bps": round(float(np.median(close_diff_bps)), 2),
                "close_diff_p95_bps": round(float(np.percentile(close_diff_bps, 95)), 2),
                "close_diff_max_bps": round(float(np.max(close_diff_bps)), 1),
                "range_diff_mean_bps": round(float(np.mean(range_diff_bps)), 2),
                "wick_excess_p95_bps": round(float(np.percentile(max_wick_excess_bps, 95)), 2),
                "wick_excess_p99_bps": round(float(np.percentile(max_wick_excess_bps, 99)), 2),
                "wick_excess_gt_30bps_cnt": int(np.sum(max_wick_excess_bps > 30.0)),
                "wick_excess_gt_50bps_cnt": int(np.sum(max_wick_excess_bps > 50.0)),
                "wick_excess_max_bps": round(float(np.max(max_wick_excess_bps)), 1),
            }
        )
    return rows


def run_per_symbol_slip_bt(
    bt: MultiSlotFastBacktester,
    sig_map: Dict[int, List[Signal]],
    meta_map: Dict[str, AssetMeta],
    start_ms: int,
    end_ms: int,
    *,
    label: str,
    capital: float,
    risk_pct: float,
    floor_usd: float,
    max_notional_usd: float,
    daily_loss_limit_pct: float,
    maker_fee: float,
    taker_fee: float,
    slippage_bps_by_sym: Dict[str, float],
    default_slip_bps: float = 1.5,
    funding_rate_8h: float = 0.0001,
) -> Dict[str, Any]:
    """Zero-lookahead 1-slot runner with per-symbol slippage & custom fees/funding."""
    settings = make_m5a_settings(
        capital=capital,
        risk_pct=risk_pct,
        floor_usd=0.0,
        max_notional_usd=max_notional_usd,
        daily_loss_limit_pct=daily_loss_limit_pct,
    )
    risk = ResearchRiskManager(settings)
    be_buf = settings.be_fee_buffer_pct
    trail_mult = settings.runner_trail_atr_mult

    def _sim(apply_floor: float) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        equity = capital
        peak_eq = equity
        max_dd = 0.0
        day_key: Optional[str] = None
        day_start_equity = equity
        daily_pnl = 0.0
        consec_losses = 0
        cooldown_until_ms = 0
        floor_hit = False

        pos: Optional[_SimPosition] = None
        pending: Optional[_PendingMaker] = None
        trades: List[Dict[str, Any]] = []
        maker_sigs = 0
        maker_fills = 0

        lo_i = bisect.bisect_left(bt.all_ts_sorted, start_ms)
        hi_i = bisect.bisect_right(bt.all_ts_sorted, end_ms)
        timeline = bt.all_ts_sorted[lo_i:hi_i]

        def _slip_for(sym: str) -> float:
            return slippage_bps_by_sym.get(sym, default_slip_bps) / 10_000.0

        def _finalize(p: _SimPosition, ts_ms: int, reason: str) -> Dict[str, Any]:
            net = p.realized_gross - p.fees_usd - p.funding_usd
            dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
            return {
                "symbol": p.symbol,
                "year": str(dt.year),
                "net_pnl": round(net, 4),
                "fee_usd": round(p.fees_usd, 4),
                "funding_usd": round(p.funding_usd, 4),
                "exit_reason": reason,
            }

        def _close_rem(p: _SimPosition, exit_px: float, ts_ms: int, reason: str, is_maker: bool) -> Dict[str, Any]:
            qty = p.qty_remaining
            if p.side == Side.LONG:
                p.realized_gross += (exit_px - p.entry_price) * qty
            else:
                p.realized_gross += (p.entry_price - exit_px) * qty
            p.fees_usd += qty * exit_px * (maker_fee if is_maker else taker_fee)
            p.qty_remaining = 0.0
            return _finalize(p, ts_ms, reason)

        def _open_pos(sig: Signal, cur_eq: float, step_i: int, ts_ms: int, is_maker: bool) -> Optional[_SimPosition]:
            meta = meta_map.get(sig.symbol)
            if meta is None:
                return None
            plan, _st = risk.compute_position_size(sig, cur_eq, meta, risk_mult=1.0)
            if plan is None:
                return None
            slip = _slip_for(sig.symbol)
            fill_px = (
                sig.entry_price
                if is_maker
                else (sig.entry_price * (1.0 + slip) if sig.side == Side.LONG else sig.entry_price * (1.0 - slip))
            )
            fee_rate = maker_fee if is_maker else taker_fee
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
            cur_day = bt.day_keys[ts_ms]
            if cur_day != day_key:
                day_key = cur_day
                day_start_equity = equity
                daily_pnl = 0.0

            if pending is not None and pos is None:
                bar = bt.bar_lookup[pending.signal.symbol].get(ts_ms)
                if bar is not None:
                    sig = pending.signal
                    touched = (
                        (bar.low <= sig.entry_price) if sig.side == Side.LONG else (bar.high >= sig.entry_price)
                    )
                    if touched:
                        pos = _open_pos(sig, equity, step, ts_ms, is_maker=True)
                        if pos is not None:
                            maker_fills += 1
                        pending = None
                    elif ts_ms >= pending.expires_at_ms:
                        pending = None

            if pos is not None:
                bar = bt.bar_lookup[pos.symbol].get(ts_ms)
                if bar is not None:
                    pos.funding_usd += (pos.qty_remaining * bar.close) * (funding_rate_8h / 8.0)
                    slip = _slip_for(pos.symbol)
                    closed: Optional[Dict[str, Any]] = None
                    if pos.side == Side.LONG:
                        if bar.low <= pos.stop_loss:
                            closed = _close_rem(pos, pos.stop_loss * (1.0 - slip), ts_ms, "BE_STOP" if pos.tp1_hit else "SL", False)
                        else:
                            if not pos.tp1_hit and bar.high >= pos.tp1_price:
                                pos.tp1_hit = True
                                tp1_qty = min(pos.qty_tp1, pos.qty_remaining)
                                pos.realized_gross += (pos.tp1_price - pos.entry_price) * tp1_qty
                                pos.fees_usd += tp1_qty * pos.tp1_price * maker_fee
                                pos.qty_remaining = max(0.0, pos.qty_remaining - tp1_qty)
                                pos.stop_loss = max(pos.stop_loss, pos.entry_price * (1.0 + be_buf))
                                if pos.qty_remaining <= 1e-12:
                                    closed = _finalize(pos, ts_ms, "TP1_FULL")
                            if closed is None and pos.tp1_hit and bar.high >= pos.tp2_price:
                                closed = _close_rem(pos, pos.tp2_price, ts_ms, "TP2", True)
                            if closed is None and pos.tp1_hit and bar.atr14 > 0:
                                pos.stop_loss = max(pos.stop_loss, bar.high - trail_mult * bar.atr14)
                    else:
                        if bar.high >= pos.stop_loss:
                            closed = _close_rem(pos, pos.stop_loss * (1.0 + slip), ts_ms, "BE_STOP" if pos.tp1_hit else "SL", False)
                        else:
                            if not pos.tp1_hit and bar.low <= pos.tp1_price:
                                pos.tp1_hit = True
                                tp1_qty = min(pos.qty_tp1, pos.qty_remaining)
                                pos.realized_gross += (pos.entry_price - pos.tp1_price) * tp1_qty
                                pos.fees_usd += tp1_qty * pos.tp1_price * maker_fee
                                pos.qty_remaining = max(0.0, pos.qty_remaining - tp1_qty)
                                pos.stop_loss = min(pos.stop_loss, pos.entry_price * (1.0 - be_buf))
                                if pos.qty_remaining <= 1e-12:
                                    closed = _finalize(pos, ts_ms, "TP1_FULL")
                            if closed is None and pos.tp1_hit and bar.low <= pos.tp2_price:
                                closed = _close_rem(pos, pos.tp2_price, ts_ms, "TP2", True)
                            if closed is None and pos.tp1_hit and bar.atr14 > 0:
                                pos.stop_loss = min(pos.stop_loss, bar.low + trail_mult * bar.atr14)

                    if closed is not None:
                        net = float(closed["net_pnl"])
                        equity += net
                        daily_pnl += net
                        trades.append(closed)
                        if net <= 0:
                            consec_losses += 1
                            if consec_losses >= settings.max_consec_losses:
                                cooldown_until_ms = ts_ms + settings.cooldown_minutes * 60_000
                        else:
                            consec_losses = 0
                        pos = None

            if equity > peak_eq:
                peak_eq = equity
            dd = (peak_eq - equity) / peak_eq if peak_eq > 0 else 0.0
            if dd > max_dd:
                max_dd = dd

            if pos is not None or pending is not None:
                continue
            if apply_floor > 0 and equity <= apply_floor:
                floor_hit = True
                break
            if daily_pnl <= -abs(day_start_equity * daily_loss_limit_pct):
                continue
            if consec_losses >= settings.max_consec_losses and ts_ms < cooldown_until_ms:
                continue

            cands = sig_map.get(ts_ms)
            if not cands:
                continue
            best = max(cands, key=lambda s: s.score)
            if best.entry_type.value == "MAKER_LIMIT":
                maker_sigs += 1
                pending = _PendingMaker(signal=best, expires_at_ms=ts_ms + best.ttl_bars * 3_600_000)
            else:
                pos = _open_pos(best, equity, step, ts_ms, is_maker=False)

        if pos is not None and timeline:
            sym_bars = bt.bar_lookup[pos.symbol]
            last_ts = max(t for t in timeline if t in sym_bars)
            closed = _close_rem(pos, sym_bars[last_ts].close, last_ts, "END_OF_TEST", False)
            equity += float(closed["net_pnl"])
            trades.append(closed)

        pnls = [t["net_pnl"] for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        gp = sum(wins)
        gl = abs(sum(losses))
        pf = round(gp / gl, 2) if gl > 0 else (99.0 if gp > 0 else 0.0)

        by_year: Dict[str, float] = {}
        by_sym: Dict[str, Dict[str, Any]] = {}
        for t in trades:
            by_year[t["year"]] = round(by_year.get(t["year"], 0.0) + t["net_pnl"], 2)
            s = t["symbol"]
            if s not in by_sym:
                by_sym[s] = {"trades": 0, "net": 0.0}
            by_sym[s]["trades"] += 1
            by_sym[s]["net"] = round(by_sym[s]["net"] + t["net_pnl"], 2)

        return (
            {
                "label": label,
                "trades": len(trades),
                "win_rate_pct": round(len(wins) / len(trades) * 100.0, 1) if trades else 0.0,
                "net_pnl_usd": round(equity - capital, 2),
                "return_pct": round((equity - capital) / capital * 100.0, 1),
                "profit_factor": pf,
                "max_dd_pct": round(max_dd * 100.0, 2),
                "losing_streak": longest_losing_streak(trades),
                "fee_usd": round(sum(t["fee_usd"] for t in trades), 2),
                "funding_usd": round(sum(t["funding_usd"] for t in trades), 2),
                "maker_fill_rate_pct": round(maker_fills / maker_sigs * 100.0, 1) if maker_sigs else 0.0,
                "by_year": by_year,
                "by_symbol": by_sym,
                "floor_hit": floor_hit,
            },
            trades,
        )

    full_res, _ = _sim(0.0)
    fl_res, _ = _sim(floor_usd)
    full_res["floor_hit"] = fl_res["floor_hit"]
    full_res["floor_net_usd"] = fl_res["net_pnl_usd"]
    return full_res


def main() -> None:
    t0 = time.time()
    console = Console()
    console.print("[bold cyan]=== EXP-017: Live Binance USDC-M Microstructure, Real Funding & 2.63Y Real USDC Klines ===[/bold cyan]")

    console.print("\n[bold]Part A: Live Orderbook Depth & Market Impact (USDC vs USDT)...[/bold]")
    part_a, usdc_meta = fetch_part_a_microstructure()
    for r in part_a:
        u, c = r["usdt"], r["usdc"]
        console.print(
            f"  {r['symbol']:4s} | Vol24h: USDT ${u['vol_24h_musd']:6.1f}M vs USDC ${c['vol_24h_musd']:6.1f}M ({r['vol_ratio_usdc_pct']:4.1f}%) "
            f"| Spread: {u['spread_bps']:4.2f} vs {c['spread_bps']:4.2f} bps | Depth5bps(min): ${c['depth_5bps_min_usd']:,.0f} "
            f"| Imp$250: {c['impact_250_bps']:.2f}bps | Imp$750: {c['impact_750_bps']:.2f}bps"
        )

    console.print("\n[bold]Part B: Real Historical 8h Funding Rates (last 1,000 settlements ~333d)...[/bold]")
    part_b = fetch_part_b_funding()
    for r in part_b:
        console.print(
            f"  {r['symbol']:4s} ({r['n_settlements']}x / {r['days_span']}d) | "
            f"USDT={r['usdt_mean_bps_8h']:+.3f}bps ({r['usdt_ann_pct']:+.2f}%/yr) | "
            f"USDC={r['usdc_mean_bps_8h']:+.3f}bps ({r['usdc_ann_pct']:+.2f}%/yr) | "
            f"Diff={r['diff_mean_bps_8h']:+.3f}bps ({r['diff_ann_pct']:+.2f}%/yr) | corr={r['corr']:.3f}"
        )

    # Load USDT cached datasets & REAL USDC klines
    console.print("\n[bold]Part C: Loading USDT 5Y cache + REAL USDC klines (2024-01 -> 2027-01)...[/bold]")
    usdt_meta = fetch_binance_meta()
    ds_u8_usdt = load_enriched_1h_datasets(U8_NO_ADA, source="fapi", days_1h=1850, days_4h=1950, verbose=False)
    ds_u7_usdt = {s: ds_u8_usdt[s] for s in U7_USDC}

    end_ms = int(min(int(df["open_time_ms"].iloc[-1]) for df in ds_u8_usdt.values()))
    start_fetch_ms = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)
    # 2024-05-15 UTC guarantees >= 55 days warmup after AVAXUSDC onboarded 2024-03-20 (full 1d EMA50 + 4h EMA200)
    common_start_ms = int(datetime(2024, 5, 15, tzinfo=timezone.utc).timestamp() * 1000)

    ds_u7_usdc = load_real_usdc_datasets(start_fetch_ms, end_ms)
    part_c = analyze_kline_divergence(ds_u7_usdt, ds_u7_usdc, common_start_ms, end_ms)
    for r in part_c:
        console.print(
            f"  {r['symbol']:4s} ({r['bars']} bars) | closeDiff med/p95/max={r['close_diff_med_bps']:.2f}/{r['close_diff_p95_bps']:.2f}/{r['close_diff_max_bps']:.1f}bps "
            f"| wickExcess p95/p99/max={r['wick_excess_p95_bps']:.2f}/{r['wick_excess_p99_bps']:.2f}/{r['wick_excess_max_bps']:.1f}bps "
            f"| >30bps={r['wick_excess_gt_30bps_cnt']} | >50bps={r['wick_excess_gt_50bps_cnt']}"
        )

    # Part D: Build fast backtesters & signals for U8_USDT, U7_USDT, U7_USDC_REAL
    console.print("\n[bold]Part D: 2.63-Year Backtest (2024-05-15 -> 2027-01-01) — Real USDC Klines vs USDT Klines...[/bold]")
    s0 = make_m5a_settings(capital=100.0, risk_pct=0.01, floor_usd=0.0, max_notional_usd=250.0)
    strategies = [ALL_STRATEGIES["h1_pullback_cta"], ALL_STRATEGIES["h1_donchian_48"]]

    def _prep(ds_map: Dict[str, pd.DataFrame], meta_m: Dict[str, AssetMeta]) -> Tuple[MultiSlotFastBacktester, Dict[int, List[Signal]]]:
        masks = build_topk_and_macro_masks(
            ds_map, top_k=2, min_adx_1d=20.0, min_abs_spread_1d=0.010, require_1d_slope=True
        )
        gated = [GatedStrategyWrapper(st, allowed_masks=masks, require_1d_slope=True) for st in strategies]
        bt = MultiSlotFastBacktester(ds_map, meta_m)
        sig_map = bt.precompute_signals(list(ds_map.keys()), gated, s0, common_start_ms, end_ms)
        return bt, sig_map

    bt_u8_t, sig_u8_t = _prep(ds_u8_usdt, usdt_meta)
    bt_u7_t, sig_u7_t = _prep(ds_u7_usdt, usdt_meta)
    bt_u7_c, sig_u7_c = _prep(ds_u7_usdc, usdc_meta)

    # Realistic per-coin USDC slippage from live Part A: max(1.5 bps, impact_250_bps + 1.5 bps)
    live_usdc_slip_100 = {r["symbol"]: round(max(1.5, r["usdc"]["impact_250_bps"] + 1.5), 2) for r in part_a}
    live_usdc_slip_300 = {r["symbol"]: round(max(1.5, r["usdc"]["impact_750_bps"] + 1.5), 2) for r in part_a}
    avg_usdc_abs_fund = float(np.mean([r["usdc_abs_mean_bps_8h"] for r in part_b])) / 10_000.0

    part_d: List[Dict[str, Any]] = []
    configs = [
        ("100_R1.0", 100.0, 0.010, 80.0, 250.0, 0.03, live_usdc_slip_100),
        ("100_R1.5", 100.0, 0.015, 70.0, 250.0, 0.045, live_usdc_slip_100),
        ("100_R2.0", 100.0, 0.020, 65.0, 250.0, 0.06, live_usdc_slip_100),
        ("300_R1.0", 300.0, 0.010, 240.0, 750.0, 0.03, live_usdc_slip_300),
        ("300_R1.5", 300.0, 0.015, 210.0, 750.0, 0.045, live_usdc_slip_300),
    ]

    for tag, cap, rpct, fl, maxn, dll, usdc_slip_map in configs:
        variants = [
            (f"{tag}_U8_USDT_Real", bt_u8_t, sig_u8_t, usdt_meta, 0.00018, 0.00045, {}, 1.5, 0.0001),
            (f"{tag}_U7_USDT_Real", bt_u7_t, sig_u7_t, usdt_meta, 0.00018, 0.00045, {}, 1.5, 0.0001),
            (f"{tag}_U7_USDC_ProxyUSDTKlines", bt_u7_t, sig_u7_t, usdc_meta, 0.0, 0.00040, {}, 1.5, 0.0001),
            (f"{tag}_U7_USDC_REAL_Klines", bt_u7_c, sig_u7_c, usdc_meta, 0.0, 0.00040, {}, 1.5, 0.0001),
            (f"{tag}_U7_USDC_REAL_LiveSlip", bt_u7_c, sig_u7_c, usdc_meta, 0.0, 0.00040, usdc_slip_map, 1.5, max(0.0001, avg_usdc_abs_fund)),
            (f"{tag}_U7_USDC_REAL_NoPromoFee", bt_u7_c, sig_u7_c, usdc_meta, 0.00018, 0.00045, usdc_slip_map, 1.5, 0.0001),
        ]
        for lbl, bt_x, sig_x, meta_x, mf, tf, smap, dslip, fr in variants:
            res = run_per_symbol_slip_bt(
                bt_x, sig_x, meta_x, common_start_ms, end_ms,
                label=lbl, capital=cap, risk_pct=rpct, floor_usd=fl,
                max_notional_usd=maxn, daily_loss_limit_pct=dll,
                maker_fee=mf, taker_fee=tf, slippage_bps_by_sym=smap,
                default_slip_bps=dslip, funding_rate_8h=fr,
            )
            part_d.append(res)
            fl_s = f"HIT({res['floor_net_usd']})" if res["floor_hit"] else "OK"
            console.print(
                f"  {lbl:34s} | t={res['trades']:3d} | net={res['net_pnl_usd']:+7.2f} ({res['return_pct']:+6.1f}%) "
                f"| PF={res['profit_factor']:.2f} | DD={res['max_dd_pct']:5.2f}% | fee={res['fee_usd']:5.2f} | fl={fl_s} | yrs={res['by_year']}"
            )

    summary = {
        "experiment": "EXP-017",
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "window_start": datetime.fromtimestamp(common_start_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d"),
        "window_end": datetime.fromtimestamp(end_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d"),
        "live_usdc_slip_100_bps": live_usdc_slip_100,
        "live_usdc_slip_300_bps": live_usdc_slip_300,
        "part_a_microstructure": part_a,
        "part_b_funding_1000": part_b,
        "part_c_kline_divergence": part_c,
        "part_d_real_usdc_backtests": part_d,
        "runtime_sec": round(time.time() - t0, 2),
    }
    out_path = REPO_ROOT / "lab" / "results" / "exp017_usdc_real_summary.json"
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(f"\n[bold green]Saved {out_path} in {summary['runtime_sec']}s[/bold green]")


if __name__ == "__main__":
    main()
