import asyncio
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
    "users": {},         # str(user_id) -> {"name": ..., "username": ...}
    "tests": {"TEST_20": DEFAULT_TEST_20},
    "test_images": {},   # test_id -> file_id
    "essay_topics": [],  # [{"id": ..., "title": ..., "prompt": ...}]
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


def register_user(update: Update) -> None:
    user = update.effective_user
    if not user or user.is_bot:
        return
    DB["users"][str(user.id)] = {
        "name": user.full_name or str(user.id),
        "username": user.username or "",
    }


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
    payload = json.dumps(DB, ensure_ascii=False).encode("utf-8")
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
            DB["users"] = loaded.get("users") or {}
            DB["tests"] = loaded.get("tests") or {"TEST_20": DEFAULT_TEST_20}
            DB["test_images"] = loaded.get("test_images") or {}
            DB["essay_topics"] = loaded.get("essay_topics") or []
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


def teacher_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📢 E’lon yuborish", callback_data="adm:broadcast"),
            InlineKeyboardButton("🖼 Speaking test rasmi", callback_data="adm:photo_menu"),
        ],
        [
            InlineKeyboardButton("✍️ Insho mavzusi yuborish", callback_data="adm:essay_topic"),
            InlineKeyboardButton("📥 Kelgan javoblar", callback_data="adm:submissions"),
        ],
        [
            InlineKeyboardButton("📋 Testlar ro‘yxati", callback_data="adm:list_tests"),
            InlineKeyboardButton("📊 Statistika", callback_data="adm:stats"),
        ],
    ])


def speaking_feedback_keyboard(sid: str, q_num: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("8.0", callback_data=f"qfb:sp:{sid}:{q_num}:Band 8.0"),
            InlineKeyboardButton("7.0", callback_data=f"qfb:sp:{sid}:{q_num}:Band 7.0"),
            InlineKeyboardButton("6.0", callback_data=f"qfb:sp:{sid}:{q_num}:Band 6.0"),
            InlineKeyboardButton("5.5", callback_data=f"qfb:sp:{sid}:{q_num}:Band 5.5"),
        ],
        [
            InlineKeyboardButton("✍️ Feedback yozish", callback_data=f"fb_sp:{sid}:{q_num}"),
            InlineKeyboardButton("🔁 Qayta", callback_data=f"retry:sp:{sid}:{q_num}"),
        ],
    ])


def essay_feedback_keyboard(eid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("75/75", callback_data=f"qfb:es:{eid}:75/75 (Band 9.0)"),
            InlineKeyboardButton("65/75", callback_data=f"qfb:es:{eid}:65/75 (Band 7.5)"),
            InlineKeyboardButton("55/75", callback_data=f"qfb:es:{eid}:55/75 (Band 6.5)"),
            InlineKeyboardButton("45/75", callback_data=f"qfb:es:{eid}:45/75 (Band 5.5)"),
        ],
        [
            InlineKeyboardButton("✍️ Baho + Feedback", callback_data=f"fb_es:{eid}"),
            InlineKeyboardButton("🔁 Qayta", callback_data=f"retry:es:{eid}"),
        ],
    ])


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update)
    uid = update.effective_user.id if update.effective_user else 0
    if is_admin(update):
        await update.message.reply_text(
            f"👨‍🏫 O‘qituvchi menyusi (ID: {uid}):",
            reply_markup=teacher_menu_keyboard(),
        )
        return
    await update.message.reply_text(
        "Bo‘limni tanlang:\n"
        "• /tests — Speaking (8 ta audio)\n"
        "• /essay — Writing/Essay (mavzu tanlash yoki rasm)"
    )


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update)
    uid = update.effective_user.id if update.effective_user else 0
    if is_admin(update):
        await update.message.reply_text(
            f"👨‍🏫 O‘qituvchi menyusi (ID: {uid}):",
            reply_markup=teacher_menu_keyboard(),
        )
        return
    await update.message.reply_text(f"Sizning ID: {uid} (ADMIN_CHAT_ID: {ADMIN_CHAT_ID})")


async def tests_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update)
    buttons = [
        [InlineKeyboardButton(tid, callback_data=f"start:{tid}")]
        for tid in sorted(DB["tests"].keys())
    ]
    await update.message.reply_text("Speaking testni tanlang:", reply_markup=InlineKeyboardMarkup(buttons))


async def essay_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update)
    topics = DB["essay_topics"][-5:]
    if topics:
        rows = [
            [InlineKeyboardButton(f"📌 {t['title'][:35]}", callback_data=f"pick_topic:{t['id']}")]
            for t in reversed(topics)
        ]
        rows.append([InlineKeyboardButton("🖼 Erkin mavzuda rasm yuborish", callback_data="pick_topic:FREE")])
        await update.message.reply_text("Insho mavzusini tanlang:", reply_markup=InlineKeyboardMarkup(rows))
        return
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
            f"✅ Sessiya #{sid} ({sess['student_name']}, {sess['test_id']}) tugadi. Javoblar: {len(sess['answers'])}/8.",
        )


async def send_question(context: ContextTypes.DEFAULT_TYPE, sid: str, q_num: int) -> None:
    sess = DB["sessions"][sid]
    test_id = sess["test_id"]
    items = DB["tests"][test_id]
    item = items[q_num - 1]
    sess["current_q"] = q_num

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


async def deliver_feedback(context: ContextTypes.DEFAULT_TYPE, kind: str, ref_id: str, q_num: int, text: str, reply_target) -> None:
    if kind == "essay":
        essay = DB["essays"].get(ref_id)
        if not essay:
            return
        essay["feedback"] = text
        try:
            await sync_db_to_channel(context.bot)
        except Exception:
            pass
        await context.bot.send_message(
            essay["student_id"],
            f"📝 Essay #{ref_id} baho va tahlili\nMavzu: {essay['topic']}\n\n{text}",
        )
        await reply_target.reply_text(f"✅ Essay #{ref_id} bahosi yuborildi.")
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
        f"📝 {sess['test_id']} Q{q_num}/8 ({item['part']}) tahlili\nSavol: {item['title']}\n\n{text}",
    )
    await reply_target.reply_text(f"✅ Yuborildi (#{ref_id}, Q{q_num}/8).")


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update)
    query = update.callback_query
    await query.answer()
    data = query.data or ""

    if data == "adm:broadcast":
        context.user_data["admin_mode"] = "broadcast"
        await query.message.reply_text(
            f"📢 A’zolarga yuboriladigan e’lon matnini yozing (jami: {len(DB['users'])} ta a’zo)."
        )
        return

    if data == "adm:photo_menu":
        rows = [[InlineKeyboardButton("➕ Yangi test (rasm + caption)", callback_data="adm:new_test")]]
        for tid in sorted(DB["tests"].keys()):
            rows.append([InlineKeyboardButton(f"🖼 {tid} ga rasm", callback_data=f"pick_img:{tid}")])
        await query.message.reply_text("Speaking test rasmini tanlang:", reply_markup=InlineKeyboardMarkup(rows))
        return

    if data == "adm:new_test":
        context.user_data["admin_mode"] = "new_test"
        context.user_data.pop("attach_test_id", None)
        await query.message.reply_text("Yangi test rasmini yuboring va caption’ga nom yozing (masalan: TEST 21).")
        return

    if data.startswith("pick_img:"):
        tid = data.split(":", 1)[1]
        context.user_data["admin_mode"] = "attach_img"
        context.user_data["attach_test_id"] = tid
        await query.message.reply_text(f"{tid} uchun rasm yuboring (Part 1.2, Part 2, Part 3 da chiqadi).")
        return

    if data == "adm:essay_topic":
        context.user_data["admin_mode"] = "essay_topic"
        await query.message.reply_text(
            "✍️ Yangi insho mavzusini yozing.\n"
            "Format: `Mavzu nomi | Batafsil topshiriq` (yoki shunchaki matn)."
        )
        return

    if data == "adm:submissions":
        lines = []
        for eid, e in list(DB["essays"].items())[-5:]:
            st = "✅ baholandi" if e.get("feedback") else "⏳ kutilmoqda"
            lines.append(f"• Essay #{eid} — {e['topic'][:30]} ({st})")
        for sid, s in list(DB["sessions"].items())[-5:]:
            lines.append(f"• Speaking #{sid} — {s['student_name']} ({s['test_id']}, {len(s['answers'])}/8)")
        await query.message.reply_text("📥 Oxirgi javoblar:\n" + ("\n".join(lines) or "Hali javob yo‘q"))
        return

    if data == "adm:list_tests":
        lines = [
            f"• {tid} ({'rasm bor' if tid in DB['test_images'] else 'rasm yo‘q'})"
            for tid in sorted(DB["tests"].keys())
        ]
        await query.message.reply_text("\n".join(lines) or "Testlar yo‘q")
        return

    if data == "adm:stats":
        pending_essays = sum(1 for e in DB["essays"].values() if not e.get("feedback"))
        await query.message.reply_text(
            f"📊 Statistika:\n"
            f"• A’zolar: {len(DB['users'])}\n"
            f"• Testlar: {len(DB['tests'])}\n"
            f"• Speaking sessiyalar: {len(DB['sessions'])}\n"
            f"• Esselar: {len(DB['essays'])} (tekshirilmagan: {pending_essays})"
        )
        return

    if data.startswith("pick_topic:"):
        tid = data.split(":", 1)[1]
        if tid == "FREE":
            context.user_data["selected_essay_topic"] = "
