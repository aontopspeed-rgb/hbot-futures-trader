import React from "react";
import { BrainCircuit, Scale } from "lucide-react";
import type { AiDecisionRow, ShadowSummary } from "../types";

interface Props {
  decisions: AiDecisionRow[];
  shadow: ShadowSummary | null;
}

export const AiDecisionFeed: React.FC<Props> = ({ decisions, shadow }) => {
  return (
    <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4 flex flex-col gap-3">
      <div className="flex items-center justify-between">
        <h2 className="text-sm font-semibold text-white flex items-center gap-1.5">
          <BrainCircuit className="w-4 h-4 text-sky-400" />
          Gemini Flash Signal Filter & Shadow A/B
        </h2>
      </div>

      {shadow && (
        <div className="rounded-lg border border-sky-500/25 bg-sky-500/5 p-3 grid grid-cols-3 gap-2 text-center text-xs">
          <div>
            <p className="text-slate-400 flex items-center justify-center gap-1">
              <Scale className="w-3 h-3" /> แม่นยำการคัดออก
            </p>
            <p className="text-sm font-bold text-sky-300">{Number(shadow.reject_accuracy_pct).toFixed(1)}%</p>
          </div>
          <div>
            <p className="text-slate-400">กันขาดทุนได้</p>
            <p className="text-sm font-bold text-emerald-400">+${Number(shadow.loss_avoided_usd).toFixed(2)}</p>
          </div>
          <div>
            <p className="text-slate-400">มูลค่า AI สุทธิ</p>
            <p
              className={`text-sm font-bold ${
                Number(shadow.net_ai_value_usd) >= 0 ? "text-emerald-400" : "text-rose-400"
              }`}
            >
              {Number(shadow.net_ai_value_usd) >= 0 ? "+" : ""}
              ${Number(shadow.net_ai_value_usd).toFixed(2)}
            </p>
          </div>
        </div>
      )}

      <div className="space-y-2 max-h-64 overflow-y-auto pr-1">
        {decisions.length === 0 ? (
          <p className="text-xs text-slate-500 py-6 text-center">ยังไม่มีประวัติการกรองสัญญาณจาก Gemini Flash</p>
        ) : (
          decisions.map((d) => (
            <div key={d.id} className="rounded-lg border border-slate-800 bg-slate-950/70 p-2.5 text-xs">
              <div className="flex items-center justify-between gap-2">
                <span className="font-semibold text-white">
                  {d.symbol} {d.side} • <span className="text-slate-400 font-normal">{d.strategy}</span>
                </span>
                <span
                  className={`rounded px-1.5 py-0.5 text-[10px] font-bold ${
                    d.decision === "APPROVE"
                      ? "bg-emerald-500/20 text-emerald-300"
                      : d.decision === "REJECT"
                      ? "bg-amber-500/20 text-amber-300"
                      : "bg-slate-700 text-slate-300"
                  }`}
                >
                  {d.decision} {(Number(d.confidence) * 100).toFixed(0)}%
                </span>
              </div>
              <p className="mt-1 text-slate-300 leading-snug">{d.reason_th ?? "-"}</p>
              <p className="mt-1 text-[10px] text-slate-500">
                {d.model_name} • {d.latency_ms}ms
              </p>
            </div>
          ))
        )}
      </div>
    </div>
  );
};
