import React, { useEffect, useState } from "react";
import type { Session } from "@supabase/supabase-js";
import { supabase } from "./lib/supabase";
import { AuthGate } from "./components/AuthGate";
import { HeaderBar } from "./components/HeaderBar";
import { KpiCards } from "./components/KpiCards";
import { EquityChart } from "./components/EquityChart";
import { OpenPositionCard } from "./components/OpenPositionCard";
import { AiDecisionFeed } from "./components/AiDecisionFeed";
import { BacktestArenaPanel } from "./components/BacktestArenaPanel";
import { AdaptiveBrainPanel } from "./components/AdaptiveBrainPanel";
import { TradeHistoryTable } from "./components/TradeHistoryTable";
import type {
  AiDecisionRow,
  ArenaReport,
  BotConfig,
  Heartbeat,
  PositionRow,
  ShadowSummary,
  TradeRow,
} from "./types";

const DEMO_CONFIG: BotConfig = {
  owner_id: "demo",
  ai_mode: "AI_HYBRID",
  exchange_mode: "paper",
  is_paused: false,
  kill_switch: false,
  initial_capital: 100,
  daily_loss_limit_pct: 0.03,
  equity_floor_usd: 80,
};

export default function App() {
  const [session, setSession] = useState<Session | null>(null);
  const [demoMode, setDemoMode] = useState(false);
  const [config, setConfig] = useState<BotConfig>(DEMO_CONFIG);
  const [heartbeat, setHeartbeat] = useState<Heartbeat | null>(null);
  const [position, setPosition] = useState<PositionRow | null>(null);
  const [trades, setTrades] = useState<TradeRow[]>([]);
  const [decisions, setDecisions] = useState<AiDecisionRow[]>([]);
  const [shadow, setShadow] = useState<ShadowSummary | null>(null);
  const [equityPoints, setEquityPoints] = useState<{ ts: string; equity: number }[]>([]);
  const [arena, setArena] = useState<ArenaReport | null>(null);
  const [stress365, setStress365] = useState<ArenaReport | null>(null);

  useEffect(() => {
    fetch("/backtest_arena_latest.json")
      .then((r) => (r.ok ? r.json() : null))
      .then((data: ArenaReport | null) => {
        if (data) setArena(data);
      })
      .catch(() => {});
    fetch("/stress_365d_latest.json")
      .then((r) => (r.ok ? r.json() : null))
      .then((data: ArenaReport | null) => {
        if (data) setStress365(data);
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    if (!supabase) return;
    supabase.auth.getSession().then(({ data }) => setSession(data.session));
    const { data: listener } = supabase.auth.onAuthStateChange((_ev, s) => setSession(s));
    return () => listener.subscription.unsubscribe();
  }, []);

  useEffect(() => {
    const sb = supabase;
    if (!sb || !session) return;
    const loadAll = async () => {
      const [cfgRes, hbRes, posRes, trRes, aiRes, shRes, eqRes] = await Promise.all([
        sb.from("bot_config").select("*").maybeSingle(),
        sb.from("bot_heartbeat").select("*").limit(1).maybeSingle(),
        sb.from("positions").select("*").eq("status", "OPEN").order("opened_at", { ascending: false }).limit(1).maybeSingle(),
        sb.from("trades").select("*").order("closed_at", { ascending: false }).limit(200),
        sb.from("ai_decisions").select("*").order("created_at", { ascending: false }).limit(20),
        sb.from("v_ai_shadow_ab_summary").select("*").maybeSingle(),
        sb.from("equity_snapshots").select("recorded_at,equity_usd").order("recorded_at", { ascending: false }).limit(100),
      ]);
      if (cfgRes.data) setConfig(cfgRes.data as BotConfig);
      if (hbRes.data) setHeartbeat(hbRes.data as Heartbeat);
      setPosition((posRes.data as PositionRow) ?? null);
      if (trRes.data) setTrades(trRes.data as TradeRow[]);
      if (aiRes.data) setDecisions(aiRes.data as AiDecisionRow[]);
      if (shRes.data) setShadow(shRes.data as ShadowSummary);
      if (eqRes.data) {
        setEquityPoints(
          [...eqRes.data].reverse().map((r: { recorded_at: string; equity_usd: number }) => ({
            ts: new Date(r.recorded_at).toLocaleString("th-TH", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }),
            equity: Number(r.equity_usd),
          }))
        );
      }
    };
    loadAll();
    const timer = setInterval(loadAll, 15_000);
    return () => clearInterval(timer);
  }, [session]);

  const sendCommand = async (command: string) => {
    if (demoMode || !supabase || !session) {
      if (command === "MODE_HYBRID") setConfig((c) => ({ ...c, ai_mode: "AI_HYBRID" }));
      if (command === "MODE_RULE") setConfig((c) => ({ ...c, ai_mode: "RULE_ONLY" }));
      if (command === "PAUSE") setConfig((c) => ({ ...c, is_paused: true }));
      if (command === "RESUME") setConfig((c) => ({ ...c, is_paused: false }));
      if (command === "KILL") setConfig((c) => ({ ...c, kill_switch: true, is_paused: true }));
      return;
    }
    await supabase.from("bot_commands").insert({
      owner_id: session.user.id,
      command,
      source: "DASHBOARD",
      status: "PENDING",
    });
  };

  if (!session && !demoMode) {
    return <AuthGate onEnterDemo={() => setDemoMode(true)} />;
  }

  const combinedArena =
    stress365?.results.find(
      (r) => r.stage === "STAGE1_100" && r.label === "h1_pullback_cta" && r.window === "FULL" && r.venue === "hyperliquid"
    ) ??
    arena?.results.find((r) => r.label === "round2_combined" && r.window === "FULL" && r.venue === "hyperliquid") ??
    arena?.results.find((r) => r.window === "FULL");
  const displayEquityPoints = demoMode && combinedArena ? combinedArena.equity_curve : equityPoints;
  const displayEquity =
    demoMode && combinedArena
      ? combinedArena.end_equity
      : heartbeat
      ? Number(heartbeat.current_equity)
      : config.initial_capital;

  return (
    <div className="min-h-screen bg-[#070b14] text-slate-100">
      <div className="max-w-7xl mx-auto p-4 md:p-6 space-y-4">
        <HeaderBar
          config={config}
          heartbeat={heartbeat}
          demoMode={demoMode}
          onToggleAiMode={() => sendCommand(config.ai_mode === "AI_HYBRID" ? "MODE_RULE" : "MODE_HYBRID")}
          onTogglePause={() => sendCommand(config.is_paused ? "RESUME" : "PAUSE")}
          onKillSwitch={() => sendCommand("KILL")}
          onSignOut={
            session && supabase
              ? () => {
                  void supabase?.auth.signOut();
                }
              : undefined
          }
        />

        <KpiCards config={config} equity={displayEquity} trades={trades} />

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
          <div className="lg:col-span-2">
            <EquityChart
              points={displayEquityPoints}
              title={demoMode ? "Equity Curve — Round 3 365d CTA h1_pullback_cta (Real Data)" : "Live Equity Curve ($)"}
            />
          </div>
          <OpenPositionCard position={position} symbols={config.symbols} />
        </div>

        <AdaptiveBrainPanel />

        <BacktestArenaPanel report52d={arena} report365d={stress365} />

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <AiDecisionFeed decisions={decisions} shadow={shadow} />
          <TradeHistoryTable trades={trades} />
        </div>
      </div>
    </div>
  );
}
