import json
import logging
import os
import tempfile
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import edge_tts
from google import genai
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_CHAT_ID = int(os.environ.get("ADMIN_CHAT_ID", "0"))
STORAGE_CHANNEL_ID = int(os.environ["STORAGE_CHANNEL_ID"])
VOICE_NAME = os.environ.get("TTS_VOICE", "en-GB-SoniaNeural")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

DEFAULT_SPECS = [
    ("Part 1.1", 0, 30),
    ("Part 1.1", 0, 30),
    ("Part 1.1", 0, 30),
    ("Part 1.2", 0, 30),
    ("Part 1.2", 0, 30),
    ("Part 1.2", 0, 30),
    ("Part 2", 60, 120),
    ("Part 3", 60, 120),
]

DEFAULT_TEST_20 = [
    {"q_num": 1, "part": "Part 1.1", "title": "What do you do in the evenings?", "prep_sec": 0, "speak_sec": 30},
    {"q_num": 2, "part": "Part 1.1", "title": "Do you live in a house or flat?", "prep_sec": 0, "speak_sec": 30},
    {"q_num": 3, "part": "Part 1.1", "title": "What do you do when you are bored?", "prep_sec": 0, "speak_sec": 30},
    {"q_num": 4, "part": "Part 1.2", "title": "What do you see in these pictures?", "prep_sec": 0, "speak_sec": 30},
    {"q_num": 5, "part": "Part 1.2", "title": "What are the advantages of home-made food?", "prep_sec": 0, "speak_sec": 30},
    {"q_num": 6, "part": "Part 1.2", "title": "Which one do you prefer: Fast food or home-made food?", "prep_sec": 0, "speak_sec": 30},
    {"q_num": 7, "part": "Part 2", "title": "Describe an unforgettable learning experience you have had.", "prep_sec": 60, "speak_sec": 120},
    {"q_num": 8, "part": "Part 3", "title": "Public streets should have surveillance cameras (FOR/AGAINST).", "prep_sec": 60, "speak_sec": 120},
]

DB = {
    "tests": {"TEST_20": DEFAULT_TEST_20},
    "voice_cache": {},
    "sessions": {},
    "essays": {},
}
# admin_message_id -> ("speaking", sid, q_num) | ("essay", eid, 0)
REPLY_MAP: dict[int, tuple[str, str, int]] = {}


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass


def start_health_server() -> None:
    port = int(os.environ.get("PORT", 10000))
    HTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()


def normalize_test_id(raw: str) -> str:
    return raw.strip().upper().replace(" ", "_")


def build_script(item: dict) -> str:
    q_num = item["q_num"]
    part = item["part"]
    title = item["title"]
    if item["prep_sec"] > 0:
        return (
            f"{part}. You have {item['prep_sec'] // 60} minute to prepare "
            f"and {item['speak_sec'] // 60} minutes to speak. {title}"
        )
    return f"{part}, Question {q_num}. {title}"


def cancel_session_jobs(context: ContextTypes.DEFAULT_TYPE, sid: str) -> None:
    if not context.job_queue:
        return
    for job in context.job_queue.jobs():
        if isinstance(job.data, dict) and job.data.get("sid") == sid:
            job.schedule_removal()


async def sync_db_to_channel(bot) -> None:
    payload = json.dumps(
        {
            "tests": DB["tests"],
            "voice_cache": DB["voice_cache"],
            "sessions": DB["sessions"],
            "essays": DB["essays"],
        },
        ensure_ascii=False,
    ).encode("utf-8")

    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "bot_db.json"
        path.write_bytes(payload)
        with open(path, "rb") as doc:
            msg = await bot.send_document(
                chat_id=STORAGE_CHANNEL_ID,
                document=doc,
                filename="bot_db.json",
                caption="DB_SNAPSHOT",
                disable_notification=True,
            )
        try:
            await bot.pin_chat_message(
                chat_id=STORAGE_CHANNEL_ID,
                message_id=msg.message_id,
                disable_notification=True,
            )
        except Exception:
            pass


async def restore_db_from_channel(bot) -> None:
    try:
        chat = await bot.get_chat(STORAGE_CHANNEL_ID)
        pinned = chat.pinned_message
        if not pinned or not pinned.document:
            return
        tg_file = await pinned.document.get_file()
        raw = await tg_file.download_as_bytearray()
        loaded = json.loads(bytes(raw).decode("utf-8"))
        if isinstance(loaded, dict):
            DB["tests"] = loaded.get("tests") or {"TEST_20": DEFAULT_TEST_20}
            DB["voice_cache"] = loaded.get("voice_cache") or {}
            DB["sessions"] = loaded.get("sessions") or {}
            DB["essays"] = loaded.get("essays") or {}
            for sid, sess in DB["sessions"].items():
                for q_str, ans in (sess.get("answers") or {}).items():
                    mid = ans.get("admin_msg_id")
                    if mid:
                        REPLY_MAP[int(mid)] = ("speaking", sid, int(q_str))
            for eid, essay in DB["essays"].items():
                mid = essay.get("admin_msg_id")
                if mid:
                    REPLY_MAP[int(mid)] = ("essay", eid, 0)
    except Exception as exc:
        logger.warning("Channel DB restore skipped: %s", exc)


async def get_or_create_voice_id(bot, test_id: str, item: dict) -> str:
    key = f"{test_id}_Q{item['q_num']}_{VOICE_NAME}"
    if key in DB["voice_cache"]:
        return DB["voice_cache"][key]

    script = build_script(item)
    with tempfile.TemporaryDirectory() as tmpdir:
        mp3_path = os.path.join(tmpdir, f"{key}.mp3")
        await edge_tts.Communicate(script, VOICE_NAME).save(mp3_path)
        with open(mp3_path, "rb") as audio:
            sent = await bot.send_voice(
                chat_id=STORAGE_CHANNEL_ID,
                voice=audio,
                caption=key,
                disable_notification=True,
            )
        file_id = sent.voice.file_id
        DB["voice_cache"][key] = file_id
        await sync_db_to_channel(bot)
        return file_id


async def extract_8_questions(photo_bytes: bytes) -> list[str]:
    if not gemini_client:
        return []
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            img_path = Path(tmpdir) / "test.jpg"
            img_path.write_bytes(photo_bytes)
            uploaded = gemini_client.files.upload(file=str(img_path))
            resp = gemini_client.models.generate_content(
                model="gemini-2.5-flash",
                contents=[
                    uploaded,
                    "Extract exactly 8 speaking questions/prompts in order "
                    "(Part 1.1: 3, Part 1.2: 3, Part 2: 1, Part 3: 1). "
                    "Return ONLY a JSON array of 8 strings.",
                ],
            )
            raw = (resp.text or "").strip().removeprefix("```json").removesuffix("```").strip()
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed[:8]]
    except Exception as exc:
        logger.warning("OCR fallback: %s", exc)
    return []


async def prep_finished_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    sid = context.job.data["sid"]
    q_num = context.job.data["q_num"]
    sess = DB["sessions"].get(sid)
    if not sess or sess["status"] != "running" or sess["current_q"] != q_num:
        return
    item = DB["tests"][sess["test_id"]][q_num - 1]
    await context.bot.send_message(
        sess["student_id"],
        f"⏱ Tayyorgarlik tugadi! {item['speak_sec']}s ichida Q{q_num}/8 javob yuboring.",
    )
    context.job_queue.run_once(
        advance_question_job,
        when=item["speak_sec"],
        data={"sid": sid, "q_num": q_num},
    )


async def advance_question_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    sid = context.job.data["sid"]
    q_num = context.job.data["q_num"]
    sess = DB["sessions"].get(sid)
    if not sess or sess["status"] != "running" or sess["current_q"] != q_num:
        return
    items = DB["tests"][sess["test_id"]]
    if q_num < len(items):
        await send_question(context, sid, q_num + 1)
    else:
        await finish_session(context, sid)


async def finish_session(context: ContextTypes.DEFAULT_TYPE, sid: str) -> None:
    sess = DB["sessions"].get(sid)
    if not sess:
        return
    cancel_session_jobs(context, sid)
    sess["status"] = "finished"
    await sync_db_to_channel(context.bot)
    await context.bot.send_message(
        sess["student_id"],
        "✅ Speaking test yakunlandi! Javoblaringiz ustozga yuborildi.",
    )
    await context.bot.send_message(
        ADMIN_CHAT_ID,
        f"📌 Sessiya #{sid} ({sess['test_id']}) tugadi. Javoblar: {len(sess['answers'])}/8.",
    )


async def send_question(context: ContextTypes.DEFAULT_TYPE, sid: str, q_num: int) -> None:
    sess = DB["sessions"][sid]
    test_id = sess["test_id"]
    items = DB["tests"][test_id]
    item = items[q_num - 1]
    sess["current_q"] = q_num

    voice_id = await get_or_create_voice_id(context.bot, test_id, item)
    caption = (
        f"🎧 {test_id} — Q{q_num}/8 ({item['part']})\n"
        f"Savol: {item['title']}\n"
        f"Javob vaqti: {item['speak_sec']}s"
        + (f" | Tayyorgarlik: {item['prep_sec']}s" if item["prep_sec"] else "")
    )
    await context.bot.send_voice(sess["student_id"], voice_id, caption=caption)

    if item["prep_sec"] > 0:
        context.job_queue.run_once(
            prep_finished_job,
            when=item["prep_sec"],
            data={"sid": sid, "q_num": q_num},
        )
    else:
        context.job_queue.run_once(
            advance_question_job,
            when=item["speak_sec"],
            data={"sid": sid, "q_num": q_num},
        )

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "⏭ Keyingi savol" if q_num < len(items) else "✅ Testni yakunlash",
                callback_data=f"next:{sid}:{q_num}",
            )
        ]
    ])
    await context.bot.send_message(
        sess["student_id"],
        f"Savol {q_num}/8 faol. Ovozli javob yuboring yoki tayyor bo‘lsangiz tugmani bosing:",
        reply_markup=keyboard,
    )


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.id == ADMIN_CHAT_ID:
        await update.message.reply_text(
            "Admin menyu:\n"
            "• Rasm + caption (`TEST 21`) — yangi speaking test qo‘shish\n"
            "• `/tests` — testlar ro‘yxati\n"
            "• `/edit_q TEST_21 7 <matn>` — savolni tahrirlash\n"
            "• `/edit_time TEST_21 7 60 120` — vaqtni o‘zgartirish\n"
            "• O‘quvchi javobiga **Reply** — speaking tahlil yoki essay baho + feedback"
        )
        return
    await update.message.reply_text(
        "Assalomu alaykum! Kerakli bo‘limni tanlang:\n"
        "• `/tests` — Speaking (8 ta audio)\n"
        "• `/essay` — Writing/Essay (rasm yuborish)"
    )


async def tests_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    buttons = [
        [InlineKeyboardButton(tid, callback_data=f"start:{tid}")]
        for tid in sorted(DB["tests"].keys())
    ]
    await update.message.reply_text(
        "Speaking testni tanlang:", reply_markup=InlineKeyboardMarkup(buttons)
    )


async def essay_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data["awaiting_essay"] = True
    await update.message.reply_text(
        "✍️ Yozgan insho (essay) rasmini yuboring. Xohlasangiz caption’ga mavzuni yozing."
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data or ""

    if data.startswith("start:"):
        test_id = data.split(":", 1)[1]
        if test_id not in DB["tests"]:
            await query.message.reply_text("Test topilmadi.")
            return

        old_sid = context.user_data.get("active_session")
        if old_sid:
            cancel_session_jobs(context, old_sid)

        user = update.effective_user
        sid = uuid.uuid4().hex[:6].upper()
        DB["sessions"][sid] = {
            "student_id": user.id,
            "student_name": user.full_name or user.username or str(user.id),
            "test_id": test_id,
            "status": "running",
            "current_q": 1,
            "answers": {},
            "feedbacks": {},
        }
        context.user_data["active_session"] = sid
        context.user_data["awaiting_essay"] = False
        await query.message.reply_text(
            f"🚀 {test_id} boshlandi (#{sid}). 8 ta audio ketma-ket keladi."
        )
        await send_question(context, sid, 1)
        return

    if data.startswith("next:"):
        _, sid, q_str = data.split(":", 2)
        q_num = int(q_str)
        sess = DB["sessions"].get(sid)
        if not sess or sess["student_id"] != update.effective_user.id:
            await query.message.reply_text("Bu tugma sizning sessiyangizga tegishli emas.")
            return
        if sess["status"] != "running" or sess["current_q"] != q_num:
            await query.message.reply_text("Bu savol allaqachon o‘tib ketgan.")
            return

        cancel_session_jobs(context, sid)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass

        items = DB["tests"][sess["test_id"]]
        if q_num < len(items):
            await send_question(context, sid, q_num + 1)
        else:
            await finish_session(context, sid)


async def admin_photo_add_test(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    caption = (update.message.caption or "").strip()
    if not caption:
        await update.message.reply_text("Rasm captioniga nom yozing, masalan: TEST 21")
        return

    test_id = normalize_test_id(caption)
    photo = update.message.photo[-1]
    raw = bytes(await (await photo.get_file()).download_as_bytearray())
    questions = await extract_8_questions(raw)

    items = []
    for i in range(8):
        part, prep, speak = DEFAULT_SPECS[i]
        title = questions[i] if i < len(questions) else f"Question {i + 1}"
        items.append({"q_num": i + 1, "part": part, "title": title, "prep_sec": prep, "speak_sec": speak})

    DB["tests"][test_id] = items
    await sync_db_to_channel(context.bot)

    preview = "\n".join(f"{x['q_num']}. {x['title']} ({x['speak_sec']}s)" for x in items)
    await update.message.reply_text(
        f"✅ {test_id} saqlandi.\n\n{preview}\n\nTuzatish: /edit_q {test_id} <1..8> <matn>"
    )


async def handle_student_photo_essay(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    photo = update.message.photo[-1]
    topic = (update.message.caption or "Writing / Essay").strip()
    eid = uuid.uuid4().hex[:6].upper()

    caption = (
        f"✍️ ESSAY #{eid} | {user.full_name or user.username or user.id}\n"
        f"Mavzu: {topic}\n"
        f"Shu rasmga Reply qilib baho va tahlil yozing.\n"
        f"Masalan: Band 7.0 (62/75) — Good structure, improve cohesion."
    )
    admin_msg = await context.bot.send_photo(
        chat_id=ADMIN_CHAT_ID,
        photo=photo.file_id,
        caption=caption,
    )
    DB["essays"][eid] = {
        "student_id": user.id,
        "student_name": user.full_name or user.username or str(user.id),
        "topic": topic,
        "photo_file_id": photo.file_id,
        "admin_msg_id": admin_msg.message_id,
        "feedback": None,
    }
    REPLY_MAP[admin_msg.message_id] = ("essay", eid, 0)
    context.user_data["awaiting_essay"] = False
    await sync_db_to_channel(context.bot)
    await update.message.reply_text(f"✅ Insho (#{eid}) qabul qilindi. Baho va tahlil shu chatga keladi.")


async def edit_q_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.id != ADMIN_CHAT_ID or len(context.args) < 3:
        return
    test_id = normalize_test_id(context.args[0])
    q_num = int(context.args[1])
    if test_id not in DB["tests"] or q_num not in range(1, 9):
        return
    DB["tests"][test_id][q_num - 1]["title"] = " ".join(context.args[2:])
    prefix = f"{test_id}_Q{q_num}_"
    DB["voice_cache"] = {k: v for k, v in DB["voice_cache"].items() if not k.startswith(prefix)}
    await sync_db_to_channel(context.bot)
    await update.message.reply_text(f"✅ {test_id} Q{q_num} yangilandi.")


async def edit_time_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.id != ADMIN_CHAT_ID or len(context.args) != 4:
        return
    test_id = normalize_test_id(context.args[0])
    q_num, prep_sec, speak_sec = int(context.args[1]), int(context.args[2]), int(context.args[3])
    if test_id not in DB["tests"] or q_num not in range(1, 9):
        return
    item = DB["tests"][test_id][q_num - 1]
    item["prep_sec"] = prep_sec
    item["speak_sec"] = speak_sec
    await sync_db_to_channel(context.bot)
    await update.message.reply_text(f"✅ {test_id} Q{q_num}: prep={prep_sec}s, speak={speak_sec}s.")


async def handle_student_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    sid = context.user_data.get("active_session")
    sess = DB["sessions"].get(sid) if sid else None
    if not sess or sess["status"] != "running":
        await update.message.reply_text("Avval /tests orqali testni tanlang.")
        return

    q_num = sess["current_q"]
    item = DB["tests"][sess["test_id"]][q_num - 1]
    voice_id = update.message.voice.file_id

    admin_msg = await context.bot.send_voice(
        chat_id=ADMIN_CHAT_ID,
        voice=voice_id,
        caption=(
            f"🎙 #{sid} | {sess['student_name']} | {sess['test_id']} Q{q_num}/8\n"
            f"Savol: {item['title']}\n"
            f"Shu xabarga Reply qilib tahlil yozing."
        ),
    )
    sess["answers"][str(q_num)] = {"voice_file_id": voice_id, "admin_msg_id": admin_msg.message_id}
    REPLY_MAP[admin_msg.message_id] = ("speaking", sid, q_num)
    await sync_db_to_channel(context.bot)
    await update.message.reply_text(f"✅ Q{q_num}/8 javob qabul qilindi.")


async def handle_admin_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.id != ADMIN_CHAT_ID or not update.message.reply_to_message:
        return
    target = REPLY_MAP.get(update.message.reply_to_message.message_id)
    if not target:
        return
    kind, ref_id, q_num = target
    feedback_text = update.message.text.strip()

    if kind == "essay":
        essay = DB["essays"].get(ref_id)
        if not essay:
            return
        essay["feedback"] = feedback_text
        await sync_db_to_channel(context.bot)
        await context.bot.send_message(
            essay["student_id"],
            f"📝 Essay #{ref_id} baho va tahlili\nMavzu: {essay['topic']}\n\n{feedback_text}",
        )
        await update.message.reply_text(f"📤 Essay #{ref_id} bahosi yuborildi.")
        return

    sess = DB["sessions"].get(ref_id)
    if not sess:
        return
    item = DB["tests"][sess["test_id"]][q_num - 1]
    sess["feedbacks"][str(q_num)] = feedback_text
    await sync_db_to_channel(context.bot)
    await context.bot.send_message(
        sess["student_id"],
        f"📝 {sess['test_id']} — Q{q_num}/8 tahlili\nSavol: {item['title']}\n\n{feedback_text}",
    )
    await update.message.reply_text(f"📤 Yuborildi (#{ref_id}, Q{q_num}/8).")


async def post_init(app: Application) -> None:
    await restore_db_from_channel(app.bot)


def main() -> None:
    threading.Thread(target=start_health_server, daemon=True).start()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("tests", tests_cmd))
    app.add_handler(CommandHandler("essay", essay_cmd))
    app.add_handler(CommandHandler("edit_q", edit_q_cmd))
    app.add_handler(CommandHandler("edit_time", edit_time_cmd))
    app.add_handler(CallbackQueryHandler(on_callback))

    app.add_handler(MessageHandler(filters.Chat(ADMIN_CHAT_ID) & filters.PHOTO, admin_photo_add_test))
    app.add_handler(MessageHandler(filters.PHOTO & ~filters.Chat(ADMIN_CHAT_ID), handle_student_photo_essay))
    app.add_handler(MessageHandler(filters.VOICE & ~filters.Chat(ADMIN_CHAT_ID), handle_student_voice))
    app.add_handler(
        MessageHandler(
            filters.Chat(ADMIN_CHAT_ID) & filters.REPLY & filters.TEXT & ~filters.COMMAND,
            handle_admin_reply,
        )
    )
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
