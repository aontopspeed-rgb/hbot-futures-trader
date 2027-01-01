import React, { useState } from "react";
import { ShieldCheck, Play } from "lucide-react";
import { supabase } from "../lib/supabase";

interface Props {
  onEnterDemo: () => void;
}

export const AuthGate: React.FC<Props> = ({ onEnterDemo }) => {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const handleLogin = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!supabase) return;
    setLoading(true);
    setError(null);
    const { error: err } = await supabase.auth.signInWithPassword({ email, password });
    if (err) setError(err.message);
    setLoading(false);
  };

  return (
    <div className="min-h-screen flex items-center justify-center p-4 bg-[#070b14]">
      <div className="w-full max-w-md rounded-2xl border border-slate-800 bg-slate-900/80 p-6 shadow-2xl">
        <div className="flex items-center gap-3 mb-4">
          <div className="p-2.5 rounded-xl bg-sky-500/15 text-sky-400">
            <ShieldCheck className="w-6 h-6" />
          </div>
          <div>
            <h1 className="text-lg font-semibold text-white">Hyperliquid Bot Terminal</h1>
            <p className="text-xs text-slate-400">พอร์ต Pilot $100 • Supabase Auth + RLS Protected</p>
          </div>
        </div>

        {supabase ? (
          <form onSubmit={handleLogin} className="space-y-3">
            <input
              type="email"
              required
              placeholder="อีเมล Supabase Auth"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              className="w-full rounded-lg bg-slate-950 border border-slate-700 px-3 py-2 text-sm text-white focus:outline-none focus:border-sky-500"
            />
            <input
              type="password"
              required
              placeholder="รหัสผ่าน"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="w-full rounded-lg bg-slate-950 border border-slate-700 px-3 py-2 text-sm text-white focus:outline-none focus:border-sky-500"
            />
            {error && <p className="text-xs text-rose-400">{error}</p>}
            <button
              type="submit"
              disabled={loading}
              className="w-full rounded-lg bg-sky-500 hover:bg-sky-400 text-slate-950 font-semibold py-2 text-sm transition disabled:opacity-50"
            >
              {loading ? "กำลังเข้าสู่ระบบ..." : "เข้าสู่ระบบ Dashboard"}
            </button>
          </form>
        ) : (
          <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-xs text-amber-200 mb-4">
            ยังไม่ได้ตั้งค่า <code className="text-amber-300">VITE_SUPABASE_URL</code> และ{" "}
            <code className="text-amber-300">VITE_SUPABASE_ANON_KEY</code> — สามารถเปิดดูผล Backtest จริงและหน้าตา
            Dashboard ในโหมดตัวอย่างได้ทันทีครับ
          </div>
        )}

        <button
          onClick={onEnterDemo}
          className="mt-4 w-full flex items-center justify-center gap-2 rounded-lg border border-slate-700 hover:bg-slate-800 py-2 text-sm text-slate-200 transition"
        >
          <Play className="w-4 h-4 text-emerald-400" />
          เปิดดูโหมดตัวอย่าง + ผล Backtest Arena จริง
        </button>
      </div>
    </div>
  );
};
