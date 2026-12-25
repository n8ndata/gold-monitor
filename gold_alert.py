#!/usr/bin/env python3
"""Gold (GC=F) swing-trade alert monitor.

Checks the daily gold price and prints / sends Telegram alerts when the
rule-based signal says BUY, PARTIAL TAKE-PROFIT, EXIT (stop / trailing stop)
or RE-BUY (price dropped enough after an exit).

This is a rule-based tool, not a prediction. It does not guarantee profit.
Usage:
    python3 gold_alert.py            # loop and check every CHECK_INTERVAL seconds
    python3 gold_alert.py --once     # check one time
    python3 gold_alert.py --status   # show current indicators and plan only
    python3 gold_alert.py --reset    # clear the virtual position state
Environment (optional for Telegram):
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
    CHECK_INTERVAL (seconds, default 900)
"""

import argparse
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

SYMBOL = os.environ.get("GOLD_SYMBOL", "GC=F")
STATE_FILE = Path(os.environ.get("GOLD_STATE_FILE", "gold_alert_state.json"))
LOG_FILE = Path("alerts.log")
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "900"))
THAI_TZ = timezone(timedelta(hours=7))

YAHOO_URL = (
    "https://query1.finance.yahoo.com/v8/finance/chart/"
    f"{urllib.parse.quote(SYMBOL)}?interval=1d&range=1y"
)


# ---------- data ----------

def fetch_daily():
    req = urllib.request.Request(YAHOO_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.load(resp)
    result = data["chart"]["result"][0]
    meta = result["meta"]
    q = result["indicators"]["quote"][0]
    closes, highs, lows, timestamps = [], [], [], []
    for t, c, h, l in zip(result["timestamp"], q["close"], q["high"], q["low"]):
        if c is None or h is None or l is None:
            continue
        closes.append(float(c))
        highs.append(float(h))
        lows.append(float(l))
        timestamps.append(int(t))
    price = float(meta.get("regularMarketPrice") or closes[-1])
    # Replace the last (possibly still-forming) bar with the live price.
    closes[-1], highs[-1], lows[-1] = price, max(highs[-1], price), min(lows[-1], price)
    return price, highs, lows, closes, meta, timestamps


# ---------- indicators ----------

def ema(values, period):
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi(closes, period=14):
    if len(closes) < period + 1:
        return 50.0
    gains = losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    avg_gain, avg_loss = gains / period, losses / period
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(d, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-d, 0.0)) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def atr(highs, lows, closes, period=14):
    if len(closes) < 2:
        return closes[-1] * 0.01
    trs = []
    for i in range(1, len(closes)):
        trs.append(max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        ))
    a = sum(trs[:period]) / min(period, len(trs))
    for tr in trs[period:]:
        a = (a * (period - 1) + tr) / period
    return a


def indicators(price, highs, lows, closes):
    e20, e50 = ema(closes, 20), ema(closes, 50)
    look = slice(-21, -1) if len(closes) > 21 else slice(0, -1)
    return {
        "price": price,
        "ema20": e20[-1],
        "ema20_prev": e20[-2] if len(e20) > 1 else e20[-1],
        "ema50": e50[-1],
        "rsi": rsi(closes),
        "atr": atr(highs, lows, closes),
        "support": min(lows[look]),
        "resistance": max(highs[look]),
        "prev_close": closes[-2] if len(closes) > 1 else closes[-1],
    }


# ---------- state ----------

def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {"in_position": False, "last_action": None, "entry": None,
            "exit_price": None, "peak": None, "initial_stop": None,
            "tp_alerted": False}


def save_state(st):
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2))


# ---------- alerts ----------

def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return False
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        req = urllib.request.Request(url, data=body)
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except Exception as e:
        print(f"[warn] Telegram send failed: {e}")
        return False


def emit(title, lines):
    ts = datetime.now(THAI_TZ).strftime("%Y-%m-%d %H:%M")
    body = f"[{ts}] {title}\n" + "\n".join(lines)
    print("\n" + "=" * 60)
    print(body)
    print("=" * 60)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(body + "\n\n")
    sent = send_telegram(body)
    if not sent and not (os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")):
        print("(ยังไม่ได้ตั้งค่า Telegram: แจ้งเตือนแสดงบนหน้าจอและบันทึกใน alerts.log)")


def fmt(x):
    return f"{x:,.0f}" if x is not None else "-"


# ---------- signal rules ----------

def evaluate(ind, st):
    """Return (events, updated_state). Event = (kind, title, lines)."""
    p, e20, e50 = ind["price"], ind["ema20"], ind["ema50"]
    r, a = ind["rsi"], ind["atr"]
    sup, res, prev = ind["support"], ind["resistance"], ind["prev_close"]
    events = []

    if not st["in_position"]:
        exit_p = st.get("exit_price")
        rebuy = bool(exit_p) and p <= exit_p - 1.5 * a and r <= 38
        dip = r <= 35 and p <= sup + 0.5 * a
        rebound = prev <= ind["ema20_prev"] and p > e20 and r > 45
        if rebuy or dip or rebound:
            if rebuy:
                title, why = "🟢 RE-BUY: ถึงโซนซื้อรอบใหม่หลังขายไปแล้ว", "ราคาลงจากจุดขายเกิน 1.5 ATR และ RSI ต่ำ"
            elif dip:
                title, why = "🟢 BUY: ราคาเข้าโซนแนวรับ (ซื้อรับเด้ง)", "RSI ≤ 35 และราคาใกล้แนวรับ"
            else:
                title, why = "🟢 BUY: ราคากลับขึ้นผ่าน EMA20 (ซื้อเมื่อยืนยัน)", "ปิดเหนือ EMA20 และ RSI > 45"
            stop = p - 1.5 * a
            target = p + 3.0 * a
            st.update({"in_position": True, "last_action": "BUY", "entry": p,
                       "peak": p, "initial_stop": stop, "tp_alerted": False})
            events.append((title, [
                why,
                f"ราคา: {fmt(p)} | RSI: {r:.1f} | EMA20: {fmt(e20)} | EMA50: {fmt(e50)}",
                f"แนวรับ: {fmt(sup)} | แนวต้าน: {fmt(res)} | ATR: {a:.1f}",
                f"แผน: เข้าซื้อใกล้ {fmt(p)} | ตัดขาดทุน {fmt(stop)} | เป้าหมายแรก {fmt(target)}",
                "คำเตือน: เป็นสัญญาณตามกฎ ไม่ใช่การรับประกันกำไร",
            ]))
            return events, st

    else:
        entry = st["entry"]
        st["peak"] = max(st.get("peak") or p, p)
        trail = max(st.get("initial_stop") or entry - 1.5 * a, st["peak"] - 2.0 * a)
        st["trail_stop"] = trail
        if p <= trail:
            reason = "ลงต่อไปตาม trailed stop (ราคาลงจากจุดสูงสุด 2 ATR)" if st["peak"] > entry else "หลุดจุดตัดขาดทุน"
            st.update({"in_position": False, "last_action": "EXIT", "exit_price": p,
                       "tp_alerted": False})
            next_sup = min(sup, p - 1.5 * a)
            events.append(("🔴 EXIT: ควรขายออกก่อน", [
                reason,
                f"ราคา: {fmt(p)} | จุดเข้า: {fmt(entry)} | จุดสูงสุดระหว่างถือ: {fmt(st['peak'])}",
                f"จุดตัดขาดทุน/ trailed stop: {fmt(trail)} | RSI: {r:.1f}",
                f"รอซื้อใหม่: รอราคาลงต่ำกว่า {fmt(p - 1.5 * a)} แล้ว RSI ต่ำกว่า 38 หรือเด้งกลับผ่าน EMA20",
                f"แนวรับถัดไปที่ต้องจับตา: ประมาณ {fmt(next_sup)}",
            ]))
            return events, st

        tp1 = entry + 2.0 * a
        if not st.get("tp_alerted") and (p >= tp1 or r >= 70):
            st["tp_alerted"] = True
            events.append(("🟡 TAKE PROFIT: ขายทำกำไรบางส่วน", [
                "ราคาถึงเป้าหมายแรก หรือ RSI ≥ 70 (อาจย่อตัว)",
                f"ราคา: {fmt(p)} | จุดเข้า: {fmt(entry)} | กำไรประมาณ {(p - entry) / entry * 100:.1f}%",
                f"เป้าหมายแรก: {fmt(tp1)} | แนวต้าน: {fmt(res)}",
                f"ถือส่วนที่เหลือต่อได้ ถ้าไม่หลุด trailed stop {fmt(trail)}",
            ]))
            return events, st

    return events, st


def print_status(ind, st):
    print("=== สถานะทองคำ (GC=F) ===")
    print(f"ราคา:        {fmt(ind['price'])} USD/oz")
    print(f"EMA20/EMA50: {fmt(ind['ema20'])} / {fmt(ind['ema50'])}  "
          f"({'ขาขึ้น' if ind['price'] > ind['ema20'] > ind['ema50'] else 'ขาลง' if ind['price'] < ind['ema20'] < ind['ema50'] else 'ผสม'})")
    print(f"RSI(14):     {ind['rsi']:.1f}  ({'ต่ำ/ oversold' if ind['rsi'] <= 35 else 'สูง/ overbought' if ind['rsi'] >= 70 else 'กลาง'})")
    print(f"แนวรับ 20 วัน:  {fmt(ind['support'])}")
    print(f"แนวต้าน 20 วัน: {fmt(ind['resistance'])}")
    print(f"ATR(14):     {fmt(ind['atr'])} USD")
    print(f"โซนซื้อรับเด้ง (oversold):  ≤ {fmt(ind['support'] + 0.5 * ind['atr'])} และ RSI ≤ 35")
    print(f"จุดซื้อยืนยัน:              ปิดเหนือ EMA20 ({fmt(ind['ema20'])}) และ RSI > 45")
    if st["in_position"]:
        trail = st.get("trail_stop") or st.get("initial_stop")
        print(f"สถานะ: ถือไม้ที่ {fmt(st['entry'])} | trailed stop ≈ {fmt(trail)}")
    else:
        print("สถานะ: ยังไม่ถือไม้")
        if st.get("exit_price"):
            print(f"รอซื้อใหม่ (re-buy): ≤ {fmt(st['exit_price'] - 1.5 * ind['atr'])} และ RSI ≤ 38")


# ---------- main ----------

def run_once(first_status=False):
    price, highs, lows, closes, meta, _ts = fetch_daily()
    ind = indicators(price, highs, lows, closes)
    st = load_state()
    events, st = evaluate(ind, st)
    save_state(st)
    if first_status:
        print_status(ind, st)
    for title, lines in events:
        emit(title, lines)
    if not events:
        ts = datetime.now(THAI_TZ).strftime("%Y-%m-%d %H:%M")
        trail = f" | stop ≈ {fmt(st.get('trail_stop'))}" if st["in_position"] else ""
        print(f"[{ts}] ราคา {fmt(price)} | RSI {ind['rsi']:.1f} | ไม่มีสัญญาณใหม่"
              f"{' | ถือไม้ @ ' + fmt(st['entry']) + trail if st['in_position'] else ''}")
    return ind, st


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="check once")
    parser.add_argument("--status", action="store_true", help="show indicators only")
    parser.add_argument("--reset", action="store_true", help="clear virtual position state")
    args = parser.parse_args()

    if args.reset:
        save_state({"in_position": False, "last_action": None, "entry": None,
                    "exit_price": None, "peak": None, "initial_stop": None,
                    "tp_alerted": False})
        print("ล้างสถานะแล้ว")
        return

    if args.status:
        price, highs, lows, closes, _meta, _ts = fetch_daily()
        print_status(indicators(price, highs, lows, closes), load_state())
        return

    if args.once:
        run_once(first_status=True)
        return

    print(f"เริ่มเฝ้าราคาทองคำทุก {CHECK_INTERVAL} วินาที (กด Ctrl+C เพื่อหยุด)")
    first = True
    while True:
        try:
            run_once(first_status=first)
            first = False
        except Exception as e:
            print(f"[error] {e}")
        time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
