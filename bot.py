import os
import json
import sqlite3
import re
import logging
from datetime import datetime

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, ConversationHandler, ContextTypes, filters
)
import httpx

# ============ SOZLAMALAR ============
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "bot_data.db")
AUDIO_DIR = os.path.join(BASE_DIR, "audios")
EXPORT_DIR = os.path.join(BASE_DIR, "exports")
os.makedirs(AUDIO_DIR, exist_ok=True)
os.makedirs(EXPORT_DIR, exist_ok=True)

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

# ============ BAZA ============
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS mocks(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT, questions TEXT, created_at TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS sessions(
            user_id INTEGER PRIMARY KEY,
            student_name TEXT, mock_id INTEGER,
            current_q INTEGER, started_at TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS submissions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER, student_name TEXT, mock_id INTEGER,
            question_index INTEGER, question TEXT, transcript TEXT,
            band REAL, criteria TEXT, feedback TEXT,
            improvements TEXT, audio_file TEXT, created_at TEXT)""")
        if conn.execute("SELECT COUNT(*) as c FROM mocks").fetchone()["c"] == 0:
            sample = [
                "What do you usually do in your free time? Why?",
                "Do you prefer studying alone or with friends?",
                "Describe a place you like to visit. You should say: where it is, how often you go, what you do there, and explain why you like it.",
                "Why do people like travelling to new places?",
            ]
            conn.execute("INSERT INTO mocks(title, questions, created_at) VALUES (?,?,?)",
                         ("Mock 1 (namuna)", json.dumps(sample, ensure_ascii=False),
                          datetime.now().isoformat()))

init_db()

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

# ============ GROQ LLAMA ============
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

# ============ EXCEL ============
def export_results_to_excel(mock_id=None):
    from openpyxl import Workbook
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    if mock_id:
        rows = conn.execute("""
            SELECT s.*, m.title as mock_title
            FROM submissions s LEFT JOIN mocks m ON s.mock_id = m.id
            WHERE s.mock_id=? ORDER BY s.student_name, s.question_index
        """, (mock_id,)).fetchall()
    else:
        rows = conn.execute("""
            SELECT s.*, m.title as mock_title
            FROM submissions s LEFT JOIN mocks m ON s.mock_id = m.id
            ORDER BY s.student_name, s.mock_id, s.question_index
        """).fetchall()
    conn.close()

    wb = Workbook()
    ws = wb.active
    ws.title = "Natijalar"
    ws.append(["O'quvchi", "Mock", "Savol #", "Savol", "Javob",
               "Ball", "Fluency", "Lexical", "Grammar", "Pronun.",
               "Feedback", "Tavsiyalar", "Sana"])
    for r in rows:
        crit = json.loads(r["criteria"]) if r["criteria"] else {}
        imps = json.loads(r["improvements"]) if r["improvements"] else []
        def cb(k):
            v = crit.get(k, {})
            return v.get("band", "") if isinstance(v, dict) else ""
        ws.append([
            r["student_name"], r["mock_title"] or f"#{r['mock_id']}",
            r["question_index"] + 1, r["question"], r["transcript"],
            r["band"], cb("fluency_coherence"), cb("lexical_resource"),
            cb("grammatical_range_accuracy"), cb("pronunciation"),
            r["feedback"], " • ".join(imps),
            r["created_at"][:19].replace("T", " ") if r["created_at"] else ""
        ])

    fname = f"natijalar_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    path = os.path.join(EXPORT_DIR, fname)
    wb.save(path)
    return path

# ============ STATES ============
NAME, MOCK_SELECT, ANSWERING, ADD_MOCK_TITLE, ADD_MOCK_QUESTIONS = range(5)

def is_admin(uid):
    return uid in ADMIN_IDS

# ============ O'QUVCHI ============
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type in ("group", "supergroup"):
        await update.message.reply_text("Har bir o'quvchi menga shaxsiy xabar yozib /start bossin.")
        return ConversationHandler.END
    await update.message.reply_text(
        f"Assalomu alaykum, {update.effective_user.first_name}!\n\n"
        "IELTS Speaking botga xush kelibsiz.\n\nIsm va familyangizni kiriting:"
    )
    return NAME

async def receive_name(update, context):
    name = update.message.text.strip()
    context.user_data["student_name"] = name
    user_id = update.effective_user.id
    with db() as conn:
        conn.execute("""INSERT OR REPLACE INTO sessions
            (user_id, student_name, mock_id, current_q, started_at)
            VALUES (?,?,NULL,0,?)""", (user_id, name, datetime.now().isoformat()))
        mocks = conn.execute("SELECT * FROM mocks ORDER BY id DESC").fetchall()
    if not mocks:
        await update.message.reply_text("Hozircha mock yo'q.")
        return ConversationHandler.END
    keyboard = [[InlineKeyboardButton(m["title"], callback_data=f"mock_{m['id']}")] for m in mocks]
    await update.message.reply_text(f"Rahmat, {name}!\n\nQaysi mockni tanlaysiz?",
                                    reply_markup=InlineKeyboardMarkup(keyboard))
    return MOCK_SELECT

async def mock_selected(update, context):
    q = update.callback_query
    await q.answer()
    mock_id = int(q.data.split("_")[1])
    with db() as conn:
        mock = conn.execute("SELECT * FROM mocks WHERE id=?", (mock_id,)).fetchone()
        conn.execute("UPDATE sessions SET mock_id=?, current_q=0 WHERE user_id=?",
                     (mock_id, update.effective_user.id))
    qs = json.loads(mock["questions"])
    context.user_data.update(questions=qs, mock_id=mock_id, current_q=0)
    await q.edit_message_text(f"✅ {mock['title']} tanlandi. Jami {len(qs)} savol.")
    await send_question(update, context, 0)
    return ANSWERING

async def send_question(update, context, idx):
    qs = context.user_data["questions"]
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=f"🎯 Savol {idx+1}/{len(qs)}:\n\n{qs[idx]}\n\n🎤 Ovozli xabar yuboring:"
    )

async def receive_voice(update, context):
    voice = update.message.voice or update.message.audio
    if not voice:
        await update.message.reply_text("Iltimos, ovozli xabar yuboring.")
        return ANSWERING
    student_name = context.user_data.get("student_name", "Noma'lum")
    qs = context.user_data.get("questions", [])
    idx = context.user_data.get("current_q", 0)
    mock_id = context.user_data.get("mock_id", 0)
    if not qs:
        await update.message.reply_text("Xatolik. /start dan boshlang.")
        return ConversationHandler.END
    question = qs[idx]
    await update.message.reply_text("✅ Javobingiz qabul qilindi. Rahmat!")
    tg_file = await voice.get_file()
    safe = re.sub(r"[^\w\-]", "_", student_name) or "student"
    audio_path = os.path.join(AUDIO_DIR, f"{safe}_m{mock_id}_part{idx+1}.ogg")
    await tg_file.download_to_drive(audio_path)
    transcript = await transcribe_audio(audio_path)
    result = await evaluate_with_ai(question, transcript)
    with db() as conn:
        conn.execute("""INSERT INTO submissions
            (user_id, student_name, mock_id, question_index, question,
             transcript, band, criteria, feedback, improvements,
             audio_file, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (update.effective_user.id, student_name, mock_id, idx, question,
             transcript, result.get("band", 0),
             json.dumps(result.get("criteria", {}), ensure_ascii=False),
             result.get("feedback", ""),
             json.dumps(result.get("improvements", []), ensure_ascii=False),
             os.path.basename(audio_path), datetime.now().isoformat()))
    await send_to_admins(context, student_name, mock_id, idx, question, transcript, result, audio_path)
    idx += 1
    context.user_data["current_q"] = idx
    if idx < len(qs):
        await send_question(update, context, idx)
        return ANSWERING
    await update.message.reply_text(
        "🎉 Barcha savollarga javob berdingiz!\n\nNatijani o'qituvchingiz tez orada aytadi."
    )
    return ConversationHandler.END

async def send_to_admins(context, name, mock_id, idx, question, transcript, result, audio_path):
    band = result.get("band", 0)
    crit = result.get("criteria", {})
    text = (f"📋 YANGI JAVOB\n\n👤 {name}\n📚 Mock #{mock_id} — Savol {idx+1}\n"
            f"❓ {question}\n\n📝 Matn:\n{transcript or '(yo`q)'}\n\n🎯 Taxminiy ball: {band}\n\n📊 Kriteriyalar:\n")
    for k, v in crit.items():
        if isinstance(v, dict):
            text += f"  • {k}: {v.get('band','?')} — {v.get('comment','')}\n"
    if result.get("feedback"):
        text += f"\n💬 {result['feedback']}\n"
    if result.get("improvements"):
        text += "\n✅ Tavsiyalar:\n" + "\n".join(f"  • {i}" for i in result["improvements"])
    for admin_id in ADMIN_IDS:
        try:
            await context.bot.send_message(chat_id=admin_id, text=text)
            if os.path.exists(audio_path):
                with open(audio_path, "rb") as f:
                    await context.bot.send_voice(chat_id=admin_id, voice=f)
        except Exception as e:
            logger.warning(f"Admin {admin_id}: {e}")

# ============ ADMIN ============
async def admin_add_mock(update, context):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("Faqat admin uchun.")
        return ConversationHandler.END
    await update.message.reply_text("Yangi mock nomini kiriting:")
    return ADD_MOCK_TITLE

async def receive_mock_title(update, context):
    context.user_data["new_mock_title"] = update.message.text.strip()
    context.user_data["new_mock_questions"] = []
    await update.message.reply_text("Savollarni yuboring. Tugagach /done.")
    return ADD_MOCK_QUESTIONS

async def receive_mock_question(update, context):
    txt = update.message.text.strip()
    if txt == "/done":
        title = context.user_data.get("new_mock_title")
        qs = context.user_data.get("new_mock_questions", [])
        if not qs:
            await update.message.reply_text("Savollar yo'q.")
            return ConversationHandler.END
        with db() as conn:
            cur = conn.execute("INSERT INTO mocks(title, questions, created_at) VALUES (?,?,?)",
                               (title, json.dumps(qs, ensure_ascii=False), datetime.now().isoformat()))
            mid = cur.lastrowid
        await update.message.reply_text(f"✅ {title} qo'shildi (ID {mid}).")
        return ConversationHandler.END
    context.user_data["new_mock_questions"].append(txt)
    await update.message.reply_text(f"✅ Savol {len(context.user_data['new_mock_questions'])}. Yana yoki /done.")
    return ADD_MOCK_QUESTIONS

async def admin_mocks(update, context):
    if not is_admin(update.effective_user.id): return
    with db() as conn:
        rows = conn.execute("SELECT * FROM mocks ORDER BY id DESC").fetchall()
    if not rows:
        await update.message.reply_text("Mock yo'q."); return
    txt = "📚 Mocklar:\n\n" + "\n".join(
        f"#{r['id']} — {r['title']} ({len(json.loads(r['questions']))} savol)" for r in rows)
    await update.message.reply_text(txt)

async def admin_results(update, context):
    if not is_admin(update.effective_user.id): return
    with db() as conn:
        rows = conn.execute("""
            SELECT student_name, mock_id, COUNT(*) as cnt, AVG(band) as avg_band
            FROM submissions GROUP BY student_name, mock_id
            ORDER BY MAX(created_at) DESC LIMIT 30""").fetchall()
    if not rows:
        await update.message.reply_text("Natijalar yo'q."); return
    txt = "📊 So'nggi natijalar:\n\n" + "\n".join(
        f"👤 {r['student_name']} — Mock #{r['mock_id']} — {r['cnt']} savol — O'rtacha: {r['avg_band']:.1f}"
        for r in rows)
    await update.message.reply_text(txt)

async def admin_student(update, context):
    if not is_admin(update.effective_user.id): return
    if not context.args:
        await update.message.reply_text("Foydalanish: /student Ali"); return
    name = " ".join(context.args)
    with db() as conn:
        rows = conn.execute("SELECT * FROM submissions WHERE student_name LIKE ? ORDER BY id DESC",
                            (f"%{name}%",)).fetchall()
    if not rows:
        await update.message.reply_text("Topilmadi."); return
    txt = f"📋 {name}:\n\n" + "\n\n".join(
        f"❓ {r['question'][:60]}...\n🎯 {r['band']}\n📝 {r['transcript'][:120]}..." for r in rows)
    await update.message.reply_text(txt)

async def admin_export(update, context):
    if not is_admin(update.effective_user.id): return
    mock_id = None
    if context.args:
        try: mock_id = int(context.args[0])
        except ValueError: await update.message.reply_text("Foydalanish: /export [id]"); return
    await update.message.reply_text("📊 Excel tayyorlanmoqda...")
    path = export_results_to_excel(mock_id)
    await update.message.reply_document(document=open(path, "rb"),
                                        filename=os.path.basename(path), caption="📊 Natijalar")

async def admin_help(update, context):
    if not is_admin(update.effective_user.id): return
    await update.message.reply_text(
        "🛠 Admin buyruqlari:\n\n/addmock — yangi mock\n/mocks — mocklar\n"
        "/results — so'nggi natijalar\n/student Ali — bitta o'quvchi\n"
        "/export — Excel (barcha)\n/export 1 — Mock #1 Excel\n/help — yordam"
    )

async def cancel(update, context):
    await update.message.reply_text("Bekor qilindi.")
    return ConversationHandler.END

# ============ MAIN ============
def main():
    app = Application.builder().token(BOT_TOKEN).build()
    conv_student = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_name)],
            MOCK_SELECT: [CallbackQueryHandler(mock_selected, pattern=r"^mock_")],
            ANSWERING: [MessageHandler(filters.VOICE | filters.AUDIO, receive_voice),
                        CommandHandler("cancel", cancel)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    conv_admin = ConversationHandler(
        entry_points=[CommandHandler("addmock", admin_add_mock)],
        states={
            ADD_MOCK_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_mock_title)],
            ADD_MOCK_QUESTIONS: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_mock_question)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    app.add_handler(conv_admin)
    app.add_handler(CommandHandler("mocks", admin_mocks))
    app.add_handler(CommandHandler("results", admin_results))
    app.add_handler(CommandHandler("student", admin_student))
    app.add_handler(CommandHandler("export", admin_export))
    app.add_handler(CommandHandler("help", admin_help))
    app.add_handler(conv_student)

    port = int(os.getenv("PORT", "8000"))
    webhook_url = os.getenv("WEBHOOK_URL", "")
    if webhook_url:
        logger.info(f"Webhook rejimida ishga tushmoqda: {webhook_url}")
        app.run_webhook(
            listen="0.0.0.0",
            port=port,
            url_path="webhook",
            webhook_url=f"{webhook_url}/webhook",
        )
    else:
        logger.info("Polling rejimida ishga tushmoqda...")
        app.run_polling()

if __name__ == "__main__":
    main()
