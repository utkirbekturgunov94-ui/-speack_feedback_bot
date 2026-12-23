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
from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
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
STORAGE_CHANNEL_ID = int(os.environ.get("STORAGE_CHANNEL_ID", "0"))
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
    "test_images": {},   # test_id -> file_id
    "voice_cache": {},   # test_id_Q{n}_VOICE -> file_id
    "sessions": {},
    "essays": {},
}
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


def is_admin(update: Update) -> bool:
    uid = update.effective_user.id if update.effective_user else 0
    cid = update.effective_chat.id if update.effective_chat else 0
    return ADMIN_CHAT_ID != 0 and (cid == ADMIN_CHAT_ID or uid == ADMIN_CHAT_ID)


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
    if not STORAGE_CHANNEL_ID:
        return
    payload = json.dumps(
        {
            "tests": DB["tests"],
            "test_images": DB["test_images"],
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
    if not STORAGE_CHANNEL_ID:
        return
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
            DB["test_images"] = loaded.get("test_images") or {}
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


async def send_question_voice(bot, chat_id: int, test_id: str, item: dict, caption: str) -> None:
    key = f"{test_id}_Q{item['q_num']}_{VOICE_NAME}"
    cached_id = DB["voice_cache"].get(key)
    if cached_id:
        try:
            await bot.send_voice(chat_id=chat_id, voice=cached_id, caption=caption)
            return
        except Exception:
            pass
    script = build_script(item)
    with tempfile.TemporaryDirectory() as tmpdir:
        mp3_path = os.path.join(tmpdir, f"{key}.mp3")
        await edge_tts.Communicate(script, VOICE_NAME).save(mp3_path)
        with open(mp3_path, "rb") as audio:
            sent = await bot.send_voice(chat_id=chat_id, voice=audio, caption=caption)
        DB["voice_cache"][key] = sent.voice.file_id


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


def admin_panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Yangi test (rasm)", callback_data="adm:new_test")],
        [InlineKeyboardButton("🖼 Testga rasm biriktirish", callback_data="adm:attach_img")],
        [InlineKeyboardButton("📋 Testlar ro‘yxati", callback_data="adm:list_tests")],
    ])


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if is_admin(update):
        await update.message.reply_text(
            f"Admin panel (ID: {update.effective_user.id}). Tugmani tanlang:",
            reply_markup=admin_panel_keyboard(),
        )
        return
    await update.message.reply_text(
        "Bo‘limni tanlang:\n• /tests — Speaking (8 ta savol)\n• /essay — Writing/Essay (rasm)"
    )


async def tests_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    buttons = [
        [InlineKeyboardButton(tid, callback_data=f"start:{tid}")]
        for tid in sorted(DB["tests"].keys())
    ]
    await update.message.reply_text("Speaking testni tanlang:", reply_markup=InlineKeyboardMarkup(buttons))


async def essay_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data["awaiting_essay"] = True
    await update.message.reply_text("Insho rasmini yuboring (caption’ga mavzu yozish mumkin).")


async def prep_finished_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    sid = context.job.data["sid"]
    q_num = context.job.data["q_num"]
    sess = DB["sessions"].get(sid)
    if not sess or sess["status"] != "running" or sess["current_q"] != q_num:
        return
    item = DB["tests"][sess["test_id"]][q_num - 1]
    await context.bot.send_message(
        sess["student_id"],
        f"Tayyorgarlik tugadi! {item['speak_sec']}s ichida Q{q_num}/8 javob yuboring.",
    )
    context.job_queue.run_once(advance_question_job, when=item["speak_sec"], data={"sid": sid, "q_num": q_num})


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
    try:
        await sync_db_to_channel(context.bot)
    except Exception:
        pass
    await context.bot.send_message(sess["student_id"], "Speaking test yakunlandi! Javoblaringiz ustozga yuborildi.")
    if ADMIN_CHAT_ID:
        await context.bot.send_message(
            ADMIN_CHAT_ID,
            f"Sessiya #{sid} ({sess['student_name']}, {sess['test_id']}) tugadi. Javoblar: {len(sess['answers'])}/8.",
        )


async def send_question(context: ContextTypes.DEFAULT_TYPE, sid: str, q_num: int) -> None:
    sess = DB["sessions"][sid]
    test_id = sess["test_id"]
    items = DB["tests"][test_id]
    item = items[q_num - 1]
    sess["current_q"] = q_num

    # Part 1.2 (Q4-Q6), Part 2 (Q7), Part 3 (Q8) da test rasmi ko'rinadi
    img_id = DB["test_images"].get(test_id)
    if img_id and q_num in (4, 7, 8):
        try:
            await context.bot.send_photo(
                chat_id=sess["student_id"],
                photo=img_id,
                caption=f"{test_id} — {item['part']} (Savol {q_num}/8)",
            )
        except Exception as exc:
            logger.warning("Photo send failed: %s", exc)

    caption = (
        f"{test_id} — Q{q_num}/8 ({item['part']})\n"
        f"Savol: {item['title']}\n"
        f"Javob vaqti: {item['speak_sec']}s"
        + (f" | Tayyorgarlik: {item['prep_sec']}s" if item["prep_sec"] else "")
    )
    try:
        await send_question_voice(context.bot, sess["student_id"], test_id, item, caption)
    except Exception as exc:
        logger.warning("Voice fallback Q%s: %s", q_num, exc)
        await context.bot.send_message(
            sess["student_id"],
            f"{caption}\n\nAudio vaqtincha yuborilmadi ({type(exc).__name__}). Matnni o‘qib javob bering.",
        )

    if item["prep_sec"] > 0:
        context.job_queue.run_once(prep_finished_job, when=item["prep_sec"], data={"sid": sid, "q_num": q_num})
    else:
        context.job_queue.run_once(advance_question_job, when=item["speak_sec"], data={"sid": sid, "q_num": q_num})

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("Keyingi savol" if q_num < len(items) else "Testni yakunlash", callback_data=f"next:{sid}:{q_num}")]
    ])
    await context.bot.send_message(
        sess["student_id"],
        f"Savol {q_num}/8 faol. Ovozli javob yuboring yoki tugmani bosing:",
        reply_markup=keyboard,
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data or ""

    if data == "adm:new_test":
        context.user_data["admin_mode"] = "new_test"
        context.user_data.pop("attach_test_id", None)
        await query.message.reply_text("Yangi test rasmini yuboring va caption’ga nom yozing (masalan: TEST 21).")
        return

    if data == "adm:attach_img":
        rows = [
            [InlineKeyboardButton(f"🖼 {tid}", callback_data=f"pick_img:{tid}")]
            for tid in sorted(DB["tests"].keys())
        ]
        await query.message.reply_text("Qaysi testga rasm biriktirasiz?", reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith("pick_img:"):
        tid = data.split(":", 1)[1]
        context.user_data["admin_mode"] = "attach_img"
        context.user_data["attach_test_id"] = tid
        await query.message.reply_text(f"{tid} uchun rasm yuboring (Part 1.2, Part 2, Part 3 da ko‘rinadi).")
        return

    if data == "adm:list_tests":
        lines = [
            f"• {tid} ({'rasm bor' if tid in DB['test_images'] else 'rasm yo‘q'})"
            for tid in sorted(DB["tests"].keys())
        ]
        await query.message.reply_text("\n".join(lines) or "Testlar yo‘q")
        return

    if data.startswith("fb_sp:"):
        _, sid, q_str = data.split(":", 2)
        context.user_data["pending_fb"] = ("speaking", sid, int(q_str))
        await query.message.reply_text(
            f"#{sid} Q{q_str}/8 uchun feedback yozing:",
            reply_markup=ForceReply(selective=True),
        )
        return

    if data.startswith("fb_es:"):
        _, eid = data.split(":", 1)
        context.user_data["pending_fb"] = ("essay", eid, 0)
        await query.message.reply_text(
            f"Essay #{eid} uchun baho va feedback yozing:",
            reply_markup=ForceReply(selective=True),
        )
        return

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
        await query.message.reply_text(f"{test_id} boshlandi (#{sid}). Savollar yuborilyapti...")
        try:
            await send_question(context, sid, 1)
        except Exception as exc:
            await query.message.reply_text(f"Xato: {type(exc).__name__}: {exc}")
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


async def admin_photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tg_obj = update.message.photo[-1] if update.message.photo else update.message.document
    if not tg_obj:
        return
    photo_file_id = update.message.photo[-1].file_id if update.message.photo else None
    raw = bytes(await (await tg_obj.get_file()).download_as_bytearray())

    if not photo_file_id and STORAGE_CHANNEL_ID:
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "test.jpg"
            p.write_bytes(raw)
            with open(p, "rb") as f:
                sent = await context.bot.send_photo(chat_id=STORAGE_CHANNEL_ID, photo=f, disable_notification=True)
                photo_file_id = sent.photo[-1].file_id

    mode = context.user_data.get("admin_mode")
    if mode == "attach_img" and context.user_data.get("attach_test_id"):
        tid = context.user_data.pop("attach_test_id")
        context.user_data.pop("admin_mode", None)
        if photo_file_id:
            DB["test_images"][tid] = photo_file_id
            try:
                await sync_db_to_channel(context.bot)
            except Exception:
                pass
        await update.message.reply_text(f"✅ {tid} ga rasm biriktirildi (Part 1.2, Part 2, Part 3 da chiqadi).")
        return

    caption = (update.message.caption or "").strip()
    if not caption:
        await update.message.reply_text("Caption’ga test nomini yozing (masalan: TEST 21) yoki tugmadan test tanlang.")
        return

    test_id = normalize_test_id(caption)
    await update.message.reply_text(f"⏳ {test_id} o‘qilyapti...")
    questions = await extract_8_questions(raw)
    if photo_file_id:
        DB["test_images"][test_id] = photo_file_id

    items = []
    for i in range(8):
        part, prep, speak = DEFAULT_SPECS[i]
        title = questions[i] if i < len(questions) else f"Question {i + 1}"
        items.append({"q_num": i + 1, "part": part, "title": title, "prep_sec": prep, "speak_sec": speak})

    DB["tests"][test_id] = items
    context.user_data.pop("admin_mode", None)
    try:
        await sync_db_to_channel(context.bot)
    except Exception:
        pass
    preview = "\n".join(f"{x['q_num']}. {x['title']} ({x['speak_sec']}s)" for x in items)
    await update.message.reply_text(f"✅ {test_id} saqlandi.\n\n{preview}", reply_markup=admin_panel_keyboard())


async def student_photo_essay_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not ADMIN_CHAT_ID:
        return
    user = update.effective_user
    tg_obj = update.message.photo[-1] if update.message.photo else update.message.document
    if not tg_obj:
        return
    topic = (update.message.caption or "Writing / Essay").strip()
    eid = uuid.uuid4().hex[:6].upper()
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✍️ Baho / Feedback", callback_data=f"fb_es:{eid}")]])
    admin_msg = await context.bot.send_photo(
        chat_id=ADMIN_CHAT_ID,
        photo=tg_obj.file_id,
        caption=f"✍️ ESSAY #{eid} | {user.full_name or user.id}\nMavzu: {topic}",
        reply_markup=kb,
    )
    DB["essays"][eid] = {"student_id": user.id, "topic": topic, "admin_msg_id": admin_msg.message_id, "feedback": None}
    REPLY_MAP[admin_msg.message_id] = ("essay", eid, 0)
    try:
        await sync_db_to_channel(context.bot)
    except Exception:
        pass
    await update.message.reply_text(f"Insho (#{eid}) qabul qilindi.")


async def handle_student_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    sid = context.user_data.get("active_session")
    sess = DB["sessions"].get(sid) if sid else None
    if not sess or sess["status"] != "running":
        await update.message.reply_text("Avval /tests orqali testni tanlang.")
        return
    if not ADMIN_CHAT_ID:
        await update.message.reply_text("Admin ID sozlanmagan.")
        return

    q_num = sess["current_q"]
    item = DB["tests"][sess["test_id"]][q_num - 1]
    voice_id = update.message.voice.file_id
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✍️ Feedback yuborish", callback_data=f"fb_sp:{sid}:{q_num}")]])

    try:
        admin_msg = await context.bot.send_voice(
            chat_id=ADMIN_CHAT_ID,
            voice=voice_id,
            caption=(
                f"🎙 #{sid} | {sess['student_name']} | {sess['test_id']} Q{q_num}/8 ({item['part']})\n"
                f"Savol: {item['title']}"
            ),
            reply_markup=kb,
        )
    except Exception as exc:
        admin_msg = await context.bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=(
                f"⚠️ Audio yuborilmadi ({type(exc).__name__})\n"
                f"#{sid} | {sess['student_name']} | {sess['test_id']} Q{q_num}/8\n"
                f"Savol: {item['title']}"
            ),
            reply_markup=kb,
        )

    sess["answers"][str(q_num)] = {"voice_file_id": voice_id, "admin_msg_id": admin_msg.message_id}
    REPLY_MAP[admin_msg.message_id] = ("speaking", sid, q_num)
    try:
        await sync_db_to_channel(context.bot)
    except Exception:
        pass
    await update.message.reply_text(f"Q{q_num}/8 javob qabul qilindi.")


async def deliver_feedback(context: ContextTypes.DEFAULT_TYPE, kind: str, ref_id: str, q_num: int, text: str, admin_reply_to) -> None:
    if kind == "essay":
        essay = DB["essays"].get(ref_id)
        if not essay:
            return
        essay["feedback"] = text
        try:
            await sync_db_to_channel(context.bot)
        except Exception:
            pass
        await context.bot.send_message(essay["student_id"], f"📝 Essay #{ref_id} baho va tahlili:\n\n{text}")
        await admin_reply_to.reply_text(f"✅ Essay #{ref_id} yuborildi.")
        return

    sess = DB["sessions"].get(ref_id)
    if not sess:
        return
    item = DB["tests"][sess["test_id"]][q_num - 1]
    sess["feedbacks"][str(q_num)] = text
    try:
        await sync_db_to_channel(context.bot)
    except Exception:
        pass
    await context.bot.send_message(
        sess["student_id"],
        f"📝 {sess['test_id']} Q{q_num}/8 ({item['part']}) tahlili:\nSavol: {item['title']}\n\n{text}",
    )
    await admin_reply_to.reply_text(f"✅ Yuborildi (#{ref_id}, Q{q_num}/8).")


async def handle_admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    text = (update.message.text or "").strip()
    if not text:
        return

    pending = context.user_data.pop("pending_fb", None)
    if pending:
        kind, ref_id, q_num = pending
        await deliver_feedback(context, kind, ref_id, q_num, text, update.message)
        return

    if update.message.reply_to_message:
        target = REPLY_MAP.get(update.message.reply_to_message.message_id)
        if target:
            kind, ref_id, q_num = target
            await deliver_feedback(context, kind, ref_id, q_num, text, update.message)


async def post_init(app: Application) -> None:
    await restore_db_from_channel(app.bot)


def main() -> None:
    threading.Thread(target=start_health_server, daemon=True).start()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    photo_or_doc_img = filters.PHOTO | filters.Document.IMAGE
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("admin", start_cmd))
    app.add_handler(CommandHandler("tests", tests_cmd))
    app.add_handler(CommandHandler("essay", essay_cmd))
    app.add_handler(CallbackQueryHandler(on_callback))

    app.add_handler(MessageHandler(filters.Chat(ADMIN_CHAT_ID) & photo_or_doc_img, admin_photo_handler))
    app.add_handler(MessageHandler(photo_or_doc_img & ~filters.Chat(ADMIN_CHAT_ID), student_photo_essay_handler))
    app.add_handler(MessageHandler(filters.VOICE & ~filters.Chat(ADMIN_CHAT_ID), handle_student_voice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_admin_text))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
