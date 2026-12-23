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
        [InlineKeyboardButton("ℹ️ Mening ID", callback_data="adm:my_id")],
    ])


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    if is_admin(update):
        await update.message.reply_text(
            f"Admin panel (ID: {uid}). Tugmani tanlang:",
            reply_markup=admin_panel_keyboard(),
        )
        return
    await update.message.reply_text(
        f"Bo‘limni tanlang (sizning ID: {uid}):\n"
        "• /tests — Speaking (8 ta savol)\n"
        "• /essay — Writing/Essay (rasm)\n"
        "• /admin — Admin panel (agar ADMIN_CHAT_ID sizniki bo‘lsa)"
    )


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    if is_admin(update):
        await update.message.reply_text(
            f"Admin panel (ID: {uid}). Tugmani tanlang:",
            reply_markup=admin_panel_keyboard(),
        )
        return
    await update.message.reply_text(
        f"⛔ Siz admin emassiz.\nSizning ID: {uid}\nRender ADMIN_CHAT_ID: {ADMIN_CHAT_ID}"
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
