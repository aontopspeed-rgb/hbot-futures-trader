import React, { useState } from "react";
import { Activity, Pause, Play, ShieldAlert, BrainCircuit, Cog, LogOut } from "lucide-react";
import type { BotConfig, Heartbeat } from "../types";

interface Props {
  config: BotConfig;
  heartbeat: Heartbeat | null;
  demoMode: boolean;
  onToggleAiMode: () => void;
  onTogglePause: () => void;
  onKillSwitch: () => void;
  onSignOut?: () => void;
}

const REGIME_STYLE: Record<string, string> = {
  TRENDING_UP: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  TRENDING_DOWN: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  RANGING: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  HIGH_RISK: "bg-red-600/20 text-red-300 border-red-500/40",
};

export const HeaderBar: React.FC<Props> = ({
  config,
  heartbeat,
  demoMode,
  onToggleAiMode,
  onTogglePause,
  onKillSwitch,
  onSignOut,
}) => {
  const [confirmKill, setConfirmKill] = useState(false);

  const ageSec = heartbeat ? Math.max(0, Math.round((Date.now() - Date.parse(heartbeat.last_seen_at)) / 1000)) : 9999;
  const isOnline = demoMode || ageSec <= 240;
  const regime = heartbeat?.last_regime ?? "RANGING";

  return (
    <>
      <header className="flex flex-col gap-3 md:flex-row md:items-center md:justify-between border-b border-slate-800 pb-4">
        <div className="flex flex-wrap items-center gap-2.5">
          <h1 className="text-xl font-bold tracking-tight text-white">HBot Futures</h1>
          <span
            className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-medium ${
              isOnline
                ? "border-emerald-500/30 bg-emerald-500/15 text-emerald-300"
                : "border-rose-500/30 bg-rose-500/15 text-rose-300"
            }`}
          >
            <Activity className="w-3.5 h-3.5" />
            {demoMode ? "DEMO PREVIEW" : isOnline ? "ONLINE" : `OFFLINE (${ageSec}s)`}
          </span>
          <span className={`rounded-full border px-2.5 py-0.5 text-xs font-medium ${REGIME_STYLE[regime] ?? "border-slate-700 text-slate-300"}`}>
            {regime}
          </span>
          <span className="rounded-full border border-slate-700 bg-slate-800/70 px-2.5 py-0.5 text-xs text-slate-300 uppercase">
            {heartbeat?.exchange_venue || config.exchange_venue
              ? `${heartbeat?.exchange_venue || config.exchange_venue} • ${config.exchange_mode}`
              : config.exchange_mode}
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            onClick={onToggleAiMode}
            className={`inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-semibold transition ${
              config.ai_mode === "AI_HYBRID"
                ? "border-sky-500/40 bg-sky-500/15 text-sky-300 hover:bg-sky-500/25"
                : "border-slate-700 bg-slate-800 text-slate-200 hover:bg-slate-700"
            }`}
          >
            {config.ai_mode === "AI_HYBRID" ? <BrainCircuit className="w-3.5 h-3.5" /> : <Cog className="w-3.5 h-3.5" />}
            {config.ai_mode}
          </button>

          <button
            onClick={onTogglePause}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3 py-1.5 text-xs font-semibold text-slate-200 transition"
          >
            {config.is_paused ? <Play className="w-3.5 h-3.5 text-emerald-400" /> : <Pause className="w-3.5 h-3.5 text-amber-400" />}
            {config.is_paused ? "เปิดทำงานต่อ" : "พักบอท"}
          </button>

          <button
            onClick={() => setConfirmKill(true)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-rose-500/40 bg-rose-500/15 hover:bg-rose-500/30 px-3 py-1.5 text-xs font-semibold text-rose-300 transition"
          >
            <ShieldAlert className="w-3.5 h-3.5" />
            Kill Switch
          </button>

          {onSignOut && (
            <button
              onClick={onSignOut}
              className="rounded-lg border border-slate-800 p-1.5 text-slate-400 hover:text-white transition"
              title="ออกจากระบบ"
            >
              <LogOut className="w-4 h-4" />
            </button>
          )}
        </div>
      </header>

      {confirmKill && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4">
          <div className="w-full max-w-sm rounded-2xl border border-rose-500/40 bg-slate-900 p-5 shadow-2xl">
            <h2 className="text-base font-bold text-rose-300 flex items-center gap-2">
              <ShieldAlert className="w-5 h-5" />
              ยืนยันเปิด Emergency Kill Switch
            </h2>
            <p className="mt-2 text-xs text-slate-300 leading-relaxed">
              ระบบจะส่งคำสั่งหยุดบอทถาวรและปิดโพซิชันที่เปิดอยู่ทันทีด้วย Market Order — ต้องปลดล็อกเองใน Supabase ก่อนกลับมาเทรดต่อครับ
            </p>
            <div className="mt-4 flex justify-end gap-2">
              <button
                onClick={() => setConfirmKill(false)}
                className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs text-slate-300 hover:bg-slate-800"
              >
                ยกเลิก
              </button>
              <button
                onClick={() => {
                  onKillSwitch();
                  setConfirmKill(false);
                }}
                className="rounded-lg bg-rose-600 hover:bg-rose-500 px-3 py-1.5 text-xs font-semibold text-white"
              >
                ยืนยันหยุดฉุกเฉิน
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
};
