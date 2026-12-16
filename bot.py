
import os
import asyncio
import logging
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from dotenv import load_dotenv
from telegram import Update
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
COOKIEFILE = os.getenv("COOKIEFILE", "").strip()
MAX_FILE_SIZE = 49 * 1024 * 1024
MAX_MESSAGE_LINKS = 5
HISTORY_DB = Path(__file__).with_name("bot_history.sqlite3")

SUPPORTED_DOMAINS = (
    "instagram.com",
    "www.instagram.com",
    "m.instagram.com",
    "tiktok.com",
    "www.tiktok.com",
    "m.tiktok.com",
    "vm.tiktok.com",
    "vt.tiktok.com",
)

MEDIA_EXTENSIONS = {
    ".mp4", ".mkv", ".webm", ".mov",
    ".jpg", ".jpeg", ".png", ".webp",
    ".mp3", ".m4a"
}

logger = logging.getLogger("media_downloader_bot")

QUALITY_FORMATS = {
    "360": "bv*[height<=360]+ba/b[height<=360]/b",
    "720": "bv*[height<=720]+ba/b[height<=720]/b",
    "1080": "bv*[height<=1080]+ba/b[height<=1080]/b",
    "best": "bv*+ba/b",
}

MESSAGES = {
    "en": {
        "choose_quality": "Choose download quality:",
        "quality_set": "Quality set to {quality}.",
        "choose_language": "Choose language:",
        "private": "This post is private or restricted.",
        "deleted": "This post was deleted or is no longer available.",
        "unsupported": "This post is unsupported or unavailable.",
        "failed": "Download failed. Please try again later.",
        "processing": "Processing your media...",
        "completed": "Download completed!",
        "too_large": "File too large to send:",
        "no_history": "No download history yet.",
        "history_title": "Recent downloads:",
    },
    "ta": {
        "choose_quality": "பதிவிறக்க தரத்தை தேர்வு செய்யவும்:",
        "quality_set": "தரம் {quality} ஆக அமைக்கப்பட்டது.",
        "choose_language": "மொழியை தேர்வு செய்யவும்:",
        "private": "இந்த பதிவு தனிப்பட்டதாக உள்ளது அல்லது அணுகல் முடியாது.",
        "deleted": "இந்த பதிவு நீக்கப்பட்டது அல்லது இனி கிடைக்காது.",
        "unsupported": "இந்த பதிவின் வடிவம் ஆதரிக்கப்படவில்லை அல்லது கிடைக்கவில்லை.",
        "failed": "பதிவிறக்கம் தோல்வியடைந்தது. பிறகு முயற்சிக்கவும்.",
        "processing": "மீடியாவை செயலாக்குகிறோம்...",
        "completed": "பதிவிறக்கம் முடிந்தது!",
        "too_large": "அனுப்ப முடியாத அளவிற்கு பெரிய கோப்பு:",
        "no_history": "இன்னும் பதிவிறக்க வரலாறு இல்லை.",
        "history_title": "சமீபத்திய பதிவிறக்கங்கள்:",
    },
}


def init_database():
    with sqlite3.connect(HISTORY_DB) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS preferences (
                user_id INTEGER PRIMARY KEY,
                language TEXT NOT NULL DEFAULT 'en',
                quality TEXT NOT NULL DEFAULT 'best'
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS download_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                url TEXT NOT NULL,
                platform TEXT NOT NULL,
                status TEXT NOT NULL,
                file_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )


def get_preferences(user_id: int):
    with sqlite3.connect(HISTORY_DB) as connection:
        row = connection.execute(
            "SELECT language, quality FROM preferences WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return {"language": row[0], "quality": row[1]} if row else {"language": "en", "quality": "best"}


def set_preference(user_id: int, name: str, value: str):
    preferences = get_preferences(user_id)
    preferences[name] = value
    with sqlite3.connect(HISTORY_DB) as connection:
        connection.execute(
            """
            INSERT INTO preferences (user_id, language, quality)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                language = excluded.language,
                quality = excluded.quality
            """,
            (
                user_id,
                preferences["language"],
                preferences["quality"],
            ),
        )


def add_history(user_id: int, url: str, status: str, file_count: int = 0):
    platform = "Instagram" if "instagram.com" in url else "TikTok"
    with sqlite3.connect(HISTORY_DB) as connection:
        connection.execute(
            """
            INSERT INTO download_history (user_id, url, platform, status, file_count)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, url, platform, status, file_count),
        )


def get_history(user_id: int, limit: int = 10):
    with sqlite3.connect(HISTORY_DB) as connection:
        return connection.execute(
            """
            SELECT platform, status, file_count, created_at
            FROM download_history
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()


def is_supported_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False
        domain = (parsed.hostname or "").lower()
        # Allow valid platform subdomains but never lookalike domains.
        return any(domain == item or domain.endswith(f".{item}") for item in (
            "instagram.com", "tiktok.com"
        ))
    except Exception:
        return False


def extract_supported_urls(text: str):
    candidates = re.findall(r"https?://[^\s]+", text)
    urls = []
    for candidate in candidates:
        candidate = candidate.rstrip(".,)!]}>")
        if is_supported_url(candidate) and candidate not in urls:
            urls.append(candidate)
    return urls[:MAX_MESSAGE_LINKS]


def download_media(url: str, folder: str, quality: str = "best", progress: dict | None = None):
    options = {
        "outtmpl": str(Path(folder) / "%(title).80s_%(autonumber)s.%(ext)s"),
        "format": QUALITY_FORMATS.get(quality, QUALITY_FORMATS["best"]),
        "merge_output_format": "mp4",
        "max_filesize": MAX_FILE_SIZE,
        # Instagram carousels are returned by yt-dlp as playlists.
        "noplaylist": False,
        "playlistend": 20,
        "ignoreerrors": False,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        "restrictfilenames": True,
        "writesubtitles": False,
        "writethumbnail": False,
        "writeinfojson": False,
    }

    # Optional Netscape-format cookies for platforms that require login.
    if COOKIEFILE:
        cookie_path = Path(COOKIEFILE).expanduser()
        if cookie_path.is_file():
            options["cookiefile"] = str(cookie_path)
        else:
            logger.warning("COOKIEFILE does not exist: %s", cookie_path)

    if progress is not None:
        def progress_hook(status):
            if status.get("status") == "downloading":
                downloaded = status.get("downloaded_bytes", 0)
                total = status.get("total_bytes") or status.get("total_bytes_estimate") or 0
                progress["percent"] = round(downloaded * 100 / total, 1) if total else 0
                progress["active"] = True
            elif status.get("status") == "finished":
                progress["percent"] = 100
                progress["active"] = False

        options["progress_hooks"] = [progress_hook]

    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)

    if info is None:
        return []

    files = [
        file for file in Path(folder).iterdir()
        if file.is_file()
        and file.suffix.lower() in MEDIA_EXTENSIONS
        and not file.name.endswith((".part", ".ytdl"))
    ]

    return sorted(files, key=lambda file: file.name)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    language = get_preferences(update.effective_user.id)["language"]
    welcome = (
        "👋 Welcome to Media Downloader!\n\n"
        "Download public media from:\n\n"
        "📸 Instagram\n"
        "🎵 TikTok\n\n"
        "Simply send one or more Instagram or TikTok links.\n\n"
        "Use /quality to select quality.\n"
        "Use /language to select Tamil or English.\n"
        "Use /help for usage details.\n"
        "⚡ Easy • Fast • Free"
    )
    if language == "ta":
        welcome = (
            "👋 Media Downloader-க்கு வரவேற்கிறோம்!\n\n"
            "📸 Instagram மற்றும் 🎵 TikTok பதிவுகளை அனுப்புங்கள்.\n"
            "/quality தரத்தை தேர்வு செய்யும்.\n"
            "/language மொழியை தேர்வு செய்யும்.\n"
            "/help பயன்பாட்டு விவரம் பெறும்."
        )

    await update.effective_message.reply_text(welcome)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "Send a public Instagram or TikTok URL to download it.\n\n"
        "• Instagram posts, reels, and TikTok videos are supported\n"
        "• Private and restricted posts may not download\n"
        "• Send up to 5 links in one message\n"
        "• Telegram limits each uploaded file to 49 MB\n"
        "• Use /quality to change quality\n"
        "• Use /language for Tamil or English\n"
        "• Use /history to view recent downloads"
    )


async def quality_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [
            InlineKeyboardButton("360p", callback_data="quality:360"),
            InlineKeyboardButton("720p", callback_data="quality:720"),
        ],
        [
            InlineKeyboardButton("1080p", callback_data="quality:1080"),
            InlineKeyboardButton("Best Available", callback_data="quality:best"),
        ],
    ]
    language = get_preferences(update.effective_user.id)["language"]
    await update.effective_message.reply_text(
        MESSAGES[language]["choose_quality"],
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def language_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [
            InlineKeyboardButton("English", callback_data="language:en"),
            InlineKeyboardButton("தமிழ்", callback_data="language:ta"),
        ]
    ]
    language = get_preferences(update.effective_user.id)["language"]
    await update.effective_message.reply_text(
        MESSAGES[language]["choose_language"],
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    language = get_preferences(update.effective_user.id)["language"]
    rows = get_history(update.effective_user.id)
    if not rows:
        await update.effective_message.reply_text(MESSAGES[language]["no_history"])
        return

    lines = [MESSAGES[language]["history_title"]]
    for platform, status, file_count, created_at in rows:
        lines.append(f"• {platform} | {status} | {file_count} file(s) | {created_at}")
    await update.effective_message.reply_text("\n".join(lines))


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id
    action, value = query.data.split(":", 1)

    if action == "quality":
        set_preference(user_id, "quality", value)
        language = get_preferences(user_id)["language"]
        label = "Best Available" if value == "best" else f"{value}p"
        await query.edit_message_text(
            MESSAGES[language]["quality_set"].format(quality=label)
        )
    elif action == "language":
        set_preference(user_id, "language", value)
        await query.edit_message_text(
            "Language set to English." if value == "en" else "மொழி தமிழாக அமைக்கப்பட்டது."
        )


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.effective_message.text or ""
    urls = extract_supported_urls(text)
    user_id = update.effective_user.id
    preferences = get_preferences(user_id)
    language = preferences["language"]
    quality = preferences["quality"]

    if not urls:
        await update.effective_message.reply_text(
            "❌ Unsupported link!\n"
            "Please send an Instagram or TikTok URL."
        )
        return

    for url in urls:
        status = await update.effective_message.reply_text(
            f"⏳ {MESSAGES[language]['processing']}\nPlease wait."
        )
        folder = tempfile.mkdtemp(prefix="media_bot_")
        progress = {"percent": 0, "active": True}

        try:
            download_task = asyncio.create_task(
                asyncio.to_thread(download_media, url, folder, quality, progress)
            )
            last_percent = -1
            while not download_task.done():
                percent = progress["percent"]
                if percent != last_percent:
                    await status.edit_text(
                        f"⏳ {MESSAGES[language]['processing']} {percent}%"
                    )
                    last_percent = percent
                await asyncio.sleep(1)

            files = await download_task

            if not files:
                add_history(user_id, url, "unavailable", 0)
                await status.edit_text(
                    "❌ Unable to download this media.\n"
                    "The post may be private, unavailable, or unsupported."
                )
                continue

            sent_count = 0
            await status.edit_text(
                f"✅ {MESSAGES[language]['completed']} Found {len(files)} media file(s)."
            )

            for file in files:
                if file.stat().st_size > MAX_FILE_SIZE:
                    await update.effective_message.reply_text(
                        f"⚠️ {MESSAGES[language]['too_large']} {file.name}"
                    )
                    continue

                try:
                    with file.open("rb") as media:
                        suffix = file.suffix.lower()
                        if suffix in {".mp4", ".mkv", ".webm", ".mov"}:
                            await update.effective_message.reply_video(
                                video=media,
                                caption="✅ Downloaded successfully!"
                            )
                        elif suffix in {".jpg", ".jpeg", ".png", ".webp"}:
                            await update.effective_message.reply_photo(
                                photo=media,
                                caption="📸 Downloaded media"
                            )
                        else:
                            await update.effective_message.reply_document(
                                document=media,
                                caption="🎵 Downloaded media"
                            )
                    sent_count += 1
                except (BadRequest, NetworkError, TelegramError) as send_error:
                    logger.warning("Could not send %s: %s", file.name, send_error)
                    await update.effective_message.reply_text(
                        f"⚠️ Could not send {file.name}. "
                        "Telegram may not support this file format."
                    )

            add_history(
                user_id,
                url,
                "success" if sent_count else "downloaded_not_sent",
                sent_count,
            )

        except Exception as error:
            logger.exception("Download failed for %s", url)
            error_text = str(error).lower()
            if any(word in error_text for word in ("private", "login", "sign in")):
                message = MESSAGES[language]["private"]
                add_history(user_id, url, "private", 0)
            elif any(word in error_text for word in ("deleted", "not available", "removed")):
                message = MESSAGES[language]["deleted"]
                add_history(user_id, url, "deleted", 0)
            elif any(word in error_text for word in ("unsupported", "unavailable", "no video formats")):
                message = MESSAGES[language]["unsupported"]
                add_history(user_id, url, "unsupported", 0)
            else:
                message = MESSAGES[language]["failed"]
                add_history(user_id, url, "failed", 0)
            await status.edit_text(
                f"❌ {message}"
            )

        finally:
            shutil.rmtree(folder, ignore_errors=True)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Unhandled bot error", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        await update.effective_message.reply_text(
            "❌ Something went wrong. Please try again."
        )


def main():
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN is missing from .env")

    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        level=logging.INFO,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.INFO)
    init_database()

    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("quality", quality_command))
    app.add_handler(CommandHandler("language", language_command))
    app.add_handler(CommandHandler("history", history_command))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            handle_link
        )
    )
    app.add_error_handler(error_handler)

    logger.info("Media Downloader Bot is running")
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
