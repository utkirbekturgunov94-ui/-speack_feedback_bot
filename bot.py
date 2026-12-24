import os
import json
import sqlite3
import re
import logging
import asyncio
import io
from datetime import datetime
from pathlib import Path

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputFile
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, ConversationHandler, ContextTypes, filters
)
import httpx
from PIL import Image

# ============ SOZLAMALAR ============
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]
BASE_URL = os.getenv("BASE_URL", "")  # Render URL: https://speak-feedback-bot.onrender.com

BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "bot_data.db"
TEST_DIR = BASE_DIR / "tests"
AUDIO_DIR = BASE_DIR / "audios"
EXPORT_DIR = BASE_DIR / "exports"
for d in (TEST_DIR, AUDIO_DIR, EXPORT_DIR):
    d.mkdir(exist_ok=True)

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# ============ BAZA ============
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS tests(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            image_path TEXT,
            html_path TEXT,
            created_at TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS submissions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            student_name TEXT,
            test_id INTEGER,
            part INTEGER,
            question_index INTEGER,
            question_text TEXT,
            transcript TEXT,
            band REAL,
            criteria TEXT,
            feedback TEXT,
            audio_file TEXT,
            created_at TEXT)""")
init_db()

# ============ YORDAMCHI ============
def is_admin(uid):
    return uid in ADMIN_IDS

def safe_name(name: str) -> str:
    return re.sub(r"[^\w\-]", "_", name.strip()) or "student"

# ============ TEST RASMINI KESISH VA HTML YARATISH ============
def split_test_image(image_path: str, test_id: int):
    """
    Rasmni 3 qismga bo'ladi: Part 1, Part 2, Part 3.
    Har bir qism alohida faylga saqlanadi.
    """
    img = Image.open(image_path)
    w, h = img.size
    parts = []
    # Rasmni 3 teng qismga bo'lamiz (Part 1, Part 2, Part 3)
    for i in range(3):
        top = int(h * i / 3)
        bottom = int(h * (i + 1) / 3)
        crop = img.crop((0, top, w, bottom))
        out = TEST_DIR / f"test_{test_id}_part{i+1}.png"
        crop.save(out)
        parts.append(str(out))
    return parts

def build_html(test_id: int, title: str):
    """HTML mock yaratadi — savol rasmi tepada, ism kiritish, tayyorlanish, gapirish, yuborish."""
    html = f"""<!DOCTYPE html>
<html lang="uz">
<head>
<meta charset="UTF-8"><title>{title}</title>
<style>
  body{{font-family:system-ui,Arial;max-width:800px;margin:20px auto;background:#f4f6fb;padding:20px}}
  .card{{background:#fff;padding:20px;border-radius:12px;box-shadow:0 2px 10px #0001;margin-bottom:20px}}
  h2{{color:#1a3d7c}}
  .part-box{{border-left:4px solid #1a3d7c;padding-left:14px;margin:20px 0}}
  .q-img{{max-width:100%;border-radius:8px;margin:10px 0}}
  input{{width:100%;padding:10px;margin:8px 0;border:1px solid #ccc;border-radius:6px;font-size:15px;box-sizing:border-box}}
  button{{background:#1a7c3d;color:#fff;border:0;padding:10px 18px;border-radius:8px;font-size:15px;cursor:pointer;margin:4px}}
  button:disabled{{background:#999}}
  .timer{{font-size:18px;font-weight:bold;color:#c0392b}}
  .status{{margin:10px 0;font-weight:bold}}
</style>
</head>
<body>
<div class="card">
  <h2>🎤 IELTS Speaking Mock — {title}</h2>
  <label>Ism va Familya:</label>
  <input id="studentName" placeholder="Masalan: Ali Valiyev">
  <div id="parts"></div>
</div>

<script>
const TEST_ID = {test_id};
const PARTS = [1, 2, 3];
const MAX_SEC = {{1:60, 2:120, 3:120}};

document.getElementById('parts').innerHTML = PARTS.map(p => `
  <div class="part-box" data-part="${{p}}">
    <h3>Part ${{p}}</h3>
    <img class="q-img" src="/test_img/{test_id}_part${{p}}.png" alt="Part ${{p}}">
    <div class="timer" id="t${{p}}">00:00</div>
    <button onclick="toggle(${{p}})">🎤 Yozish</button>
    <div class="status" id="s${{p}}"></div>
  </div>
`).join('');

const rec = {{}};
async function toggle(n){{
  const name = document.getElementById('studentName').value.trim();
  if(!name){{ alert('Ism-familyani kiriting!'); return; }}
  const state = rec[n] || {{ recording:false, seconds:0, chunks:[], timerInt:null }};
  rec[n] = state;
  if(!state.recording){{
    const stream = await navigator.mediaDevices.getUserMedia({{audio:true}});
    state.media = new MediaRecorder(stream, {{mimeType:'audio/webm'}});
    state.chunks = [];
    state.media.ondataavailable = e => state.chunks.push(e.data);
    state.media.onstop = () => uploadAudio(n);
    state.media.start();
    state.recording = true;
    state.seconds = 0;
    setBtn(n, '⏹ To\\'xtatish', '#c0392b');
    document.getElementById('s'+n).textContent = '🔴 Yozilmoqda...';
    state.timerInt = setInterval(() => {{
      state.seconds++;
      const m = String(Math.floor(state.seconds/60)).padStart(2,'0');
      const s = String(state.seconds%60).padStart(2,'0');
      document.getElementById('t'+n).textContent = m+':'+s;
      if(state.seconds >= MAX_SEC[n]) stopRec(n);
    }}, 1000);
  }} else {{ stopRec(n); }}
}}
function stopRec(n){{
  const state = rec[n];
  if(!state || !state.recording) return;
  state.recording = false;
  clearInterval(state.timerInt);
  state.media.stop();
  state.media.stream.getTracks().forEach(t => t.stop());
  setBtn(n, 'Yuborilmoqda...', '#999');
  document.getElementById('s'+n).textContent = '⏳ Baholanmoqda...';
}}
function setBtn(n, text, color){{
  const box = document.querySelector('.part-box[data-part="'+n+'"]');
  const btn = box.querySelector('button');
  btn.textContent = text; btn.style.background = color;
  btn.disabled = (text === 'Yuborilmoqda...');
}}
async function uploadAudio(n){{
  const name = document.getElementById('studentName').value.trim();
  const blob = new Blob(rec[n].chunks, {{type:'audio/webm'}});
  const fd = new FormData();
  fd.append('audio', blob, 'audio.webm');
  fd.append('student_name', name);
  fd.append('test_id', TEST_ID);
  fd.append('part', n);
  try {{
    const data = await (await fetch('/api/upload', {{method:'POST', body:fd}})).json();
    document.getElementById('s'+n).innerHTML = '✅ Yuborildi';
    setBtn(n, 'Yakunlandi ✓', '#1a7c3d');
  }} catch(e){{
    document.getElementById('s'+n).textContent = '❌ Xatolik: ' + e.message;
    setBtn(n, 'Qayta urinish', '#c0392b');
  }}
}}
</script>
</body>
</html>"""
    out = TEST_DIR / f"test_{test_id}.html"
    out.write_text(html, encoding="utf-8")
    return str(out)

# ============ GROQ WHISPER ============
async def transcribe_audio(file_path: str) -> str:
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            with open(file_path, "rb") as f:
                files = {"file": (os.path.basename(file_path), f, "audio/ogg")}
                data = {"model": "whisper-large-v3", "language": "en"}
                headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}
                r = await client.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    files=files, data=data, headers=headers
                )
        if r.status_code != 200:
            logger.error(f"Groq Whisper xatosi: {r.status_code} {r.text[:200]}")
            return ""
        return r.json().get("text", "").strip()
    except Exception as e:
        logger.error(f"Whisper exception: {e}")
        return ""

# ============ GROQ LLAMA (baholash) ============
IELTS_PROMPT = """You are a strict official IELTS Speaking examiner.
Evaluate the student's spoken answer for a single question.
Return ONLY valid JSON (no markdown) in this exact format:
{
  "band": 6.5,
  "criteria": {
    "fluency_coherence": {"band": 6.5, "comment": "..."},
    "lexical_resource": {"band": 6.0, "comment": "..."},
    "grammatical_range_accuracy": {"band": 6.5, "comment": "..."},
    "pronunciation": {"band": 6.5, "comment": "..."}
  },
  "feedback": "Umumiy xulosa o'zbek tilida",
  "improvements": ["tavsiya 1", "tavsiya 2", "tavsiya 3"]
}
Bands must be realistic IELTS 0-9. Comments and feedback in Uzbek."""

async def evaluate_with_ai(question: str, transcript: str) -> dict:
    if not transcript:
        return {"band": 0, "criteria": {}, "improvements": [],
                "feedback": "Ovoz matnga aylantirilmadi."}
    user_msg = f"Question: {question}\n\nStudent's answer:\n{transcript}"
    payload = {
        "model": "llama-3.3-70b-versatile",
        "messages": [
            {"role": "system", "content": IELTS_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        "temperature": 0.3,
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            r = await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                json=payload, headers=headers
            )
        if r.status_code != 200:
            return {"band": 0, "criteria": {}, "improvements": [],
                    "feedback": f"Groq xatosi: {r.status_code}"}
        content = r.json()["choices"][0]["message"]["content"]
        m = re.search(r"\{.*\}", content, re.S)
        data = json.loads(m.group(0)) if m else {}
        data.setdefault("band", 0)
        data.setdefault("criteria", {})
        data.setdefault("feedback", content[:500])
        data.setdefault("improvements", [])
        return data
    except Exception as e:
        return {"band": 0, "criteria": {}, "improvements": [],
                "feedback": f"Baholash xatosi: {e}"}

# ============ O'QUVCHI OQIMI ============
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type in ("group", "supergroup"):
        await update.message.reply_text("Har bir o'quvchi menga shaxsiy xabar yozib /start bossin.")
        return ConversationHandler.END
    keyboard = [
        [InlineKeyboardButton("📋 Testlar ro'yxati (/html)", callback_data="html_list")],
        [InlineKeyboardButton("🔄 Yangilash", callback_data="html_list")],
    ]
    await update.message.reply_text(
        "Assalomu alaykum!\n\nIELTS Speaking botga xush kelibsiz.\n"
        "Testlarni ko'rish uchun /html buyrug'ini bosing yoki quyidagi tugmani tanlang:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def html_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query:
        await query.answer()
    with db() as conn:
        tests = conn.execute("SELECT * FROM tests ORDER BY id DESC").fetchall()
    if not tests:
        text = "Hozircha testlar yo'q. O'qituvchi tez orada test yuklaydi."
        if query:
            await query.edit_message_text(text)
        else:
            await update.message.reply_text(text)
        return
    keyboard = []
    for t in tests:
        keyboard.append([
            InlineKeyboardButton(f"📄 {t['title']}", callback_data=f"open_test_{t['id']}"),
            InlineKeyboardButton("🗑 Delete", callback_data=f"del_test_{t['id']}")
        ])
    text = "📋 Mavjud testlar:\n\nBirini tanlang — HTML mock ochiladi."
    if query:
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard))
    else:
        await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(keyboard))

async def open_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    test_id = int(query.data.split("_")[-1])
    with db() as conn:
        test = conn.execute("SELECT * FROM tests WHERE id=?", (test_id,)).fetchone()
    if not test:
        await query.edit_message_text("Test topilmadi.")
        return
    url = f"{BASE_URL}/test/{test_id}"
    keyboard = [[InlineKeyboardButton("🌐 HTML Mock ochish", url=url)]]
    await query.edit_message_text(
        f"📄 {test['title']}\n\nQuyidagi tugmani bosib HTML mockni oching:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def delete_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_admin(update.effective_user.id):
        await query.edit_message_text("Faqat admin o'chira oladi.")
        return
    test_id = int(query.data.split("_")[-1])
    with db() as conn:
        conn.execute("DELETE FROM tests WHERE id=?", (test_id,))
    await query.edit_message_text(f"✅ Test #{test_id} o'chirildi.")

# ============ ADMIN TEST YUKLASH ============
async def admin_add_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("Faqat admin uchun.")
        return ConversationHandler.END
    await update.message.reply_text(
        "Yangi test nomini kiriting (masalan: Mock 1 - Travel):"
    )
    return 10

async def receive_test_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["test_title"] = update.message.text.strip()
    await update.message.reply_text(
        "Endi test rasmini yuboring (Part 1, 2, 3 savollari bitta rasmda)."
    )
    return 11

async def receive_test_image(update: Update, context: ContextTypes.DEFAULT_TYPE):
    photo = update.message.photo[-1] if update.message.photo else None
    if not photo:
        await update.message.reply_text("Rasm yuboring.")
        return 11
    title = context.user_data.get("test_title", "Test")
    tg_file = await photo.get_file()
    img_path = TEST_DIR / f"test_upload_{update.effective_user.id}.jpg"
    await tg_file.download_to_drive(img_path)

    with db() as conn:
        cur = conn.execute(
            "INSERT INTO tests(title, image_path, html_path, created_at) VALUES (?,?,?,?)",
            (title, str(img_path), "", datetime.now().isoformat())
        )
        test_id = cur.lastrowid

    parts = split_test_image(str(img_path), test_id)
    html_path = build_html(test_id, title)
    with db() as conn:
        conn.execute("UPDATE tests SET html_path=? WHERE id=?", (html_path, test_id))

    await update.message.reply_text(
        f"✅ Test #{test_id} qo'shildi!\n\n"
        f"Partlar kesildi: {len(parts)} ta.\n"
        f"HTML mock yaratildi.\n\n"
        f"O'quvchilar /html orqali ko'rishadi."
    )
    return ConversationHandler.END

# ============ ADMIN PANEL ============
async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("Faqat admin uchun.")
        return
    keyboard = [
        [InlineKeyboardButton("➕ Yangi test qo'shish", callback_data="admin_add_test")],
        [InlineKeyboardButton("📋 Testlar ro'yxati", callback_data="admin_tests")],
        [InlineKeyboardButton("📊 Natijalar", callback_data="admin_results")],
        [InlineKeyboardButton("📤 Excel eksport", callback_data="admin_export")],
    ]
    await update.message.reply_text(
        "🛠 Admin panel:\n\nKerakli bo'limni tanlang:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def admin_tests(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    with db() as conn:
        tests = conn.execute("SELECT * FROM tests ORDER BY id DESC").fetchall()
    if not tests:
        await query.edit_message_text("Testlar yo'q.")
        return
    keyboard = []
    for t in tests:
        keyboard.append([
            InlineKeyboardButton(f"📄 {t['title']}", callback_data=f"open_test_{t['id']}"),
            InlineKeyboardButton("🗑", callback_data=f"del_test_{t['id']}")
        ])
    keyboard.append([InlineKeyboardButton("⬅️ Orqaga", callback_data="admin_back")])
    await query.edit_message_text("📋 Testlar:", reply_markup=InlineKeyboardMarkup(keyboard))

async def admin_results(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    with db() as conn:
        rows = conn.execute("""
            SELECT student_name, test_id, COUNT(*) as cnt, AVG(band) as avg_band
            FROM submissions GROUP BY student_name, test_id
            ORDER BY MAX(created_at) DESC LIMIT 30
        """).fetchall()
    if not rows:
        await query.edit_message_text("Natijalar yo'q.")
        return
    txt = "📊 So'nggi natijalar:\n\n"
    for r in rows:
        txt += (f"👤 {r['student_name']} — Test #{r['test_id']} — "
                f"{r['cnt']} savol — O'rtacha: {r['avg_band']:.1f}\n")
    await query.edit_message_text(txt)

async def admin_export(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_admin(update.effective_user.id):
        return
    # Excel eksport — sodda variant
    await query.edit_message_text("📊 Excel eksport tayyorlanmoqda... (keyinroq qo'shiladi)")

async def admin_back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await admin_panel(update, context)

# ============ MAIN ============
def main():
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("html", html_list))
    app.add_handler(CommandHandler("admin", admin_panel))
    app.add_handler(CallbackQueryHandler(html_list, pattern="^html_list$"))
    app.add_handler(CallbackQueryHandler(open_test, pattern="^open_test_"))
    app.add_handler(CallbackQueryHandler(delete_test, pattern="^del_test_"))
    app.add_handler(CallbackQueryHandler(admin_tests, pattern="^admin_tests$"))
    app.add_handler(CallbackQueryHandler(admin_results, pattern="^admin_results$"))
    app.add_handler(CallbackQueryHandler(admin_export, pattern="^admin_export$"))
    app.add_handler(CallbackQueryHandler(admin_back, pattern="^admin_back$"))

    # Admin test yuklash conversation
    conv = ConversationHandler(
        entry_points=[CommandHandler("addtest", admin_add_test)],
        states={
            10: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_test_title)],
            11: [MessageHandler(filters.PHOTO, receive_test_image)],
        },
        fallbacks=[],
    )
    app.add_handler(conv)

    logger.info("Bot ishga tushdi...")
    app.run_polling()

if __name__ == "__main__":
    main()
