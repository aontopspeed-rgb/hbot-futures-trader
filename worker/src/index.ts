export interface Env {
  SUPABASE_URL: string;
  SUPABASE_SERVICE_ROLE_KEY: string;
  BOT_OWNER_ID: string;
  TELEGRAM_BOT_TOKEN: string;
  ALLOWED_TELEGRAM_CHAT_ID: string;
  TELEGRAM_WEBHOOK_SECRET: string;
}

interface TelegramUpdate {
  message?: {
    chat: { id: number | string };
    text?: string;
  };
}

interface HeartbeatRow {
  status: string;
  exchange_mode: string;
  ai_mode: string;
  current_equity: number;
  open_positions_count: number;
  last_regime: string | null;
  last_seen_at: string;
  watchdog_alerted_at: string | null;
}

const OFFLINE_THRESHOLD_MS = 240_000;
const REALERT_COOLDOWN_MS = 15 * 60_000;

function supabaseHeaders(env: Env): Record<string, string> {
  const headers: Record<string, string> = {
    apikey: env.SUPABASE_SERVICE_ROLE_KEY,
    "Content-Type": "application/json",
    Prefer: "return=representation",
  };
  if (!env.SUPABASE_SERVICE_ROLE_KEY.startsWith("sb_secret_")) {
    headers.Authorization = `Bearer ${env.SUPABASE_SERVICE_ROLE_KEY}`;
  }
  return headers;
}

async function sendTelegram(env: Env, chatId: string, text: string): Promise<void> {
  await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      chat_id: chatId,
      text,
      parse_mode: "HTML",
      disable_web_page_preview: true,
    }),
  });
}

async function enqueueCommand(env: Env, command: string): Promise<void> {
  await fetch(`${env.SUPABASE_URL}/rest/v1/bot_commands`, {
    method: "POST",
    headers: supabaseHeaders(env),
    body: JSON.stringify({
      owner_id: env.BOT_OWNER_ID,
      command,
      source: "TELEGRAM",
      status: "PENDING",
    }),
  });
}

async function fetchHeartbeat(env: Env): Promise<HeartbeatRow | null> {
  const url =
    `${env.SUPABASE_URL}/rest/v1/bot_heartbeat` +
    `?owner_id=eq.${encodeURIComponent(env.BOT_OWNER_ID)}&bot_instance=eq.primary&limit=1`;
  const resp = await fetch(url, { headers: supabaseHeaders(env) });
  if (!resp.ok) return null;
  const rows = (await resp.json()) as HeartbeatRow[];
  return rows[0] ?? null;
}

async function markWatchdogAlerted(env: Env): Promise<void> {
  const url =
    `${env.SUPABASE_URL}/rest/v1/bot_heartbeat` +
    `?owner_id=eq.${encodeURIComponent(env.BOT_OWNER_ID)}&bot_instance=eq.primary`;
  await fetch(url, {
    method: "PATCH",
    headers: supabaseHeaders(env),
    body: JSON.stringify({ watchdog_alerted_at: new Date().toISOString() }),
  });
}

function formatStatusReply(hb: HeartbeatRow | null): string {
  if (!hb) return "ℹ️ ยังไม่พบข้อมูล Heartbeat ของบอทใน Supabase";
  const ageSec = Math.max(0, Math.round((Date.now() - Date.parse(hb.last_seen_at)) / 1000));
  const onlineIcon = ageSec <= 240 ? "🟢 ONLINE" : "🔴 OFFLINE";
  return [
    `<b>${onlineIcon}</b> (อัปเดตล่าสุด ${ageSec} วิที่แล้ว)`,
    `โหมดกระดาน: <code>${hb.exchange_mode}</code> | AI: <code>${hb.ai_mode}</code>`,
    `สถานะ: <b>${hb.status}</b> | Regime: <code>${hb.last_regime ?? "-"}</code>`,
    `Equity: <b>$${Number(hb.current_equity).toFixed(2)}</b> | ไม้เปิดอยู่: ${hb.open_positions_count}`,
  ].join("\n");
}

async function handleTelegramWebhook(request: Request, env: Env): Promise<Response> {
  const secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token");
  if (!env.TELEGRAM_WEBHOOK_SECRET || secret !== env.TELEGRAM_WEBHOOK_SECRET) {
    return new Response("Forbidden", { status: 403 });
  }

  const update = (await request.json()) as TelegramUpdate;
  const chatId = String(update.message?.chat?.id ?? "");
  const rawText = (update.message?.text ?? "").trim();

  if (!chatId || chatId !== String(env.ALLOWED_TELEGRAM_CHAT_ID)) {
    return new Response("Ignored", { status: 200 });
  }

  const lower = rawText.toLowerCase();
  if (lower.startsWith("/status")) {
    const hb = await fetchHeartbeat(env);
    await sendTelegram(env, chatId, formatStatusReply(hb));
  } else if (lower.startsWith("/pause")) {
    await enqueueCommand(env, "PAUSE");
    await sendTelegram(env, chatId, "⏸️ ส่งคำสั่งพักบอท (PAUSE) เข้าคิวแล้วครับ");
  } else if (lower.startsWith("/resume")) {
    await enqueueCommand(env, "RESUME");
    await sendTelegram(env, chatId, "▶️ ส่งคำสั่งเปิดบอทต่อ (RESUME) เข้าคิวแล้วครับ");
  } else if (lower.startsWith("/mode hybrid")) {
    await enqueueCommand(env, "MODE_HYBRID");
    await sendTelegram(env, chatId, "🧠 ส่งคำสั่งสลับเป็น <b>AI_HYBRID</b> แล้วครับ");
  } else if (lower.startsWith("/mode rule")) {
    await enqueueCommand(env, "MODE_RULE");
    await sendTelegram(env, chatId, "⚙️ ส่งคำสั่งสลับเป็น <b>RULE_ONLY</b> แล้วครับ");
  } else if (lower.startsWith("/kill")) {
    await enqueueCommand(env, "KILL");
    await sendTelegram(env, chatId, "🚨 ส่งคำสั่ง <b>EMERGENCY KILL SWITCH</b> แล้ว — บอทจะหยุดและปิดโพซิชันทันที!");
  } else {
    await sendTelegram(
      env,
      chatId,
      [
        "<b>คำสั่งที่ใช้ได้:</b>",
        "/status — เช็กสถานะบอทและ Equity",
        "/pause — พักการเปิดไม้ใหม่ชั่วคราว",
        "/resume — เปิดบอททำงานต่อ",
        "/mode hybrid — สลับเป็น AI_HYBRID (Gemini Flash กรองสัญญาณ)",
        "/mode rule — สลับเป็น RULE_ONLY (Auto 100%)",
        "/kill — 🚨 หยุดบอทฉุกเฉินและปิดโพซิชันทันที",
      ].join("\n")
    );
  }

  return new Response("OK", { status: 200 });
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/health") {
      return Response.json({ ok: true, service: "hbot-control-worker" });
    }
    if (request.method === "POST" && url.pathname === "/telegram") {
      return handleTelegramWebhook(request, env);
    }
    return new Response("Not Found", { status: 404 });
  },

  async scheduled(_controller: ScheduledController, env: Env, ctx: ExecutionContext): Promise<void> {
    ctx.waitUntil(
      (async () => {
        const hb = await fetchHeartbeat(env);
        if (!hb) return;
        const nowMs = Date.now();
        const ageMs = nowMs - Date.parse(hb.last_seen_at);
        const lastAlertMs = hb.watchdog_alerted_at ? Date.parse(hb.watchdog_alerted_at) : 0;

        if (ageMs > OFFLINE_THRESHOLD_MS && nowMs - lastAlertMs > REALERT_COOLDOWN_MS && hb.status !== "KILLED") {
          const mins = (ageMs / 60_000).toFixed(1);
          await sendTelegram(
            env,
            env.ALLOWED_TELEGRAM_CHAT_ID,
            `🚨 <b>WATCHDOG แจ้งเตือนด่วน!</b>\nบอทไม่มีสัญญาณ Heartbeat นาน <b>${mins} นาที</b>\nสถานะล่าสุด: ${hb.status} | Equity: $${Number(hb.current_equity).toFixed(2)}\nโปรดตรวจสอบเครื่อง Mac หรือ GCP VM ทันทีครับ`
          );
          await markWatchdogAlerted(env);
        }
      })()
    );
  },
};
