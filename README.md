# Gold Monitor

ตัวช่วยเฝ้าราคาทองคำ (GC=F) และแจ้งสัญญาณ Buy / Exit / Re-buy ตามกฎที่ตั้งไว้

> เป็นเครื่องมือวิเคราะห์ตามกฎ ไม่ใช่การทำนายหรือการรับประกันกำไร ไม่ใช่คำแนะนำการลงทุน

## เวอร์ชัน Python (รันบนเครื่องหรือเซิร์ฟเวอร์)

```bash
pip install -r requirements.txt
python3 app.py            # http://localhost:3000
```

- `gold_alert.py` — กฎสัญญาณและตัวคำนวณ indicator (EMA20/50, RSI, ATR, แนวรับ/แนวต้าน 20 วัน)
- `app.py` — เว็บเซิร์ฟเวอร์ + ตรวจราคาทุก 60 วินาที
- `agentmail_agent.py` — ส่งอีเมลแจ้งเตือนและตอบกลับอีเมล (ไม่บังคับ)
- `index.html` — หน้าเว็บ

รันผ่าน Docker:

```bash
docker build -t gold-monitor . && docker run -p 3000:3000 gold-monitor
```

## เวอร์ชันออนไลน์ (Cloudflare Worker + D1)

- `worker/index.js` — Worker: `GET /api/status`, `POST /api/reset` และเสิร์ฟไฟล์ใน `public/`
- `public/index.html` — หน้าเว็บ (สำเนาของ `index.html`)
- `freebuff-site.json` — ไฟล์ตั้งค่าการ deploy
- ต้องผูกฐานข้อมูล D1 ที่ชื่อ binding `DB` (ตาราง `kv` ถูกสร้างให้เอง)
- Worker ตรวจราคาเมื่อมีคนเปิดหน้าเว็บหรือเรียก `/api/status` เท่านั้น

## ตัวแปรสภาพแวดล้อม (ไม่บังคับ)

| ชื่อ | ใช้ทำอะไร |
| --- | --- |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | ส่งแจ้งเตือนผ่าน Telegram |
| `AGENTMAIL_API_KEY`, `AGENTMAIL_RECIPIENT`, `AGENTMAIL_WEBHOOK_SECRET` | ส่งอีเมลแจ้งเตือน (เวอร์ชัน Python) |
| `PORT`, `CHECK_INTERVAL` | พอร์ตและรอบการตรวจของเวอร์ชัน Python |

ใส่ค่าลับผ่านหน้าตั้งค่า Secrets ของผู้ให้บริการ ไม่ควรเขียนในไฟล์
