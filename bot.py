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
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands,
    Update,
)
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


def _parse_int_env(name: str, default: int = 0) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    cleaned = raw.strip('"').strip("'")
    if cleaned.lstrip("-").isdigit():
        return int(cleaned)
    return default


BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_CHAT_ID = _parse_int_env("ADMIN_CHAT_ID", 634246868)
STORAGE_CHANNEL_ID = _parse_int_env("STORAGE_CHANNEL_ID", 0)
VOICE_NAME = (os.environ.get("TTS_VOICE") or "en-GB-SoniaNeural").strip()
GEMINI_API_KEY = (os.environ.get("GEMINI_API_KEY") or "").strip()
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
    "users": {},
    "tests": {"TEST_20": DEFAULT_TEST_20},
    "test_images": {},
    "essay_topics": [],
    "voice_cache": {},
    "sessions": {},
    "essays": {},
}
REPLY_MAP: dict[int, tuple[str, str, int]] = {}
_DB_SYNC_LOCK = asyncio.Lock()


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass


def start_health_server() -> None:
    port = _parse_int_env("PORT", 10000)
    HTTPServer(("0.0.0.0", port), HealthHandler).serve_forever()


def normalize_test_id(raw: str) -> str:
    return raw.strip().upper().replace(" ", "_")


def is_admin(update: Update) -> bool:
    uid = update.effective_user.id if update.effective_user else 0
    cid = update.effective_chat.id if update.effective_chat else 0
    return ADMIN_CHAT_ID != 0 and (uid == ADMIN_CHAT_ID or cid == ADMIN_CHAT_ID)


def register_user(update: Update) -> None:
    user = update.effective_user
    if not user or user.is_bot:
        return
    DB["users"][str(user.id)] = {
        "name": user.full_name or user.username or str(user.id),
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
    async with _DB_SYNC_LOCK:
        try:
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
        except Exception as exc:
            logger.warning("Channel DB sync skipped: %s", exc)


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
            DB["tests"] = loaded.get("tests") if "tests" in loaded else {"TEST_20": DEFAULT_TEST_20}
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
        mp3_path = os.path.join(tmpdir, f"{key}.mp3
