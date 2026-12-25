#!/usr/bin/env python3
"""Gold alert web app.

Serves a dashboard (index.html) and runs a background monitor that checks the
daily gold price, updates the virtual position, stores alerts and sends
Telegram messages when configured.

Run:  python3 app.py     ->  http://localhost:3000
Env:  PORT (default 3000), CHECK_INTERVAL (seconds, default 60),
      TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, AGENTMAIL_API_KEY,
      AGENTMAIL_RECIPIENT, AGENTMAIL_WEBHOOK_SECRET
"""

import json
import os
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import agentmail_agent
import gold_alert as ga

PORT = int(os.environ.get("PORT", "3000"))
CHECK_EVERY = int(os.environ.get("CHECK_INTERVAL", "60"))
BASE = Path(__file__).resolve().parent
ALERTS_FILE = BASE / "alerts.json"
LOCK = threading.Lock()

FLAT_STATE = {"in_position": False, "last_action": None, "entry": None,
              "exit_price": None, "peak": None, "initial_stop": None,
              "tp_alerted": False}


def load_alerts():
    if ALERTS_FILE.exists():
        try:
            return json.loads(ALERTS_FILE.read_text())
        except Exception:
            pass
    return []


ALERTS = load_alerts()
SNAPSHOT = {}


def now_str():
    return datetime.now(ga.THAI_TZ).strftime("%Y-%m-%d %H:%M")


def save_alerts():
    ALERTS_FILE.write_text(json.dumps(ALERTS[:50], ensure_ascii=False, indent=2))


def _send_alert_email(title, lines):
    try:
        agentmail_agent.send_alert(title, lines)
    except Exception as e:
        print(f"[agentmail] alert email failed: {e}", flush=True)


def add_alert(title, lines):
    next_id = (max(a["id"] for a in ALERTS) + 1) if ALERTS else 1
    entry = {"id": next_id, "time": now_str(), "title": title, "lines": lines}
    ALERTS.insert(0, entry)
    save_alerts()
    with (BASE / "alerts.log").open("a", encoding="utf-8") as f:
        f.write(f"[{entry['time']}] {title}\n" + "\n".join(lines) + "\n\n")
    ga.send_telegram(f"[{entry['time']}] {title}\n" + "\n".join(lines))
    if agentmail_agent.email_alerts_enabled():
        threading.Thread(
            target=_send_alert_email, args=(title, lines), daemon=True
        ).start()


def chart_data(closes, timestamps):
    e20, e50 = ga.ema(closes, 20), ga.ema(closes, 50)
    n = min(90, len(closes))
    labels = [datetime.fromtimestamp(t, ga.THAI_TZ).strftime("%d/%m")
              for t in timestamps[-n:]]
    return {
        "labels": labels,
        "close": [round(v, 2) for v in closes[-n:]],
        "ema20": [round(v, 2) for v in e20[-n:]],
        "ema50": [round(v, 2) for v in e50[-n:]],
    }


def build_snapshot(ind, st, closes, timestamps):
    p, r, a = ind["price"], ind["rsi"], ind["atr"]
    e20, e50, sup, res, prev = (ind["ema20"], ind["ema50"], ind["support"],
                                ind["resistance"], ind["prev_close"])
    in_pos = st["in_position"]
    entry = st.get("entry")
    exit_p = st.get("exit_price")
    trail = st.get("trail_stop") or st.get("initial_stop")
    buy_dip_max = sup + 0.5 * a
    rebuy_below = exit_p - 1.5 * a if exit_p else None
    trend = "ขาขึ้น" if p > e20 > e50 else "ขาลง" if p < e20 < e50 else "ผสม"

    rules = [
        {"side": "buy", "name": "ซื้อรับเด้งที่แนวรับ",
         "cond": f"ราคา ≤ {ga.fmt(buy_dip_max)} และ RSI ≤ 35",
         "active": (not in_pos) and p <= buy_dip_max and r <= 35},
        {"side": "buy", "name": "ซื้อเมื่อราคายืนยัน",
         "cond": f"ปิดเหนือ EMA20 ({ga.fmt(e20)}) และ RSI > 45",
         "active": (not in_pos) and prev <= ind["ema20_prev"] and p > e20 and r > 45},
        {"side": "tp", "name": "ขายทำกำไรบางส่วน",
         "cond": (f"ราคา ≥ {ga.fmt(entry + 2 * a)} หรือ RSI ≥ 70" if in_pos
                  else "รอเข้าซื้อก่อน"),
         "active": in_pos and not st.get("tp_alerted")
                   and (p >= entry + 2 * a or r >= 70)},
        {"side": "exit", "name": "ขายออกก่อน (ตัดขาดทุน / trailed stop)",
         "cond": f"ราคา ≤ {ga.fmt(trail)}" if (in_pos and trail is not None)
                 else "รอเข้าซื้อก่อน",
         "active": in_pos and trail is not None and p <= trail},
        {"side": "rebuy", "name": "ซ้อนซื้อรอบใหม่หลังขาย",
         "cond": (f"ราคา ≤ {ga.fmt(rebuy_below)} และ RSI ≤ 38"
                  if rebuy_below is not None else "รอสัญญาณขายก่อน"),
         "active": (not in_pos) and rebuy_below is not None
                   and p <= rebuy_below and r <= 38},
    ]

    return {
        "updated_at": now_str(),
        "price": p,
        "change_pct": (p - prev) / prev * 100 if prev else 0.0,
        "trend": trend,
        "rsi_state": "ต่ำ (Oversold)" if r <= 35 else "สูง (Overbought)" if r >= 70 else "กลาง",
        "indicators": {
            "ema20": e20, "ema50": e50, "rsi": r, "atr": a,
            "support": sup, "resistance": res, "prev_close": prev,
        },
        "state": st,
        "rules": rules,
        "plan": {
            "buy_dip_max": buy_dip_max,
            "confirm_above": e20,
            "rebuy_below": rebuy_below,
            "entry": entry,
            "stop": trail,
            "tp1": entry + 2 * a if in_pos else None,
            "tp_full": entry + 3 * a if in_pos else None,
        },
        "chart": chart_data(closes, timestamps),
        "telegram": bool(os.environ.get("TELEGRAM_BOT_TOKEN")
                         and os.environ.get("TELEGRAM_CHAT_ID")),
        "check_every": CHECK_EVERY,
    }



def email_reply_text(body, _message):
    """Build a reply for an email sent to the AgentMail inbox."""
    cmd = (body or "").strip().lower()
    with LOCK:
        snap = SNAPSHOT
        alerts = list(ALERTS[:5])

    if cmd in ("help", "ช่วย", "ช่วยเหลือ", "คำสั่ง", "?"):
        return (
            "คำสั่งที่ใช้ได้:\n"
            "status / สถานะ - ราคาและสัญญาณล่าสุด\n"
            "plan / แผน - จุดเข้า จุดตัดขาดทุน เป้าหมาย และจุดซื้อใหม่\n"
            "alerts / แจ้งเตือน - รายการแจ้งเตือนล่าสุด"
        )
    if cmd in ("alerts", "แจ้งเตือน"):
        if not alerts:
            return "ยังไม่มีรายการแจ้งเตือน"
        return "แจ้งเตือนล่าสุด:\n" + "\n".join(
            f"- [{a['time']}] {a['title']}" for a in alerts
        )
    if not snap or "price" not in snap:
        return "ยังไม่มีข้อมูลราคาทองคำ ระบบกำลังดึงข้อมูลรอบแรก กรุณาลองใหม่ภายหลัง"

    ind, plan, state = snap["indicators"], snap["plan"], snap["state"]
    if cmd in ("plan", "แผน"):
        lines = [
            f"โซนซื้อรับเด้ง: ≤ {ga.fmt(plan['buy_dip_max'])} และ RSI ≤ 35",
            f"ซื้อเมื่อยืนยัน: ปิดเหนือ EMA20 {ga.fmt(plan['confirm_above'])} และ RSI > 45",
            "จุดซื้อใหม่หลังขาย: "
            + (f"≤ {ga.fmt(plan['rebuy_below'])} และ RSI ≤ 38"
               if plan["rebuy_below"] is not None else "รอสัญญาณขายก่อน"),
        ]
        if state.get("in_position"):
            lines.extend([
                f"สถานะ: ถือไม้ที่ {ga.fmt(plan['entry'])}",
                f"จุดตัดขาดทุน: {ga.fmt(plan['stop'])}",
                f"เป้าหมายแรก: {ga.fmt(plan['tp1'])}",
                f"เป้าหมายเต็ม: {ga.fmt(plan['tp_full'])}",
            ])
        else:
            lines.append("สถานะ: ยังไม่ถือไม้")
        lines.append("คำเตือน: เป็นสัญญาณตามกฎ ไม่ใช่การรับประกันกำไร")
        return "แผนซื้อขายทองคำล่าสุด:\n" + "\n".join(lines)

    lines = [
        f"อัปเดต: {snap['updated_at']}",
        f"ราคาทองคำ: {ga.fmt(snap['price'])} USD/oz ({snap['change_pct']:+.2f}%)",
        f"แนวโน้ม: {snap['trend']} | RSI: {ind['rsi']:.1f} ({snap['rsi_state']})",
        f"แนวรับ: {ga.fmt(ind['support'])} | แนวต้าน: {ga.fmt(ind['resistance'])}",
        f"โซนซื้อรับเด้ง: ≤ {ga.fmt(plan['buy_dip_max'])} และ RSI ≤ 35",
    ]
    if state.get("in_position"):
        lines.append(
            f"สถานะ: ถือไม้ที่ {ga.fmt(plan['entry'])} | stop {ga.fmt(plan['stop'])}"
        )
    else:
        lines.append("สถานะ: ยังไม่ถือไม้")
    if cmd and cmd not in ("status", "สถานะ"):
        lines.insert(0, f"ได้รับข้อความ: {(body or '').strip()[:200]}")
    lines.append("พิมพ์ help เพื่อดูคำสั่ง | คำเตือน: สัญญาณตามกฎ ไม่ใช่การรับประกันกำไร")
    return "\n".join(lines)


def check_once():
    global SNAPSHOT
    price, highs, lows, closes, _meta, ts = ga.fetch_daily()
    ind = ga.indicators(price, highs, lows, closes)
    with LOCK:
        st = ga.load_state()
        events, st = ga.evaluate(ind, st)
        ga.save_state(st)
        for title, lines in events:
            add_alert(title, lines)
        SNAPSHOT = build_snapshot(ind, st, closes, ts)
    print(f"[{now_str()}] ราคา {ga.fmt(price)} | RSI {ind['rsi']:.1f} | "
          f"{'มีสัญญาณใหม่' if events else 'ไม่มีสัญญาณใหม่'}", flush=True)


def monitor_loop():
    while True:
        try:
            check_once()
        except Exception as e:
            print(f"[monitor] {e}", flush=True)
        time.sleep(CHECK_EVERY)


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", code)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send((BASE / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/status":
            with LOCK:
                data = dict(SNAPSHOT)
                data["alerts"] = ALERTS[:30]
            if not data or "price" not in data:
                self._json({"loading": True})
            else:
                self._json(data)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/reset":
            with LOCK:
                ga.save_state(dict(FLAT_STATE))
                ALERTS.clear()
                save_alerts()
            self._json({"ok": True})
            threading.Thread(target=self._background_check, daemon=True).start()
        elif path == "/api/agentmail/webhook":
            self._handle_agentmail_webhook()
        else:
            self._json({"error": "not found"}, 404)

    def _handle_agentmail_webhook(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 1024 * 1024:
            self._json({"error": "invalid body"}, 400)
            return
        payload = self.rfile.read(length)
        try:
            event = agentmail_agent.handle_webhook(
                payload, self.headers, reply_builder=email_reply_text
            )
        except agentmail_agent.WebhookNotConfigured:
            self._json({"error": "webhook not configured"}, 503)
            return
        except agentmail_agent.InvalidWebhook:
            self._json({"error": "invalid signature"}, 400)
            return
        except Exception as e:
            print(f"[agentmail] webhook failed: {e}", flush=True)
            self._json({"error": "webhook failed"}, 500)
            return
        self._json({"ok": True, "event_id": event.get("event_id")}, 200)

    @staticmethod
    def _background_check():
        try:
            check_once()
        except Exception as e:
            print(f"[reset-check] {e}", flush=True)

    def log_message(self, fmt, *args):
        pass


def main():
    threading.Thread(target=monitor_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Gold app running at http://localhost:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
