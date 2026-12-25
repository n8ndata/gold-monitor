# Gold Monitor

ตัวช่วยเฝ้าราคาทองคำ (GC=F) และแจ้งสัญญาณ Buy / Exit / Re-buy ตามกฎที่ตั้งไว้

> ข้อมูลเพื่อการศึกษาและการเฝ้าดูเท่านั้น ไม่ใช่คำแนะนำการลงทุน และไม่รับประกันกำไร

## ใช้บน GitHub (ไม่ต้องมีเซิร์ฟเวอร์)

GitHub Actions จะตรวจราคาทุก ~15 นาที แล้วแจ้งเตือนผ่าน GitHub Issue (และ Telegram ถ้าตั้งค่าไว้)

- หน้าเว็บ: ไฟล์พร้อมอยู่ที่ `docs/` แล้ว แต่ GitHub Pages ใช้กับ repo แบบ private ไม่ได้ในบัญชีฟรี
  ถ้าต้องการหน้าเว็บ ให้เปลี่ยน repo เป็น public แล้วไปที่ **Settings → Pages** → Source: **Deploy from a branch** → Branch: **main**, โฟลเดอร์ **/docs** → Save
  ลิงก์หน้าเว็บจะเป็น https://n8ndata.github.io/gold-monitor/
- ถ้า workflow รันไม่ผ่านเพราะเขียนไฟล์หรือเปิด Issue ไม่ได้: ไปที่ **Settings → Actions → General → Workflow permissions** เลือก **Read and write permissions** แล้วกด Save
- ตรวจทันที: ไปที่แท็บ **Actions → Gold alert check → Run workflow**
- ต้องการล้างสถานะไม้จำลอง: กด **Run workflow** แล้วเลือกช่อง **ล้างสถานะไม้...** เป็น true
- เมื่อมีสัญญาณ ระบบจะ:
  1. เปิด GitHub Issue ชื่อ `[Gold] ...` และมอบหมายให้เจ้าของ repo (ได้แจ้งเตือนผ่านแอป GitHub / อีเมล)
  2. ส่งข้อความ Telegram ถ้าใส่ secrets `TELEGRAM_BOT_TOKEN` และ `TELEGRAM_CHAT_ID` (Settings → Secrets and variables → Actions → New repository secret)
  3. อัปเดต `data/state.json`, `data/alerts.json` และ `docs/status.json`
- ไฟล์ที่เกี่ยวข้อง:
  - `.github/workflows/gold-check.yml` — ตารางเวลา (cron `*/15 * * * *`), push เมื่อแก้สคริปต์, และปุ่ม Run workflow
  - `scripts/check.mjs` — สคริปต์ตรวจราคาและคำนวณสัญญาณ (Node 20+, ไม่มี dependency)
  - `docs/index.html`, `docs/status.json` — หน้าเว็บสำหรับ GitHub Pages (อ่าน `status.json` อย่างเดียว)
- ข้อจำกัด:
  - GitHub Actions อาจเริ่มงานช้ากว่าเวลาที่ตั้ง 5–15 นาทีในช่วงคนใช้เยอะ
  - GitHub Pages แสดงไฟล์ที่ commit แล้ว จึงตามหลังได้ถึง ~10 นาที และใช้ได้กับ repo public (บัญชีฟรี)
  - หน้า Pages เปิดแจ้งเตือนในเบราว์เซอร์ได้ แต่ต้องเปิดหน้าค้างไว้
  - workflow อาจถูกปิดอัตโนมัติถ้า repo ไม่มีกิจกรรม 60 วัน (การ commit ของ workflow เองนับเป็นกิจกรรม)

## เวอร์ชัน Python (รันบนเครื่อง)

```bash
pip install -r requirements.txt
python3 app.py            # http://localhost:3000
```

- `gold_alert.py` — กฎสัญญาณและตัวคำนวณ indicator (EMA20/50, RSI, ATR, แนวรับ/แนวต้าน 20 วัน)
- `app.py` — เว็บเซิร์ฟเวอร์ + ตรวจราคาทุก 60 วินาที
- `agentmail_agent.py` — ส่งอีเมลแจ้งเตือนและตอบกลับอีเมล (ไม่บังคับ)
- `index.html` — หน้าเว็บ

รันด้วย Docker:

```bash
docker build -t gold-monitor . && docker run -p 3000:3000 gold-monitor
```

## เวอร์ชันออนไลน์ (Cloudflare Worker + D1)

- `worker/index.js` — Worker: `GET /api/status`, `POST /api/reset` และเสิร์ฟไฟล์ใน `public/`
- `public/index.html` — หน้าเว็บ (สำเนาของ `index.html`)
- `freebuff-site.json` — ไฟล์ตั้งค่าการ deploy
- ต้องมี D1 binding ชื่อ `DB` (ตาราง `kv` ถูกสร้างให้เอง)
- Worker ตรวจราคาเมื่อมีคำขอเข้า `/api/status` เท่านั้น

## ตัวแปรสภาพแวดล้อม (ไม่บังคับ)

| ชื่อ | ใช้ทำอะไร |
| --- | --- |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | ส่งแจ้งเตือนผ่าน Telegram (ใช้ได้ทั้ง Worker และ GitHub Actions) |
| `AGENTMAIL_API_KEY`, `AGENTMAIL_RECIPIENT`, `AGENTMAIL_WEBHOOK_SECRET` | ส่งอีเมลแจ้งเตือน (เวอร์ชัน Python) |
| `PORT`, `CHECK_INTERVAL` | พอร์ตและรอบการตรวจของเวอร์ชัน Python |

ใส่ค่าเหล่านี้ใน Secrets ของผู้ให้บริการที่ใช้อยู่ อย่าใส่ในโค้ดหรือ commit ขึ้น repo
