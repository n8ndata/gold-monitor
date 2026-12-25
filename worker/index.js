// Gold alert web app for Cloudflare Workers (Freebuff Sites).
// Routes: GET /api/status, POST /api/reset, static files from /public.
// Storage: D1 binding DB (table kv). Env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID.

const SYMBOL = "GC=F";
const YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/" +
  encodeURIComponent(SYMBOL) + "?interval=1d&range=1y";
const CHECK_EVERY = 60;
const THAI_OFFSET_MS = 7 * 3600 * 1000;
const MAX_ALERTS = 50;

const flatState = () => ({
  in_position: false, last_action: null, entry: null, exit_price: null,
  peak: null, initial_stop: null, tp_alerted: false,
});

function nowStr() {
  return new Date(Date.now() + THAI_OFFSET_MS).toISOString()
    .slice(0, 16).replace("T", " ");
}

function fmt(x) {
  return (x === null || x === undefined) ? "-" : Math.round(x).toLocaleString("en-US");
}

// ---------- data ----------

async function fetchDaily() {
  const res = await fetch(YAHOO_URL, {
    headers: { "User-Agent": "Mozilla/5.0" },
    cf: { cacheTtl: 60, cacheEverything: true },
  });
  if (!res.ok) throw new Error("Yahoo Finance HTTP " + res.status);
  const data = await res.json();
  const result = data && data.chart && data.chart.result && data.chart.result[0];
  if (!result || !result.timestamp) throw new Error("อ่านข้อมูลราคาทองคำไม่ได้");
  const meta = result.meta;
  const q = result.indicators.quote[0];
  const closes = [], highs = [], lows = [], timestamps = [];
  for (let i = 0; i < result.timestamp.length; i++) {
    const c = q.close[i], h = q.high[i], l = q.low[i];
    if (c === null || c === undefined || h === null || h === undefined ||
        l === null || l === undefined) continue;
    closes.push(Number(c));
    highs.push(Number(h));
    lows.push(Number(l));
    timestamps.push(Number(result.timestamp[i]));
  }
  if (!closes.length) throw new Error("ไม่มีข้อมูลราคาทองคำ");
  const price = Number(meta.regularMarketPrice || closes[closes.length - 1]);
  const last = closes.length - 1;
  closes[last] = price;
  highs[last] = Math.max(highs[last], price);
  lows[last] = Math.min(lows[last], price);
  return { price, highs, lows, closes, timestamps };
}

// ---------- indicators ----------

function ema(values, period) {
  const k = 2.0 / (period + 1);
  const out = [values[0]];
  for (let i = 1; i < values.length; i++) {
    out.push(values[i] * k + out[i - 1] * (1 - k));
  }
  return out;
}

function rsi(closes, period = 14) {
  if (closes.length < period + 1) return 50.0;
  let gains = 0, losses = 0;
  for (let i = 1; i <= period; i++) {
    const d = closes[i] - closes[i - 1];
    gains += Math.max(d, 0);
    losses += Math.max(-d, 0);
  }
  let avgGain = gains / period, avgLoss = losses / period;
  for (let i = period + 1; i < closes.length; i++) {
    const d = closes[i] - closes[i - 1];
    avgGain = (avgGain * (period - 1) + Math.max(d, 0)) / period;
    avgLoss = (avgLoss * (period - 1) + Math.max(-d, 0)) / period;
  }
  if (avgLoss === 0) return 100.0;
  const rs = avgGain / avgLoss;
  return 100.0 - 100.0 / (1.0 + rs);
}

function atr(highs, lows, closes, period = 14) {
  if (closes.length < 2) return closes[closes.length - 1] * 0.01;
  const trs = [];
  for (let i = 1; i < closes.length; i++) {
    trs.push(Math.max(
      highs[i] - lows[i],
      Math.abs(highs[i] - closes[i - 1]),
      Math.abs(lows[i] - closes[i - 1]),
    ));
  }
  let a = trs.slice(0, period).reduce((s, v) => s + v, 0) / Math.min(period, trs.length);
  for (let i = period; i < trs.length; i++) {
    a = (a * (period - 1) + trs[i]) / period;
  }
  return a;
}

function indicators(price, highs, lows, closes) {
  const e20 = ema(closes, 20), e50 = ema(closes, 50);
  const n = closes.length;
  const supFrom = n > 21 ? n - 21 : 0;
  const supTo = n - 1;
  let sup = Infinity, res = -Infinity;
  for (let i = supFrom; i < supTo; i++) {
    if (lows[i] < sup) sup = lows[i];
    if (highs[i] > res) res = highs[i];
  }
  return {
    price,
    ema20: e20[e20.length - 1],
    ema20_prev: e20.length > 1 ? e20[e20.length - 2] : e20[e20.length - 1],
    ema50: e50[e50.length - 1],
    rsi: rsi(closes),
    atr: atr(highs, lows, closes),
    support: sup,
    resistance: res,
    prev_close: n > 1 ? closes[n - 2] : closes[n - 1],
  };
}

// ---------- storage (D1) ----------

let schemaReady = false;

async function ensureSchema(db) {
  if (schemaReady) return;
  await db.prepare(
    "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
  ).run();
  schemaReady = true;
}

async function kvGet(db, key, fallback) {
  const row = await db.prepare("SELECT value FROM kv WHERE key = ?").bind(key).first();
  if (!row) return fallback;
  try { return JSON.parse(row.value); } catch (e) { return fallback; }
}

async function kvPut(db, key, value) {
  await db.prepare(
    "INSERT INTO kv (key, value) VALUES (?, ?) " +
    "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
  ).bind(key, JSON.stringify(value)).run();
}

// ---------- alerts ----------

async function sendTelegram(env, text) {
  const token = env.TELEGRAM_BOT_TOKEN;
  const chatId = env.TELEGRAM_CHAT_ID;
  if (!token || !chatId) return false;
  try {
    const body = new URLSearchParams({ chat_id: chatId, text }).toString();
    const res = await fetch("https://api.telegram.org/bot" + token + "/sendMessage", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body,
    });
    return res.ok;
  } catch (e) {
    console.log("Telegram send failed: " + (e && e.message));
    return false;
  }
}

// ---------- signal rules ----------

function evaluate(ind, st) {
  const p = ind.price, e20 = ind.ema20, e50 = ind.ema50;
  const r = ind.rsi, a = ind.atr;
  const sup = ind.support, res = ind.resistance, prev = ind.prev_close;
  const events = [];

  if (!st.in_position) {
    const exitP = st.exit_price;
    const rebuy = Boolean(exitP) && p <= exitP - 1.5 * a && r <= 38;
    const dip = r <= 35 && p <= sup + 0.5 * a;
    const rebound = prev <= ind.ema20_prev && p > e20 && r > 45;
    if (rebuy || dip || rebound) {
      let title, why;
      if (rebuy) {
        title = "🟢 RE-BUY: ถึงโซนซื้อรอบใหม่หลังขายไปแล้ว";
        why = "ราคาลงจากจุดขายเกิน 1.5 ATR และ RSI ต่ำ";
      } else if (dip) {
        title = "🟢 BUY: ราคาเข้าโซนแนวรับ (ซื้อรับเด้ง)";
        why = "RSI ≤ 35 และราคาใกล้แนวรับ";
      } else {
        title = "🟢 BUY: ราคากลับขึ้นผ่าน EMA20 (ซื้อเมื่อยืนยัน)";
        why = "ปิดเหนือ EMA20 และ RSI > 45";
      }
      const stop = p - 1.5 * a;
      const target = p + 3.0 * a;
      Object.assign(st, {
        in_position: true, last_action: "BUY", entry: p, peak: p,
        initial_stop: stop, tp_alerted: false,
      });
      events.push([title, [
        why,
        `ราคา: ${fmt(p)} | RSI: ${r.toFixed(1)} | EMA20: ${fmt(e20)} | EMA50: ${fmt(e50)}`,
        `แนวรับ: ${fmt(sup)} | แนวต้าน: ${fmt(res)} | ATR: ${a.toFixed(1)}`,
        `แผน: เข้าซื้อใกล้ ${fmt(p)} | ตัดขาดทุน ${fmt(stop)} | เป้าหมายแรก ${fmt(target)}`,
        "คำเตือน: เป็นสัญญาณตามกฎ ไม่ใช่การรับประกันกำไร",
      ]]);
      return { events, state: st };
    }
  } else {
    const entry = st.entry;
    st.peak = Math.max(st.peak || p, p);
    const trail = Math.max(st.initial_stop || entry - 1.5 * a, st.peak - 2.0 * a);
    st.trail_stop = trail;
    if (p <= trail) {
      const reason = st.peak > entry
        ? "ลงต่อไปตาม trailed stop (ราคาลงจากจุดสูงสุด 2 ATR)"
        : "หลุดจุดตัดขาดทุน";
      const peak = st.peak;
      Object.assign(st, {
        in_position: false, last_action: "EXIT", exit_price: p, tp_alerted: false,
      });
      const nextSup = Math.min(sup, p - 1.5 * a);
      events.push(["🔴 EXIT: ควรขายออกก่อน", [
        reason,
        `ราคา: ${fmt(p)} | จุดเข้า: ${fmt(entry)} | จุดสูงสุดระหว่างถือ: ${fmt(peak)}`,
        `จุดตัดขาดทุน/ trailed stop: ${fmt(trail)} | RSI: ${r.toFixed(1)}`,
        `รอซื้อใหม่: รอราคาลงต่ำกว่า ${fmt(p - 1.5 * a)} แล้ว RSI ต่ำกว่า 38 หรือเด้งกลับผ่าน EMA20`,
        `แนวรับถัดไปที่ต้องจับตา: ประมาณ ${fmt(nextSup)}`,
      ]]);
      return { events, state: st };
    }

    const tp1 = entry + 2.0 * a;
    if (!st.tp_alerted && (p >= tp1 || r >= 70)) {
      st.tp_alerted = true;
      events.push(["🟡 TAKE PROFIT: ขายทำกำไรบางส่วน", [
        "ราคาถึงเป้าหมายแรก หรือ RSI ≥ 70 (อาจย่อตัว)",
        `ราคา: ${fmt(p)} | จุดเข้า: ${fmt(entry)} | กำไรประมาณ ${((p - entry) / entry * 100).toFixed(1)}%`,
        `เป้าหมายแรก: ${fmt(tp1)} | แนวต้าน: ${fmt(res)}`,
        `ถือส่วนที่เหลือต่อได้ ถ้าไม่หลุด trailed stop ${fmt(trail)}`,
      ]]);
      return { events, state: st };
    }
  }

  return { events, state: st };
}

// ---------- snapshot ----------

function chartData(closes, timestamps) {
  const e20 = ema(closes, 20), e50 = ema(closes, 50);
  const n = Math.min(90, closes.length);
  const labels = timestamps.slice(-n).map((t) => {
    const d = new Date(t * 1000 + THAI_OFFSET_MS);
    return String(d.getUTCDate()).padStart(2, "0") + "/" +
      String(d.getUTCMonth() + 1).padStart(2, "0");
  });
  const tail = (arr) => arr.slice(-n).map((v) => Math.round(v * 100) / 100);
  return { labels, close: tail(closes), ema20: tail(e20), ema50: tail(e50) };
}

function buildSnapshot(ind, st, closes, timestamps, env, alerts) {
  const p = ind.price, r = ind.rsi, a = ind.atr;
  const e20 = ind.ema20, e50 = ind.ema50, sup = ind.support;
  const res = ind.resistance, prev = ind.prev_close;
  const inPos = st.in_position;
  const entry = st.entry;
  const exitP = st.exit_price;
  const trail = st.trail_stop || st.initial_stop;
  const buyDipMax = sup + 0.5 * a;
  const rebuyBelow = exitP ? exitP - 1.5 * a : null;
  const trend = (p > e20 && e20 > e50) ? "ขาขึ้น"
    : (p < e20 && e20 < e50) ? "ขาลง" : "ผสม";

  const rules = [
    {
      side: "buy", name: "ซื้อรับเด้งที่แนวรับ",
      cond: `ราคา ≤ ${fmt(buyDipMax)} และ RSI ≤ 35`,
      active: !inPos && p <= buyDipMax && r <= 35,
    },
    {
      side: "buy", name: "ซื้อเมื่อราคายืนยัน",
      cond: `ปิดเหนือ EMA20 (${fmt(e20)}) และ RSI > 45`,
      active: !inPos && prev <= ind.ema20_prev && p > e20 && r > 45,
    },
    {
      side: "tp", name: "ขายทำกำไรบางส่วน",
      cond: inPos ? `ราคา ≥ ${fmt(entry + 2 * a)} หรือ RSI ≥ 70` : "รอเข้าซื้อก่อน",
      active: inPos && !st.tp_alerted && (p >= entry + 2 * a || r >= 70),
    },
    {
      side: "exit", name: "ขายออกก่อน (ตัดขาดทุน / trailed stop)",
      cond: (inPos && trail !== null && trail !== undefined)
        ? `ราคา ≤ ${fmt(trail)}` : "รอเข้าซื้อก่อน",
      active: inPos && trail !== null && trail !== undefined && p <= trail,
    },
    {
      side: "rebuy", name: "ซ้อนซื้อรอบใหม่หลังขาย",
      cond: rebuyBelow !== null
        ? `ราคา ≤ ${fmt(rebuyBelow)} และ RSI ≤ 38` : "รอสัญญาณขายก่อน",
      active: !inPos && rebuyBelow !== null && p <= rebuyBelow && r <= 38,
    },
  ];

  return {
    updated_at: nowStr(),
    price: p,
    change_pct: prev ? (p - prev) / prev * 100 : 0.0,
    trend,
    rsi_state: r <= 35 ? "ต่ำ (Oversold)" : r >= 70 ? "สูง (Overbought)" : "กลาง",
    indicators: {
      ema20: e20, ema50: e50, rsi: r, atr: a,
      support: sup, resistance: res, prev_close: prev,
    },
    state: st,
    rules,
    plan: {
      buy_dip_max: buyDipMax,
      confirm_above: e20,
      rebuy_below: rebuyBelow,
      entry,
      stop: trail,
      tp1: inPos ? entry + 2 * a : null,
      tp_full: inPos ? entry + 3 * a : null,
    },
    chart: chartData(closes, timestamps),
    telegram: Boolean(env.TELEGRAM_BOT_TOKEN && env.TELEGRAM_CHAT_ID),
    check_every: CHECK_EVERY,
    alerts,
  };
}

// ---------- request handling ----------

async function runCheck(env) {
  if (!env.DB) throw new Error("ยังไม่ได้ผูกฐานข้อมูล D1 (binding DB)");
  const db = env.DB;
  await ensureSchema(db);

  const { price, highs, lows, closes, timestamps } = await fetchDaily();
  const ind = indicators(price, highs, lows, closes);

  const prevState = await kvGet(db, "state", flatState());
  const { events, state } = evaluate(ind, JSON.parse(JSON.stringify(prevState)));
  if (JSON.stringify(state) !== JSON.stringify(prevState)) {
    await kvPut(db, "state", state);
  }

  let alerts = await kvGet(db, "alerts", []);
  if (!Array.isArray(alerts)) alerts = [];
  for (const ev of events) {
    const nextId = alerts.length ? Math.max(...alerts.map((a) => a.id)) + 1 : 1;
    const entry = { id: nextId, time: nowStr(), title: ev[0], lines: ev[1] };
    alerts.unshift(entry);
    alerts = alerts.slice(0, MAX_ALERTS);
    await kvPut(db, "alerts", alerts);
    await sendTelegram(env, `[${entry.time}] ${entry.title}\n${entry.lines.join("\n")}`);
  }

  return buildSnapshot(ind, state, closes, timestamps, env, alerts.slice(0, 30));
}

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;
    try {
      if (path === "/api/status") {
        if (request.method !== "GET") return json({ error: "method not allowed" }, 405);
        return json(await runCheck(env));
      }
      if (path === "/api/reset") {
        if (request.method !== "POST") return json({ error: "method not allowed" }, 405);
        await ensureSchema(env.DB);
        await env.DB.batch([
          env.DB.prepare("DELETE FROM kv WHERE key = ?").bind("state"),
          env.DB.prepare("DELETE FROM kv WHERE key = ?").bind("alerts"),
        ]);
        await runCheck(env);
        return json({ ok: true });
      }
      if (path === "/" || path === "/index.html") {
        return env.ASSETS.fetch(new Request(new URL("/index.html", url).toString(), {
          headers: { "User-Agent": request.headers.get("User-Agent") || "gold-monitor" },
        }));
      }
      return env.ASSETS.fetch(request);
    } catch (e) {
      return json({ error: "server_error", message: String((e && e.message) || e) }, 502);
    }
  },
};

// Exported for local logic tests.
export { evaluate, indicators, fetchDaily };
