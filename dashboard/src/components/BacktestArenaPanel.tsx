import React, { useState } from "react";
import { FlaskConical } from "lucide-react";
import type { ArenaReport } from "../types";

interface Props {
  report52d: ArenaReport | null;
  report365d: ArenaReport | null;
}

export const BacktestArenaPanel: React.FC<Props> = ({ report52d, report365d }) => {
  const [dataset, setDataset] = useState<"365d" | "52d">(report365d ? "365d" : "52d");
  const [winFilter, setWinFilter] = useState<"OUT_OF_SAMPLE" | "IN_SAMPLE" | "FULL">("FULL");
  const [venueFilter, setVenueFilter] = useState<"ALL" | "hyperliquid" | "lighter">("ALL");

  const activeReport = dataset === "365d" && report365d ? report365d : report52d;

  if (!activeReport) {
    return (
      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4 text-xs text-slate-500">
        ยังไม่มีไฟล์รายงาน Backtest — รัน <code>python -m hbot.backtest.stress_365d</code> เพื่อสร้างผลทดสอบล่าสุด
      </div>
    );
  }

  const filtered = activeReport.results.filter(
    (r) =>
      r.window === winFilter &&
      (venueFilter === "ALL" || (r.venue ?? "hyperliquid") === venueFilter) &&
      (dataset !== "365d" || !r.stage || r.stage === "STAGE1_100" || r.stage === "STAGE2_300_10KTHB")
  );

  // Pick a representative FULL result for the 12-month grid (Stage 1 $100)
  const monthlySample =
    dataset === "365d"
      ? activeReport.results.find(
          (r) =>
            r.window === "FULL" &&
            r.stage === "STAGE1_100" &&
            r.label === "h1_pullback_cta" &&
            r.venue === (venueFilter === "lighter" ? "lighter" : "hyperliquid")
        )
      : undefined;

  return (
    <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4 space-y-4">
      <div className="flex flex-col xl:flex-row xl:items-center xl:justify-between gap-2">
        <div>
          <h2 className="text-sm font-semibold text-white flex items-center gap-1.5">
            <FlaskConical className="w-4 h-4 text-emerald-400" />
            {dataset === "365d"
              ? "365-Day (1-Year) Walk-Forward Stress Test — Round 3 CTA (1h/4h/1d)"
              : `52-Day Walk-Forward Arena — Round 2 (15m/1h/4h)`}
          </h2>
          <p className="text-[11px] text-slate-400">
            Split 70/30: {activeReport.split_utc} • คู่เทรด: {activeReport.symbols.join(", ")}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {report365d && report52d && (
            <div className="flex rounded-lg border border-slate-700 overflow-hidden text-[11px]">
              <button
                onClick={() => setDataset("365d")}
                className={`px-2.5 py-1 font-medium transition ${
                  dataset === "365d" ? "bg-indigo-500 text-white" : "bg-slate-900 text-slate-300 hover:bg-slate-800"
                }`}
              >
                365d CTA (R3)
              </button>
              <button
                onClick={() => setDataset("52d")}
                className={`px-2.5 py-1 font-medium transition ${
                  dataset === "52d" ? "bg-indigo-500 text-white" : "bg-slate-900 text-slate-300 hover:bg-slate-800"
                }`}
              >
                52d 15m (R2)
              </button>
            </div>
          )}

          <div className="flex rounded-lg border border-slate-700 overflow-hidden text-[11px]">
            {(
              [
                ["ALL", "All Venues"],
                ["hyperliquid", "Hyperliquid"],
                ["lighter", "Lighter 0%"],
              ] as const
            ).map(([v, label]) => (
              <button
                key={v}
                onClick={() => setVenueFilter(v)}
                className={`px-2.5 py-1 font-medium transition ${
                  venueFilter === v ? "bg-emerald-500 text-slate-950" : "bg-slate-900 text-slate-300 hover:bg-slate-800"
                }`}
              >
                {label}
              </button>
            ))}
          </div>

          <div className="flex rounded-lg border border-slate-700 overflow-hidden text-[11px]">
            {(["IN_SAMPLE", "OUT_OF_SAMPLE", "FULL"] as const).map((w) => (
              <button
                key={w}
                onClick={() => setWinFilter(w)}
                className={`px-2.5 py-1 font-medium transition ${
                  winFilter === w ? "bg-sky-500 text-slate-950" : "bg-slate-900 text-slate-300 hover:bg-slate-800"
                }`}
              >
                {w === "IN_SAMPLE" ? "IS 70%" : w === "OUT_OF_SAMPLE" ? "OOS 30%" : "Full"}
              </button>
            ))}
          </div>
        </div>
      </div>

      <div className="overflow-x-auto">
        <table className="w-full text-xs text-left">
          <thead className="text-slate-400 border-b border-slate-800">
            <tr>
              {dataset === "365d" && <th className="py-2 pr-2">แผนทุน</th>}
              <th className="py-2 pr-2">Venue</th>
              <th className="py-2 pr-3">กลยุทธ์</th>
              <th className="py-2 px-2 text-right">ไม้</th>
              <th className="py-2 px-2 text-right">Win%</th>
              <th className="py-2 px-2 text-right">Net PnL</th>
              <th className="py-2 px-2 text-right">Fee</th>
              <th className="py-2 px-2 text-right">PF</th>
              <th className="py-2 px-2 text-right">MaxDD</th>
              <th className="py-2 pl-2 text-right">แพ้ติด</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800/60">
            {filtered.map((r) => {
              const v = r.venue ?? "hyperliquid";
              const key = `${r.stage ?? "s"}-${v}-${r.label}-${r.window}`;
              return (
                <tr key={key} className="hover:bg-slate-800/40">
                  {dataset === "365d" && (
                    <td className="py-2 pr-2 text-[11px] text-slate-400">
                      {r.stage === "STAGE2_300_10KTHB" ? "$300 (10k฿)" : "$100 Pilot"}
                    </td>
                  )}
                  <td className="py-2 pr-2">
                    <span
                      className={`rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase ${
                        v === "lighter" ? "bg-emerald-500/15 text-emerald-300" : "bg-sky-500/15 text-sky-300"
                      }`}
                    >
                      {v}
                    </span>
                  </td>
                  <td className="py-2 pr-3 font-medium text-slate-200">{r.label}</td>
                  <td className="py-2 px-2 text-right text-slate-300">{r.trades_count}</td>
                  <td className="py-2 px-2 text-right text-slate-300">{r.win_rate_pct.toFixed(1)}%</td>
                  <td
                    className={`py-2 px-2 text-right font-semibold ${
                      r.net_pnl_usd > 0 ? "text-emerald-400" : r.net_pnl_usd < 0 ? "text-rose-400" : "text-slate-400"
                    }`}
                  >
                    {r.net_pnl_usd >= 0 ? "+" : ""}${r.net_pnl_usd.toFixed(2)} ({r.return_pct >= 0 ? "+" : ""}
                    {r.return_pct.toFixed(1)}%)
                  </td>
                  <td className="py-2 px-2 text-right text-amber-300">${r.total_fee_usd.toFixed(2)}</td>
                  <td className="py-2 px-2 text-right text-sky-300">{r.profit_factor.toFixed(2)}</td>
                  <td className="py-2 px-2 text-right text-slate-300">{r.max_drawdown_pct.toFixed(2)}%</td>
                  <td className="py-2 pl-2 text-right text-slate-400">{r.longest_losing_streak ?? "-"}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      {monthlySample?.monthly && monthlySample.monthly.length > 0 && (
        <div>
          <p className="text-[11px] text-slate-400 mb-2">
            ผลรายเดือน — <span className="text-slate-200 font-medium">{monthlySample.label}</span> (
            {monthlySample.venue}, Stage 1 $100 • ชนะ {monthlySample.winning_months}/{monthlySample.total_months} เดือน)
          </p>
          <div className="grid grid-cols-3 sm:grid-cols-4 md:grid-cols-6 gap-2">
            {monthlySample.monthly.map((mo) => (
              <div
                key={mo.month}
                className={`rounded-lg border p-2 text-center text-[11px] ${
                  mo.net_pnl_usd > 0
                    ? "border-emerald-500/30 bg-emerald-500/10"
                    : mo.net_pnl_usd < 0
                    ? "border-rose-500/30 bg-rose-500/10"
                    : "border-slate-800 bg-slate-950/60"
                }`}
              >
                <p className="text-slate-400">{mo.month}</p>
                <p
                  className={`font-bold ${
                    mo.net_pnl_usd > 0 ? "text-emerald-300" : mo.net_pnl_usd < 0 ? "text-rose-300" : "text-slate-300"
                  }`}
                >
                  {mo.net_pnl_usd >= 0 ? "+" : ""}${mo.net_pnl_usd.toFixed(2)}
                </p>
                <p className="text-[10px] text-slate-500">{mo.trades} ไม้</p>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
};
