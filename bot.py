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
    "users": {},
    "tests": {"TEST_20": DEFAULT_TEST_20},
    "test_images": {},
    "essay_topics": [],
    "voice_cache": {},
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
            InlineKeyboardButton("E'lon yuborish", callback_data="adm:broadcast"),
            InlineKeyboardButton("Speaking test rasmi", callback_data="adm:photo_menu"),
        ],
        [
            InlineKeyboardButton("Insho mavzusi", callback_data="adm:essay_menu"),
            InlineKeyboardButton("Kelgan javoblar", callback_data="adm:submissions"),
        ],
        [
            InlineKeyboardButton("Testlar ro'yxati", callback_data="adm:list_tests"),
            InlineKeyboardButton("Statistika", callback_data="adm:stats"),
        ],
    ])


def essay_admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Yangi mavzu yuborish", callback_data="adm:essay_topic")],
        [InlineKeyboardButton("Mavzularni o'chirish", callback_data="adm:del_topics")],
        [InlineKeyboardButton("Orqaga", callback_data="adm:back_menu")],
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
            InlineKeyboardButton("Feedback", callback_data=f"fb_sp:{sid}:{q_num}"),
            InlineKeyboardButton("Audio FB", callback_data=f"afb_sp:{sid}:{q_num}"),
            InlineKeyboardButton("Qayta", callback_data=f"retry:sp:{sid}:{q_num}"),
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
            InlineKeyboardButton("Baho+FB", callback_data=f"fb_es:{eid}"),
            InlineKeyboardButton("Audio FB", callback_data=f"afb_es:{eid}"),
            InlineKeyboardButton("Qayta", callback_data=f"retry:es:{eid}"),
        ],
    ])


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update)
    uid = update.effective_user.id if update.effective_user else 0
    if is_admin(update):
        await update.message.reply_text(
            f"O'qituvchi menyusi (ID: {uid}):",
            reply_markup=teacher_menu_keyboard(),
        )
        return
    await update.message.reply_text(
        "Bo'limni tanlang:\n"
        "- /tests - Speaking (8 ta audio)\n"
        "- /essay - Writing/Essay (mavzu tanlash yoki rasm)"
    )


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update)
    uid = update.effective_user.id if update.effective_user else 0
    if is_admin(update):
        await update.message.reply_text(
            f"O'qituvchi menyusi (ID: {uid}):",
            reply_markup=teacher_menu_keyboard(),
        )
        return
    await update.message.reply_text(f"Sizning ID: {uid} (ADMIN_CHAT_ID: {ADMIN_CHAT_ID})")


async def tests_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update)
    if not DB["tests"]:
        await update.message.reply_text("Hozircha faol Speaking testlar yo'q.")
        return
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
            [InlineKeyboardButton(t["title"][:35], callback_data=f"pick_topic:{t['id']}")]
            for t in reversed(topics)
        ]
        rows.append([InlineKeyboardButton("Erkin mavzuda rasm yuborish", callback_data="pick_topic:FREE")])
        await update.message.reply_text("Insho mavzusini tanlang:", reply_markup=InlineKeyboardMarkup(rows))
        return
    context.user_data["awaiting_essay"] = True
    await update.message.reply_text("Insho rasmini yuboring (caption'ga mavzu yozish mumkin).")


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
    if context.job_queue:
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
        "Speaking test yakunlandi! Javoblaringiz ustozga yuborildi.",
    )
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

    img_id = DB["test_images"].get(test_id)
    if img_id and q_num in (4, 7, 8):
        try:
            await context.bot.send_photo(
                chat_id=sess["student_id"],
                photo=img_id,
                caption=f"{test_id} - {item['part']} (Savol {q_num}/8)",
            )
        except Exception as exc:
            logger.warning("Photo send failed: %s", exc)

    caption = (
        f"{test_id} - Q{q_num}/8 ({item['part']})\n"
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
            f"{caption}\n\nAudio vaqtincha yuborilmadi ({type(exc).__name__}). Matnni o'qib javob bering.",
        )

    if context.job_queue:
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
                "Keyingi savol" if q_num < len(items) else "Testni yakunlash",
                callback_data=f"next:{sid}:{q_num}",
            )
        ]
    ])
    await context.bot.send_message(
        sess["student_id"],
        f"Savol {q_num}/8 faol. Ovozli javob yuboring yoki tugmani bosing:",
        reply_markup=keyboard,
    )


async def deliver_feedback(
    context: ContextTypes.DEFAULT_TYPE,
    kind: str,
    ref_id: str,
    q_num: int,
    text: str,
    reply_target,
) -> None:
    if kind == "essay":
        essay = DB["essays"].get(ref_id)
        if not essay:
            return
        essay["feedback"] = text
        await sync_db_to_channel(context.bot)
        await context.bot.send_message(
            essay["student_id"],
            f"Essay #{ref_id} baho va tahlili\nMavzu: {essay['topic']}\n\n{text}",
        )
        await reply_target.reply_text(f"Essay #{ref_id} bahosi yuborildi.")
        return

    sess = DB["sessions"].get(ref_id)
    if not sess:
        return
    item = DB["tests"][sess["test_id"]][q_num - 1]
    sess.setdefault("feedbacks", {})[str(q_num)] = text
    await sync_db_to_channel(context.bot)
    await context.bot.send_message(
        sess["student_id"],
        f"{sess['test_id']} Q{q_num}/8 ({item['part']}) tahlili\nSavol: {item['title']}\n\n{text}",
    )
    await reply_target.reply_text(f"Yuborildi (#{ref_id}, Q{q_num}/8).")


async def deliver_audio_feedback(
    context: ContextTypes.DEFAULT_TYPE,
    kind: str,
    ref_id: str,
    q_num: int,
    voice_id: str,
    reply_target,
) -> None:
    if kind == "essay":
        essay = DB["essays"].get(ref_id)
        if not essay:
            return
        essay["audio_feedback"] = voice_id
        await sync_db_to_channel(context.bot)
        await context.bot.send_voice(
            chat_id=essay["student_id"],
            voice=voice_id,
            caption=f"Essay #{ref_id} audio tahlili\nMavzu: {essay['topic']}"[:1024],
        )
        await reply_target.reply_text(f"Essay #{ref_id} audio feedback yuborildi.")
        return

    sess = DB["sessions"].get(ref_id)
    if not sess:
        return
    item = DB["tests"][sess["test_id"]][q_num - 1]
    sess.setdefault("audio_feedbacks", {})[str(q_num)] = voice_id
    await sync_db_to_channel(context.bot)
    await context.bot.send_voice(
        chat_id=sess["student_id"],
        voice=voice_id,
        caption=(
            f"{sess['test_id']} Q{q_num}/8 ({item['part']}) audio tahlili\n"
            f"Savol: {item['title']}"
        )[:1024],
    )
    await reply_target.reply_text(f"Audio feedback yuborildi (#{ref_id}, Q{q_num}/8).")


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update)
    query = update.callback_query
    await query.answer()
    data = query.data or ""

    if data == "adm:back_menu":
        await query.message.reply_text("O'qituvchi menyusi:", reply_markup=teacher_menu_keyboard())
        return

    if data == "adm:broadcast":
        context.user_data["admin_mode"] = "broadcast"
        await query.message.reply_text(
            f"A'zolarga yuboriladigan e'lon matnini yozing (jami: {len(DB['users'])} ta a'zo)."
        )
        return

    if data == "adm:photo_menu":
        rows = [[InlineKeyboardButton("Yangi test (rasm + caption)", callback_data="adm:new_test")]]
        for tid in sorted(DB["tests"].keys()):
            rows.append([InlineKeyboardButton(f"{tid} ga rasm", callback_data=f"pick_img:{tid}")])
        rows.append([InlineKeyboardButton("Orqaga", callback_data="adm:back_menu")])
        await query.message.reply_text("Speaking test rasmini tanlang:", reply_markup=InlineKeyboardMarkup(rows))
        return

    if data == "adm:new_test":
        context.user_data["admin_mode"] = "new_test"
        context.user_data.pop("attach_test_id", None)
        await query.message.reply_text("Yangi test rasmini yuboring va caption'ga nom yozing (masalan: TEST 21).")
        return

    if data.startswith("pick_img:"):
        tid = data.split(":", 1)[1]
        context.user_data["admin_mode"] = "attach_img"
        context.user_data["attach_test_id"] = tid
        await query.message.reply_text(f"{tid} uchun rasm yuboring (Q4, Q7, Q8 da chiqadi).")
        return

    if data == "adm:essay_menu":
        await query.message.reply_text("Writing / Insho boshqaruvi:", reply_markup=essay_admin_keyboard())
        return

    if data == "adm:essay_topic":
        context.user_data["admin_mode"] = "essay_topic"
        await query.message.reply_text(
            "Yangi insho mavzusini yozing.\nFormat: Mavzu nomi | Batafsil topshiriq"
        )
        return

    if data == "adm:del_topics":
        topics = DB["essay_topics"]
        if not topics:
            await query.message.reply_text("O'chirish uchun insho mavzulari yo'q.", reply_markup=essay_admin_keyboard())
            return
        rows = [
            [InlineKeyboardButton(f"O'chirish: {t['title'][:32]}", callback_data=f"del_topic:{t['id']}")]
            for t in reversed(topics)
        ]
        rows.append([InlineKeyboardButton("Orqaga", callback_data="adm:essay_menu")])
        await query.message.reply_text("Qaysi insho mavzusini o'chirasiz?", reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith("del_topic:"):
        tid = data.split(":", 1)[1]
        before = len(DB["essay_topics"])
        DB["essay_topics"] = [t for t in DB["essay_topics"] if t["id"] != tid]
        if len(DB["essay_topics"]) != before:
            await sync_db_to_channel(context.bot)
            await query.message.reply_text("Insho mavzusi o'chirildi.", reply_markup=essay_admin_keyboard())
        else:
            await query.message.reply_text("Mavzu topilmadi.", reply_markup=essay_admin_keyboard())
        return

    if data == "adm:submissions":
        sp_count = sum(1 for s in DB["sessions"].values() if (s.get("answers") or {}))
        es_count = len(DB["essays"])
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"Speaking javoblar ({sp_count})", callback_data="sub_sp")],
            [InlineKeyboardButton(f"Insholar ({es_count})", callback_data="sub_es")],
            [InlineKeyboardButton("Orqaga", callback_data="adm:back_menu")],
        ])
        await query.message.reply_text("Kelgan javoblar bo'limini tanlang:", reply_markup=kb)
        return

    if data == "sub_sp":
        by_student: dict[str, tuple[str, dict]] = {}
        for sid, s in DB["sessions"].items():
            if not (s.get("answers") or {}):
                continue
            by_student[str(s["student_id"])] = (sid, s)
        if not by_student:
            await query.message.reply_text("Hali Speaking audio javoblar yo'q.")
            return
        rows = []
        for _, (sid, s) in list(by_student.items())[-15:]:
            ans_cnt = len(s.get("answers") or {})
            fb_cnt = len(s.get("feedbacks") or {})
            label = f"{s['student_name']} - {s['test_id']} ({ans_cnt}/8, FB:{fb_cnt})"
            rows.append([InlineKeyboardButton(label[:60], callback_data=f"stu_sp:{sid}")])
        rows.append([InlineKeyboardButton("Orqaga", callback_data="adm:submissions")])
        await query.message.reply_text("Speaking javob yuborgan o'quvchilar:", reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith("stu_sp:"):
        sid = data.split(":", 1)[1]
        s = DB["sessions"].get(sid)
        if not s:
            await query.message.reply_text("Sessiya topilmadi.")
            return
        ans_map = s.get("answers") or {}
        if not ans_map:
            await query.message.reply_text("Bu o'quvchida audio javob yo'q.")
            return
        await query.message.reply_text(f"{s['student_name']} - {s['test_id']} (#{sid}):")
        for q_str in sorted(ans_map.keys(), key=int):
            q_num = int(q_str)
            voice_id = ans_map[q_str].get("voice_file_id")
            items = DB["tests"].get(s["test_id"], [])
            q_title = items[q_num - 1]["title"] if 0 < q_num <= len(items) else f"Question {q_num}"
            old_fb = (s.get("feedbacks") or {}).get(q_str)
            fb_line = f"\nBaho/FB: {old_fb}" if old_fb else ""
            caption = f"{s['student_name']} | {s['test_id']} Q{q_num}/8\nSavol: {q_title}{fb_line}"
            if voice_id:
                await context.bot.send_voice(
                    chat_id=query.message.chat_id,
                    voice=voice_id,
                    caption=caption[:1024],
                    reply_markup=speaking_feedback_keyboard(sid, q_num),
                )
        return

    if data == "sub_es":
        if not DB["essays"]:
            await query.message.reply_text("Hali insho javoblari yo'q.")
            return
        rows = []
        for eid, e in list(DB["essays"].items())[-15:]:
            uid_str = str(e["student_id"])
            uname = e.get("student_name") or DB["users"].get(uid_str, {}).get("name") or f"ID {uid_str}"
            status = "OK" if e.get("feedback") else "NEW"
            rows.append([InlineKeyboardButton(f"[{status}] {uname} - #{eid}"[:60], callback_data=f"stu_es:{eid}")])
        rows.append([InlineKeyboardButton("Orqaga", callback_data="adm:submissions")])
        await query.message.reply_text("Insho topshirgan o'quvchilar:", reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith("stu_es:"):
        eid = data.split(":", 1)[1]
        e = DB["essays"].get(eid)
        if not e:
            await query.message.reply_text("Insho topilmadi.")
            return
        uid_str = str(e["student_id"])
        uname = e.get("student_name") or DB["users"].get(uid_str, {}).get("name") or f"ID {uid_str}"
        fb_line = f"\nBaho/FB: {e['feedback']}" if e.get("feedback") else ""
        caption = f"{uname} | Essay #{eid}\nMavzu: {e['topic']}{fb_line}"
        photo_id = e.get("photo_file_id")
        if photo_id:
            await context.bot.send_photo(
                chat_id=query.message.chat_id,
                photo=photo_id,
                caption=caption[:1024],
                reply_markup=essay_feedback_keyboard(eid),
            )
        else:
            await query.message.reply_text(caption, reply_markup=essay_feedback_keyboard(eid))
        return

    if data == "adm:list_tests":
        if not DB["tests"]:
            await query.message.reply_text("Testlar yo'q", reply_markup=teacher_menu_keyboard())
            return
        rows = []
        for tid in sorted(DB["tests"].keys()):
            img_mark = "rasm bor" if tid in DB["test_images"] else "rasm yoq"
            rows.append([
                InlineKeyboardButton(f"{tid} ({img_mark})", callback_data=f"pick_img:{tid}"),
                InlineKeyboardButton("O'chirish", callback_data=f"del_test:{tid}"),
            ])
        rows.append([InlineKeyboardButton("Orqaga", callback_data="adm:back_menu")])
        await query.message.reply_text("Testlar ro'yxati (o'chirish uchun tugmani bosing):", reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith("del_test:"):
        tid = data.split(":", 1)[1]
        if tid not in DB["tests"]:
            await query.message.reply_text("Test topilmadi.")
            return
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(f"Ha, {tid} ni o'chir", callback_data=f"conf_del_test:{tid}"),
                InlineKeyboardButton("Bekor qilish", callback_data="adm:list_tests"),
            ]
        ])
        await query.message.reply_text(f"{tid} testini o'chirishni tasdiqlaysizmi?", reply_markup=kb)
        return

    if data.startswith("conf_del_test:"):
        tid = data.split(":", 1)[1]
        DB["tests"].pop(tid, None)
        DB["test_images"].pop(tid, None)
        prefix = f"{tid}_"
        for k in [k for k in DB["voice_cache"] if k.startswith(prefix)]:
            DB["voice_cache"].pop(k, None)
        await sync_db_to_channel(context.bot)
        await query.message.reply_text(f"{tid} o'chirildi.", reply_markup=teacher_menu_keyboard())
        return

    if data == "adm:stats":
        pending_essays = sum(1 for e in DB["essays"].values() if not e.get("feedback"))
        await query.message.reply_text(
            f"Statistika:\n"
            f"- A'zolar: {len(DB['users'])}\n"
            f"- Testlar: {len(DB['tests'])}\n"
            f"- Insho mavzulari: {len(DB['essay_topics'])}\n"
            f"- Speaking sessiyalar: {len(DB['sessions'])}\n"
            f"- Esselar: {len(DB['essays'])} (tekshirilmagan: {pending_essays})"
        )
        return

    if data.startswith("pick_topic:"):
        tid = data.split(":", 1)[1]
        if tid == "FREE":
            topic_title = "Writing / Essay"
        else:
            found = next((t for t in DB["essay_topics"] if t["id"] == tid), None)
            topic_title = found["title"] if found else "Writing / Essay"
        context.user_data["selected_essay_topic"] = topic_title
        context.user_data["awaiting_essay"] = True
        await query.message.reply_text(f"Mavzu: {topic_title}\nEndi insho rasmini yuboring.")
        return

    if data.startswith("qfb:"):
        _, kind, ref_id, rest = data.split(":", 3)
        if kind == "sp":
            q_str, score = rest.split(":", 1)
            await deliver_feedback(context, "speaking", ref_id, int(q_str), score, query.message)
        else:
            await deliver_feedback(context, "essay", ref_id, 0, rest, query.message)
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

    if data.startswith("afb_sp:"):
        _, sid, q_str = data.split(":", 2)
        context.user_data["pending_audio_fb"] = ("speaking", sid, int(q_str))
        await query.message.reply_text(
            f"#{sid} Q{q_str}/8 uchun mikrofon bosib audio feedback yuboring:",
            reply_markup=ForceReply(selective=True),
        )
        return

    if data.startswith("afb_es:"):
        _, eid = data.split(":", 1)
        context.user_data["pending_audio_fb"] = ("essay", eid, 0)
        await query.message.reply_text(
            f"Essay #{eid} uchun mikrofon bosib audio feedback yuboring:",
            reply_markup=ForceReply(selective=True),
        )
        return

    if data.startswith("retry:"):
        _, kind, ref_id = data.split(":", 2)
        if kind == "es":
            essay = DB["essays"].get(ref_id)
            if essay:
                await context.bot.send_message(essay["student_id"], f"Essay #{ref_id} ni qayta yuboring.")
                await query.message.reply_text("O'quvchiga qayta topshirish xabari yuborildi.")
        else:
            sess = DB["sessions"].get(ref_id)
            if sess:
                await context.bot.send_message(sess["student_id"], f"Speaking #{ref_id} javobini qayta yuboring.")
                await query.message.reply_text("O'quvchiga qayta topshirish xabari yuborildi.")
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
            "audio_feedbacks": {},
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
            await query.message.reply_text("Bu savol allaqachon o'tib ketgan.")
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
    register_user(update)
    tg_obj = update.message.photo[-1] if update.message.photo else update.message.document
    if not tg_obj:
        return
    photo_file_id = update.message.photo[-1].file_id if update.message.photo else None
    raw = bytes(await (await tg_obj.get_file()).download_as_bytearray())

    if not photo_file_id and STORAGE_CHANNEL_ID:
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                p = Path(tmpdir) / "test.jpg"
                p.write_bytes(raw)
                with open(p, "rb") as f:
                    sent = await context.bot.send_photo(
                        chat_id=STORAGE_CHANNEL_ID,
                        photo=f,
                        disable_notification=True,
                    )
                    photo_file_id = sent.photo[-1].file_id
        except Exception as exc:
            logger.warning("Channel photo upload skipped: %s", exc)

    mode = context.user_data.get("admin_mode")
    if mode == "attach_img" and context.user_data.get("attach_test_id"):
        tid = context.user_data.pop("attach_test_id")
        context.user_data.pop("admin_mode", None)
        if photo_file_id:
            DB["test_images"][tid] = photo_file_id
            await sync_db_to_channel(context.bot)
        await update.message.reply_text(
            f"{tid} ga rasm biriktirildi (Q4, Q7, Q8 da chiqadi).",
            reply_markup=teacher_menu_keyboard(),
        )
        return

    caption = (update.message.caption or "").strip()
    if not caption:
        await update.message.reply_text(
            "Caption'ga test nomini yozing (masalan: TEST 21) yoki menyudan testni tanlang.",
            reply_markup=teacher_menu_keyboard(),
        )
        return

    test_id = normalize_test_id(caption)
    await update.message.reply_text(f"{test_id} o'qilyapti...")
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
    await sync_db_to_channel(context.bot)
    preview = "\n".join(f"{x['q_num']}. {x['title']} ({x['speak_sec']}s)" for x in items)
    await update.message.reply_text(f"{test_id} saqlandi.\n\n{preview}", reply_markup=teacher_menu_keyboard())


async def student_photo_essay_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update)
    if not ADMIN_CHAT_ID:
        await update.message.reply_text("Admin ID sozlanmagan.")
        return
    user = update.effective_user
    tg_obj = update.message.photo[-1] if update.message.photo else update.message.document
    if not tg_obj:
        return
    topic = (update.message.caption or context.user_data.get("selected_essay_topic") or "Writing / Essay").strip()
    eid = uuid.uuid4().hex[:6].upper()
    try:
        admin_msg = await context.bot.send_photo(
            chat_id=ADMIN_CHAT_ID,
            photo=tg_obj.file_id,
            caption=f"ESSAY #{eid} | {user.full_name or user.id}\nMavzu: {topic}",
            reply_markup=essay_feedback_keyboard(eid),
        )
    except Exception as exc:
        logger.exception("Essay forward failed")
        await update.message.reply_text(f"Ustozga yuborishda xato: {type(exc).__name__}")
        return

    DB["essays"][eid] = {
        "student_id": user.id,
        "student_name": user.full_name or str(user.id),
        "photo_file_id": tg_obj.file_id,
        "topic": topic,
        "admin_msg_id": admin_msg.message_id,
        "feedback": None,
        "audio_feedback": None,
    }
    REPLY_MAP[admin_msg.message_id] = ("essay", eid, 0)
    context.user_data["awaiting_essay"] = False
    await sync_db_to_channel(context.bot)
    await update.message.reply_text(f"Insho (#{eid}) qabul qilindi.")


async def handle_student_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update)
    sid = context.user_data.get("active_session")
    sess = DB["sessions"].get(sid) if sid else None
    if not sess or sess["status"] != "running":
        await update.message.reply_text("Avval /tests orqali testni tanlang.")
        return
    if not ADMIN_CHAT_ID:
        await update.message.reply_text("Admin ID sozlanmagan.")
        return

    voice_obj = update.message.voice or update.message.audio
    if not voice_obj:
        return

    q_num = sess["current_q"]
    item = DB["tests"][sess["test_id"]][q_num - 1]
    voice_id = voice_obj.file_id
    kb = speaking_feedback_keyboard(sid, q_num)

    try:
        admin_msg = await context.bot.send_voice(
            chat_id=ADMIN_CHAT_ID,
            voice=voice_id,
            caption=(
                f"#{sid} | {sess['student_name']} | {sess['test_id']} Q{q_num}/8 ({item['part']})\n"
                f"Savol: {item['title']}"
            ),
            reply_markup=kb,
        )
    except Exception as exc:
        logger.exception("Voice forward failed")
        await update.message.reply_text(f"Ustozga yuborishda xato: {type(exc).__name__}")
        return

    sess["answers"][str(q_num)] = {"voice_file_id": voice_id, "admin_msg_id": admin_msg.message_id}
    REPLY_MAP[admin_msg.message_id] = ("speaking", sid, q_num)
    await sync_db_to_channel(context.bot)
    await update.message.reply_text(f"Q{q_num}/8 javob qabul qilindi.")


async def handle_admin_voice_feedback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update)
    if not is_admin(update):
        return
    voice_obj = update.message.voice or update.message.audio
    if not voice_obj:
        return

    pending = context.user_data.pop("pending_audio_fb", None)
    if pending:
        kind, ref_id, q_num = pending
        await deliver_audio_feedback(context, kind, ref_id, q_num, voice_obj.file_id, update.message)
        return

    if update.message.reply_to_message:
        target = REPLY_MAP.get(update.message.reply_to_message.message_id)
        if target:
            kind, ref_id, q_num = target
            await deliver_audio_feedback(context, kind, ref_id, q_num, voice_obj.file_id, update.message)


async def handle_admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    register_user(update)
    if not is_admin(update):
        return
    text = (update.message.text or "").strip()
    if not text:
        return

    mode = context.user_data.get("admin_mode")
    if mode == "broadcast":
        context.user_data.pop("admin_mode", None)
        sent_ok = 0
        for uid_str in list(DB["users"].keys()):
            try:
                await context.bot.send_message(int(uid_str), f"E'lon:\n\n{text}")
                sent_ok += 1
                await asyncio.sleep(0.05)
            except Exception:
                pass
        await update.message.reply_text(f"E'lon {sent_ok} ta a'zoga yuborildi.", reply_markup=teacher_menu_keyboard())
        return

    if mode == "essay_topic":
        context.user_data.pop("admin_mode", None)
        parts = [p.strip() for p in text.split("|", 1)]
        title = parts[0]
        prompt = parts[1] if len(parts) > 1 else parts[0]
        tid = uuid.uuid4().hex[:6].upper()
        DB["essay_topics"].append({"id": tid, "title": title, "prompt": prompt})
        await sync_db_to_channel(context.bot)
        sent_ok = 0
        for uid_str in list(DB["users"].keys()):
            if int(uid_str) == ADMIN_CHAT_ID:
                continue
            try:
                await context.bot.send_message(
                    int(uid_str),
                    f"Yangi insho mavzusi:\n{title}\n\n{prompt}\n\nTopshirish uchun /essay bosing.",
                )
                sent_ok += 1
                await asyncio.sleep(0.05)
            except Exception:
                pass
        await update.message.reply_text(
            f"Mavzu saqlandi va {sent_ok} ta o'quvchiga yuborildi.",
            reply_markup=teacher_menu_keyboard(),
        )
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


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled exception", exc_info=context.error)


async def post_init(app: Application) -> None:
    await restore_db_from_channel(app.bot)
    try:
        await app.bot.set_my_commands([
            BotCommand("start", "Bosh menyu"),
            BotCommand("tests", "Speaking testlar"),
            BotCommand("essay", "Insho topshirish"),
            BotCommand("admin", "O'qituvchi paneli"),
        ])
        await app.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception as exc:
        logger.warning("Menu button setup skipped: %s", exc)


def main() -> None:
    threading.Thread(target=start_health_server, daemon=True).start()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    photo_or_doc_img = filters.PHOTO | filters.Document.IMAGE
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("tests", tests_cmd))
    app.add_handler(CommandHandler("essay", essay_cmd))
    app.add_handler(CallbackQueryHandler(on_callback))

    app.add_handler(MessageHandler(filters.Chat(ADMIN_CHAT_ID) & photo_or_doc_img, admin_photo_handler))
    app.add_handler(MessageHandler(filters.Chat(ADMIN_CHAT_ID) & (filters.VOICE | filters.AUDIO), handle_admin_voice_feedback))
    app.add_handler(MessageHandler(photo_or_doc_img & ~filters.Chat(ADMIN_CHAT_ID), student_photo_essay_handler))
    app.add_handler(MessageHandler((filters.VOICE | filters.AUDIO) & ~filters.Chat(ADMIN_CHAT_ID), handle_student_voice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_admin_text))
    app.add_error_handler(error_handler)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
a
