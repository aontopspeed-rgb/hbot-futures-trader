import React from "react";
import type { BotConfig, TradeRow } from "../types";

interface Props {
  config: BotConfig;
  equity: number;
  trades: TradeRow[];
}

export const KpiCards: React.FC<Props> = ({ config, equity, trades }) => {
  const startCap = config.initial_capital || 100;
  const totalPnl = equity - startCap;
  const totalPct = (totalPnl / startCap) * 100;

  const todayUtc = new Date().toISOString().slice(0, 10);
  const todayTrades = trades.filter(
    (t) => new Date(t.closed_at).toISOString().slice(0, 10) === todayUtc
  );
  const dailyPnl = todayTrades.reduce((acc, t) => acc + Number(t.net_pnl), 0);
  const dailyLimit = startCap * config.daily_loss_limit_pct;
  const dailyUsedPct = Math.min(100, dailyPnl < 0 ? (Math.abs(dailyPnl) / dailyLimit) * 100 : 0);

  const wins = trades.filter((t) => Number(t.net_pnl) > 0);
  const losses = trades.filter((t) => Number(t.net_pnl) <= 0);
  const winRate = trades.length ? (wins.length / trades.length) * 100 : 0;
  const grossWin = wins.reduce((s, t) => s + Number(t.net_pnl), 0);
  const grossLoss = Math.abs(losses.reduce((s, t) => s + Number(t.net_pnl), 0));
  const pf = grossLoss > 0 ? grossWin / grossLoss : grossWin > 0 ? 99 : 0;

  const floorBuffer = equity - config.equity_floor_usd;

  return (
    <section className="grid grid-cols-2 lg:grid-cols-4 gap-3">
      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
        <p className="text-xs text-slate-400">Equity ปัจจุบัน</p>
        <p className="mt-1 text-2xl font-bold text-white">${equity.toFixed(2)}</p>
        <p className={`mt-1 text-xs font-medium ${totalPnl >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
          {totalPnl >= 0 ? "+" : ""}
          ${totalPnl.toFixed(2)} ({totalPct >= 0 ? "+" : ""}
          {totalPct.toFixed(2)}%) จากทุน ${startCap}
        </p>
      </div>

      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
        <p className="text-xs text-slate-400">กำไร/ขาดทุนวันนี้ (ลิมิต -${dailyLimit.toFixed(2)})</p>
        <p className={`mt-1 text-2xl font-bold ${dailyPnl >= 0 ? "text-emerald-400" : "text-rose-400"}`}>
          {dailyPnl >= 0 ? "+" : ""}
          ${dailyPnl.toFixed(2)}
        </p>
        <div className="mt-2 h-1.5 w-full rounded-full bg-slate-800 overflow-hidden">
          <div className="h-full bg-rose-500 transition-all" style={{ width: `${dailyUsedPct}%` }} />
        </div>
      </div>

      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
        <p className="text-xs text-slate-400">Win Rate / Profit Factor</p>
        <p className="mt-1 text-2xl font-bold text-white">{winRate.toFixed(1)}%</p>
        <p className="mt-1 text-xs text-slate-300">
          PF <span className="font-semibold text-sky-300">{pf.toFixed(2)}</span> • {trades.length} ไม้
        </p>
      </div>

      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
        <p className="text-xs text-slate-400">ระยะห่างจาก Equity Floor (${config.equity_floor_usd})</p>
        <p className={`mt-1 text-2xl font-bold ${floorBuffer > 10 ? "text-sky-300" : "text-amber-400"}`}>
          ${floorBuffer.toFixed(2)}
        </p>
        <p className="mt-1 text-xs text-slate-400">ตัดไฟอัตโนมัติถ้าต่ำกว่า ${config.equity_floor_usd}</p>
      </div>
    </section>
  );
};
