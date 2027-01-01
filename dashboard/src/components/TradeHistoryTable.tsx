import React from "react";
import type { TradeRow } from "../types";

interface Props {
  trades: TradeRow[];
}

export const TradeHistoryTable: React.FC<Props> = ({ trades }) => {
  return (
    <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
      <h2 className="text-sm font-semibold text-white mb-3">ประวัติการเทรดล่าสุด</h2>
      <div className="overflow-x-auto">
        <table className="w-full text-xs text-left">
          <thead className="text-slate-400 border-b border-slate-800">
            <tr>
              <th className="py-2 pr-3">คู่ / ฝั่ง</th>
              <th className="py-2 px-2">กลยุทธ์</th>
              <th className="py-2 px-2">ออกด้วย</th>
              <th className="py-2 px-2 text-right">Fee</th>
              <th className="py-2 px-2 text-right">ถือ</th>
              <th className="py-2 pl-2 text-right">Net PnL</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800/60">
            {trades.length === 0 ? (
              <tr>
                <td colSpan={6} className="py-6 text-center text-slate-500">
                  ยังไม่มีไม้ที่ปิดแล้ว
                </td>
              </tr>
            ) : (
              trades.slice(0, 15).map((t) => (
                <tr key={t.id} className="hover:bg-slate-800/40">
                  <td className="py-2 pr-3 font-medium text-white">
                    {t.symbol}{" "}
                    <span className={t.side === "LONG" ? "text-emerald-400" : "text-rose-400"}>{t.side}</span>
                  </td>
                  <td className="py-2 px-2 text-slate-300">{t.strategy}</td>
                  <td className="py-2 px-2 text-slate-400">
                    {t.exit_reason} {t.tp1_hit ? "✓TP1" : ""}
                  </td>
                  <td className="py-2 px-2 text-right text-amber-300">${Number(t.fee_usd).toFixed(3)}</td>
                  <td className="py-2 px-2 text-right text-slate-400">{Number(t.hold_minutes).toFixed(0)}m</td>
                  <td
                    className={`py-2 pl-2 text-right font-semibold ${
                      Number(t.net_pnl) >= 0 ? "text-emerald-400" : "text-rose-400"
                    }`}
                  >
                    {Number(t.net_pnl) >= 0 ? "+" : ""}
                    ${Number(t.net_pnl).toFixed(2)}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
};
