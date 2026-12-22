import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer


class HealthHandler(BaseHTTPRequestHandler):

  def do_GET(self):
    self.send_response(200)
    self.end_headers()
    self.wfile.write(b"Bot is running")


def start_health_server():
  port = int(os.environ.get("PORT", 10000))
  server = HTTPServer(("0.0.0.0", port), HealthHandler)
  server.serve_forever()
import os
import logging
import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
ADMIN_ID = int(os.getenv("ADMIN_IDS", "0").split(",")[0])

logging.basicConfig(level=logging.INFO)

QUESTIONS = [
    "What do you usually do in your free time? Why?",
    "Do you prefer studying alone or with friends?",
    "Describe a place you like to visit. You should say: where it is, how often you go, what you do there, and explain why you like it.",
    "Why do people like travelling to new places?",
]

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Assalomu alaykum!\n\nIsm va familyangizni kiriting:")
    context.user_data["step"] = "name"

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("step") == "name":
        name = update.message.text.strip()
        context.user_data["name"] = name
        context.user_data["step"] = "q0"
        await update.message.reply_text(f"Rahmat, {name}! Savollar boshlandi.")
        await send_question(update, context, 0)
    else:
        await update.message.reply_text("Iltimos, ovozli xabar yuboring yoki /start bosing.")

async def send_question(update: Update, context: ContextTypes.DEFAULT_TYPE, idx: int):
    q = QUESTIONS[idx]
    await update.message.reply_text(
        f"🎯 Savol {idx+1}/{len(QUESTIONS)}:\n\n{q}\n\n🎤 Ovozli xabar yuboring:"
    )

async def transcribe_voice(file_path: str) -> str:
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            with open(file_path, "rb") as f:
                files = {"file": ("voice.ogg", f, "audio/ogg")}
                data = {"model": "whisper-large-v3", "language": "en"}
                headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}
                r = await client.post(
                    "https://api.groq.com/openai/v1/audio/transcriptions",
                    files=files, data=data, headers=headers
                )
        if r.status_code != 200:
            logging.error(f"Groq xatosi: {r.status_code} {r.text[:200]}")
            return "(Transkripsiya qilinmadi)"
        return r.json().get("text", "").strip() or "(Bo'sh ovoz)"
    except Exception as e:
        logging.error(f"STT xatosi: {e}")
        return f"(Xatolik: {e})"

async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if "name" not in context.user_data:
        await update.message.reply_text("Avval /start bosing va ismingizni kiriting.")
        return

    name = context.user_data.get("name", "Noma'lum")
    step = context.user_data.get("step", "q0")
    idx = int(step.replace("q", "")) if step.startswith("q") else 0
    q = QUESTIONS[idx] if idx < len(QUESTIONS) else "Savol"

    await update.message.reply_text("⏳ Ovoz matnga aylantirilmoqda...")

    voice = update.message.voice or update.message.audio
    tg_file = await voice.get_file()
    audio_path = f"/tmp/{update.effective_user.id}_{idx}.ogg"
    await tg_file.download_to_drive(audio_path)

    transcript = await transcribe_voice(audio_path)

    try:
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=(f"📋 YANGI JAVOB\n\n"
                  f"👤 O'quvchi: {name}\n"
                  f"❓ Savol {idx+1}: {q}\n\n"
                  f"📝 Aytgan matni:\n{transcript}")
        )
    except Exception as e:
        logging.error(f"Admin ga yuborishda xato: {e}")

    await update.message.reply_text("✅ Javobingiz qabul qilindi. Rahmat!")

    idx += 1
    if idx < len(QUESTIONS):
        context.user_data["step"] = f"q{idx}"
        await send_question(update, context, idx)
    else:
        context.user_data["step"] = "done"
        await update.message.reply_text("🎉 Barcha savollarga javob berdingiz! Natijani o'qituvchingiz tez orada aytadi.")

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Bekor qilindi. /start bosing.")

def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.run_polling()

if __name__ == "__main__":
    main()
