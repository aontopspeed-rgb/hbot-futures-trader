import React, { useEffect, useState } from "react";
import { Cpu, ShieldCheck } from "lucide-react";

interface AdaptiveRow {
  stage: string;
  venue: string;
  strategy: string;
  mode: "STATIC" | "ADAPTIVE";
  trades_count: number;
  win_rate_pct: number;
  net_pnl_usd: number;
  return_pct: number;
  total_fee_usd: number;
  profit_factor: number;
  max_drawdown_pct: number;
  return_to_dd: number;
  longest_losing_streak: number;
}

interface AdaptiveReport {
  generated_at_utc: string;
  lookback_days: number;
  results: AdaptiveRow[];
}

export const AdaptiveBrainPanel: React.FC = () => {
  const [report, setReport] = useState<AdaptiveReport | null>(null);
  const [stageFilter, setStageFilter] = useState<"STAGE1_100" | "STAGE2_300_10KTHB">("STAGE1_100");
  const [adaptiveMode, setAdaptiveMode] = useState<"STATIC" | "APPROVAL_REQUIRED" | "AUTO_ADAPT">(
    "APPROVAL_REQUIRED"
  );

  useEffect(() => {
    fetch("/adaptive_comparison_latest.json")
      .then((r) => (r.ok ? r.json() : null))
      .then((data: AdaptiveReport | null) => {
        if (data) setReport(data);
      })
      .catch(() => {});
  }, []);

  const rows = report?.results.filter((r) => r.stage === stageFilter) ?? [];

  return (
    <div className="rounded-xl border border-indigo-500/30 bg-slate-900/75 p-4 space-y-3">
      <div className="flex flex-col lg:flex-row lg:items-center lg:justify-between gap-2">
        <div>
          <h2 className="text-sm font-semibold text-white flex items-center gap-1.5">
            <Cpu className="w-4 h-4 text-indigo-400" />
            Bounded Adaptive Trader Brain (ทำงานแบบบอท แต่คิดปรับตัวเหมือนนักเทรด)
          </h2>
          <div className="mt-1 flex flex-wrap gap-1.5 text-[10px]">
            {[
              "Risk ≤ 1.5%/ไม้",
              "Leverage ≤ 5x Isolated",
              "Equity Floor -20%",
              "Walk-Forward Backtest Gate",
            ].map((rail) => (
              <span
                key={rail}
                className="inline-flex items-center gap-1 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2 py-0.5 text-emerald-300"
              >
                <ShieldCheck className="w-3 h-3" /> {rail}
              </span>
            ))}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div className="flex rounded-lg border border-slate-700 overflow-hidden text-[11px]">
            {(["STATIC", "APPROVAL_REQUIRED", "AUTO_ADAPT"] as const).map((m) => (
              <button
                key={m}
                onClick={() => setAdaptiveMode(m)}
                className={`px-2 py-1 font-medium transition ${
                  adaptiveMode === m
                    ? "bg-indigo-500 text-white"
                    : "bg-slate-900 text-slate-300 hover:bg-slate-800"
                }`}
              >
                {m === "APPROVAL_REQUIRED" ? "APPROVAL" : m}
              </button>
            ))}
          </div>

          <div className="flex rounded-lg border border-slate-700 overflow-hidden text-[11px]">
            <button
              onClick={() => setStageFilter("STAGE1_100")}
              className={`px-2 py-1 font-medium transition ${
                stageFilter === "STAGE1_100" ? "bg-sky-500 text-slate-950" : "bg-slate-900 text-slate-300"
              }`}
            >
              $100 Pilot
            </button>
            <button
              onClick={() => setStageFilter("STAGE2_300_10KTHB")}
              className={`px-2 py-1 font-medium transition ${
                stageFilter === "STAGE2_300_10KTHB" ? "bg-sky-500 text-slate-950" : "bg-slate-900 text-slate-300"
              }`}
            >
              $300 (10k฿)
            </button>
          </div>
        </div>
      </div>

      {report ? (
        <div className="overflow-x-auto">
          <table className="w-full text-xs text-left">
            <thead className="text-slate-400 border-b border-slate-800">
              <tr>
                <th className="py-2 pr-2">Venue</th>
                <th className="py-2 pr-3">กลยุทธ์</th>
                <th className="py-2 px-2">โหมด</th>
                <th className="py-2 px-2 text-right">Net PnL</th>
                <th className="py-2 px-2 text-right">PF</th>
                <th className="py-2 px-2 text-right">MaxDD</th>
                <th className="py-2 px-2 text-right">Ret/DD</th>
                <th className="py-2 pl-2 text-right">แพ้ติด</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/60">
              {rows.map((r) => (
                <tr key={`${r.stage}-${r.venue}-${r.strategy}-${r.mode}`} className="hover:bg-slate-800/40">
                  <td className="py-2 pr-2 uppercase text-[10px] font-semibold text-slate-300">{r.venue}</td>
                  <td className="py-2 pr-3 text-slate-200">{r.strategy}</td>
                  <td className="py-2 px-2">
                    <span
                      className={`rounded px-1.5 py-0.5 text-[10px] font-bold ${
                        r.mode === "ADAPTIVE"
                          ? "bg-indigo-500/20 text-indigo-300"
                          : "bg-slate-700/70 text-slate-300"
                      }`}
                    >
                      {r.mode}
                    </span>
                  </td>
                  <td
                    className={`py-2 px-2 text-right font-semibold ${
                      r.net_pnl_usd >= 0 ? "text-emerald-400" : "text-rose-400"
                    }`}
                  >
                    {r.net_pnl_usd >= 0 ? "+" : ""}${r.net_pnl_usd.toFixed(2)} ({r.return_pct >= 0 ? "+" : ""}
                    {r.return_pct.toFixed(1)}%)
                  </td>
                  <td className="py-2 px-2 text-right text-sky-300">{r.profit_factor.toFixed(2)}</td>
                  <td className="py-2 px-2 text-right text-slate-300">{r.max_drawdown_pct.toFixed(2)}%</td>
                  <td className="py-2 px-2 text-right text-emerald-300 font-semibold">{r.return_to_dd.toFixed(2)}</td>
                  <td className="py-2 pl-2 text-right text-slate-400">{r.longest_losing_streak}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="text-xs text-slate-500">
          ยังไม่มีผลเปรียบเทียบ Static vs Adaptive — รัน <code>python -m hbot.backtest.compare_adaptive</code>
        </p>
      )}
    </div>
  );
};
