import logging
import os
from pathlib import Path

from telegram import Update
from telegram.ext import ApplicationBuilder, ContextTypes, MessageHandler, filters

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)


def load_env():
    env_file = Path(__file__).resolve().parent / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


async def show_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        f"How to get your Telegram ID\n\nYour ID is: <code>{update.effective_user.id}</code>",
        parse_mode="HTML",
    )


def main():
    load_env()
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise SystemExit(f"BOT_TOKEN is missing. Put it in {Path(__file__).resolve().parent / '.env'}")
    app = ApplicationBuilder().token(token).build()
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE, show_id))
    app.run_polling()


if __name__ == "__main__":
    main()
