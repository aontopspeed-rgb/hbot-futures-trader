import React from "react";
import { Shield, Clock } from "lucide-react";
import type { PositionRow } from "../types";

interface Props {
  position: PositionRow | null;
  symbols?: string[];
}

export const OpenPositionCard: React.FC<Props> = ({ position, symbols }) => {
  if (!position) {
    const activeSymbols = symbols && symbols.length > 0 ? symbols.join(" / ") : "ETH / SOL";
    return (
      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4 flex flex-col justify-center items-center h-full min-h-[180px] text-center">
        <p className="text-sm font-medium text-slate-300">ไม่มีโพซิชันที่เปิดอยู่</p>
        <p className="mt-1 text-xs text-slate-500">
          บอทกำลังสแกน {activeSymbols} (สูงสุด 1 ไม้พร้อมกันเพื่อคุมความเสี่ยงพอร์ต $100)
        </p>
      </div>
    );
  }

  const hasTimeStop = Date.parse(position.time_stop_at) > Date.parse(position.opened_at) + 60_000;
  const minsLeft = Math.max(0, Math.round((Date.parse(position.time_stop_at) - Date.now()) / 60_000));
  const cur = Number(position.current_price ?? position.entry_price);
  const pnlPct =
    position.side === "LONG"
      ? ((cur - position.entry_price) / position.entry_price) * 100
      : ((position.entry_price - cur) / position.entry_price) * 100;

  return (
    <div className="rounded-xl border border-sky-500/30 bg-slate-900/80 p-4">
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2">
          <span className="text-base font-bold text-white">{position.symbol}</span>
          <span
            className={`rounded px-2 py-0.5 text-xs font-bold ${
              position.side === "LONG"
                ? "bg-emerald-500/20 text-emerald-300"
                : "bg-rose-500/20 text-rose-300"
            }`}
          >
            {position.side} {position.leverage}x
          </span>
        </div>
        <span className={`text-sm font-bold ${pnlPct >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
          {pnlPct >= 0 ? "+" : ""}
          {pnlPct.toFixed(2)}%
        </span>
      </div>

      <p className="mt-1 text-xs text-slate-400">
        กลยุทธ์: <span className="text-slate-200">{position.strategy}</span> • Notional ${Number(position.notional_usd).toFixed(1)}
      </p>

      <div className="mt-3 grid grid-cols-2 gap-2 text-xs">
        <div className="rounded-lg bg-slate-950/80 p-2">
          <span className="text-slate-500">Entry</span>
          <p className="font-semibold text-white">{Number(position.entry_price).toFixed(4)}</p>
        </div>
        <div className="rounded-lg bg-slate-950/80 p-2">
          <span className="text-slate-500 flex items-center gap-1">
            <Shield className="w-3 h-3 text-sky-400" />
            SL {position.be_moved ? "(BE+0.10% / Trail)" : "(Hard)"}
          </span>
          <p className="font-semibold text-rose-300">{Number(position.stop_loss).toFixed(4)}</p>
        </div>
        <div className="rounded-lg bg-slate-950/80 p-2">
          <span className="text-slate-500">TP1 (45%) {position.tp1_filled ? "✓" : ""}</span>
          <p className="font-semibold text-emerald-300">{Number(position.tp1_price).toFixed(4)}</p>
        </div>
        <div className="rounded-lg bg-slate-950/80 p-2">
          <span className="text-slate-500">TP2 (55% Runner)</span>
          <p className="font-semibold text-emerald-300">{Number(position.tp2_price).toFixed(4)}</p>
        </div>
      </div>

      <div className="mt-3 flex items-center gap-1.5 text-xs text-amber-300">
        <Clock className="w-3.5 h-3.5" />
        {hasTimeStop ? `Time Stop อีก ${minsLeft} นาที` : "Chandelier ATR Trail (ไม่จำกัดเวลาถือ)"}
      </div>
    </div>
  );
};
