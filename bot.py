
import os
import asyncio
import logging
import re
import shutil
import sqlite3
import tempfile
import time
import urllib.request
import urllib.error
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
import imageio_ffmpeg
from dotenv import load_dotenv
from telegram import (
    Update,
    InputMediaPhoto,
    InputMediaVideo,
)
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
SELF_PING_URL = os.getenv("SELF_PING_URL", "").strip()
MAX_FILE_SIZE = 49 * 1024 * 1024
MAX_MESSAGE_LINKS = 5
DOWNLOAD_TIMEOUT_SECONDS = 300
MAX_CONCURRENT_DOWNLOADS = 3
RATE_LIMIT_WINDOW_SECONDS = 60
RATE_LIMIT_REQUESTS = 5
ALLOWED_USER_IDS = {
    int(value.strip())
    for value in os.getenv("ALLOWED_USER_IDS", "").split(",")
    if value.strip().isdigit()
}
HISTORY_DB = Path(__file__).with_name("bot_history.sqlite3")
FFMPEG_EXECUTABLE = imageio_ffmpeg.get_ffmpeg_exe()

download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
recent_user_requests = {}
cancel_requested = set()


class DownloadCancelled(Exception):
    pass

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


class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Bot is running!")

    def log_message(self, format, *args):
        logger.info(
            "Health check %s",
            self.address_string(),
        )


def run_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthCheckHandler)
    logger.info("Health server listening on port %d", port)
    server.serve_forever(poll_interval=0.5)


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
        "rate_limited": "Please wait before sending more downloads.",
        "settings": "Choose a setting:",
        "timeout": "The download timed out. Please try again.",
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
        "rate_limited": "மேலும் பதிவிறக்கம் செய்ய சிறிது நேரம் காத்திருக்கவும்.",
        "settings": "அமைப்பை தேர்வு செய்யவும்:",
        "timeout": "பதிவிறக்கம் நேரம் முடிந்தது. மீண்டும் முயற்சிக்கவும்.",
    },
}


def init_database():
    with sqlite3.connect(HISTORY_DB) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=5000")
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
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_history_user_created "
            "ON download_history(user_id, created_at DESC)"
        )


def get_preferences(user_id: int):
    with sqlite3.connect(HISTORY_DB) as connection:
        connection.execute("PRAGMA busy_timeout=5000")
        row = connection.execute(
            "SELECT language, quality FROM preferences WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return {"language": row[0], "quality": row[1]} if row else {"language": "en", "quality": "best"}


def set_preference(user_id: int, name: str, value: str):
    preferences = get_preferences(user_id)
    preferences[name] = value
    with sqlite3.connect(HISTORY_DB) as connection:
        connection.execute("PRAGMA busy_timeout=5000")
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
        connection.execute("PRAGMA busy_timeout=5000")
        connection.execute(
            """
            INSERT INTO download_history (user_id, url, platform, status, file_count)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, url, platform, status, file_count),
        )
        connection.execute(
            """
            DELETE FROM download_history
            WHERE id IN (
                SELECT id FROM download_history
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT -1 OFFSET 100
            )
            """,
            (user_id,),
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


def is_rate_limited(user_id: int) -> bool:
    now = time.monotonic()
    timestamps = recent_user_requests.setdefault(user_id, [])
    timestamps[:] = [
        timestamp for timestamp in timestamps
        if now - timestamp < RATE_LIMIT_WINDOW_SECONDS
    ]
    if len(timestamps) >= RATE_LIMIT_REQUESTS:
        return True
    timestamps.append(now)
    return False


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
    candidates = re.findall(r"(?:https?://)?(?:www\.|m\.|vm\.|vt\.)?(?:instagram\.com|tiktok\.com)/[^\s]+", text, re.I)
    urls = []
    for candidate in candidates:
        candidate = candidate.rstrip(".,)!]}>")
        if not candidate.lower().startswith(("http://", "https://")):
            candidate = "https://" + candidate
        if is_supported_url(candidate) and candidate not in urls:
            urls.append(candidate)
    if len(urls) > MAX_MESSAGE_LINKS:
        logger.warning("Message contained %d links; processing the first %d", len(urls), MAX_MESSAGE_LINKS)
    return urls[:MAX_MESSAGE_LINKS]


def download_media(url: str, folder: str, quality: str = "best", progress: dict | None = None):
    quality_format = QUALITY_FORMATS.get(quality, QUALITY_FORMATS["best"])
    options = {
        "outtmpl": str(Path(folder) / "%(title).80s_%(autonumber)s.%(ext)s"),
        "format": quality_format,
        "format_sort": ["res"] if quality == "best" else [f"res:{quality}", "res"],
        "ffmpeg_location": FFMPEG_EXECUTABLE,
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
        progress["started_at"] = time.monotonic()
        progress["cancel_requested"] = False

        def progress_hook(status):
            if progress["cancel_requested"]:
                raise DownloadCancelled("Download cancelled by user")
            if time.monotonic() - progress["started_at"] > DOWNLOAD_TIMEOUT_SECONDS:
                raise DownloadCancelled("Download timed out")
            if status.get("status") == "downloading":
                downloaded = status.get("downloaded_bytes", 0)
                total = status.get("total_bytes") or status.get("total_bytes_estimate") or 0
                item_percent = round(downloaded * 100 / total, 1) if total else 0
                item_index = status.get("info_dict", {}).get("playlist_index")
                item_count = status.get("info_dict", {}).get("n_entries")
                if isinstance(item_index, int) and isinstance(item_count, int) and item_count > 0:
                    progress["percent"] = round(
                        ((item_index - 1) * 100 + item_percent) / item_count,
                        1,
                    )
                else:
                    progress["percent"] = item_percent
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
    welcome = """👋 Welcome to Media Downloader!

Download your favourite public media.

📸 Instagram
   • Reels
   • Posts
   • Carousel

🎵 TikTok
   • Videos
   • Best Available Quality

━━━━━━━━━━━━━━━━━━
⚡ Fast & Easy Downloads

Send one or more media links."""
    if language == "ta":
        welcome = """👋 Media Downloader-க்கு வரவேற்கிறோம்!

உங்களுக்குப் பிடித்த பொதுவான மீடியாவை பதிவிறக்குங்கள்.

📸 Instagram
   • Reels
   • Posts
   • Carousel

🎵 TikTok
   • வீடியோக்கள்
   • கிடைக்கும் சிறந்த தரம்

━━━━━━━━━━━━━━━━━━
⚡ வேகமான & எளிய பதிவிறக்கம்

ஒரு அல்லது பல மீடியா இணைப்புகளை அனுப்புங்கள்."""

    keyboard = [
        [
            InlineKeyboardButton("⚙️ Settings", callback_data="menu:settings"),
            InlineKeyboardButton("🌐 Language", callback_data="menu:language"),
        ],
        [InlineKeyboardButton("📊 Download History", callback_data="menu:history")],
    ]
    await update.effective_message.reply_text(
        welcome,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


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
    if ALLOWED_USER_IDS and user_id not in ALLOWED_USER_IDS:
        await query.edit_message_text("This bot is not available for your account.")
        return
    if query.data.startswith("cancel:"):
        cancel_requested.add(user_id)
        await query.edit_message_text("⛔ Download cancelled.")
        return
    action, value = query.data.split(":", 1)

    if action == "menu":
        if value == "settings":
            keyboard = [
                [
                    InlineKeyboardButton("360p", callback_data="quality:360"),
                    InlineKeyboardButton("720p", callback_data="quality:720"),
                ],
                [
                    InlineKeyboardButton("1080p", callback_data="quality:1080"),
                    InlineKeyboardButton("Best", callback_data="quality:best"),
                ],
            ]
            language = get_preferences(user_id)["language"]
            await query.edit_message_text(
                MESSAGES[language]["choose_quality"],
                reply_markup=InlineKeyboardMarkup(keyboard),
            )
        elif value == "language":
            keyboard = [
                [
                    InlineKeyboardButton("English", callback_data="language:en"),
                    InlineKeyboardButton("தமிழ்", callback_data="language:ta"),
                ]
            ]
            await query.edit_message_text(
                "Choose language:",
                reply_markup=InlineKeyboardMarkup(keyboard),
            )
        elif value == "history":
            language = get_preferences(user_id)["language"]
            rows = get_history(user_id)
            if not rows:
                text = MESSAGES[language]["no_history"]
            else:
                lines = [MESSAGES[language]["history_title"]]
                for platform, status, file_count, created_at in rows:
                    lines.append(f"• {platform} | {status} | {file_count} file(s) | {created_at}")
                text = "\n".join(lines)
            await query.edit_message_text(text)
    elif action == "quality":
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


async def send_media_files(update: Update, files: list[Path]):
    sent_count = 0
    image_and_video = [
        file for file in files
        if file.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mkv", ".webm", ".mov"}
    ]
    documents = [file for file in files if file not in image_and_video]

    for start in range(0, len(image_and_video), 10):
        batch = image_and_video[start:start + 10]
        handles = []
        media = []
        try:
            for file in batch:
                handle = file.open("rb")
                handles.append(handle)
                if file.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                    media.append(InputMediaPhoto(handle))
                else:
                    media.append(InputMediaVideo(handle))
            await update.effective_message.reply_media_group(media=media)
            sent_count += len(batch)
        except (BadRequest, NetworkError, TelegramError) as media_error:
            logger.warning("Media group delivery failed; using fallbacks: %s", media_error)
            for file in batch:
                try:
                    with file.open("rb") as handle:
                        if file.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
                            await update.effective_message.reply_photo(photo=handle)
                        else:
                            await update.effective_message.reply_video(video=handle)
                    sent_count += 1
                except (BadRequest, NetworkError, TelegramError):
                    try:
                        with file.open("rb") as handle:
                            await update.effective_message.reply_document(document=handle)
                        sent_count += 1
                    except (BadRequest, NetworkError, TelegramError) as document_error:
                        logger.warning("Could not send %s: %s", file.name, document_error)
        finally:
            for handle in handles:
                handle.close()

    for file in documents:
        try:
            with file.open("rb") as handle:
                await update.effective_message.reply_document(
                    document=handle,
                    caption="🎵 Downloaded media",
                )
            sent_count += 1
        except (BadRequest, NetworkError, TelegramError) as send_error:
            logger.warning("Could not send %s: %s", file.name, send_error)

    return sent_count


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.effective_message.text or ""
    urls = extract_supported_urls(text)
    user_id = update.effective_user.id
    if ALLOWED_USER_IDS and user_id not in ALLOWED_USER_IDS:
        await update.effective_message.reply_text(
            "This bot is not available for your account."
        )
        return
    preferences = get_preferences(user_id)
    language = preferences["language"]
    quality = preferences["quality"]

    if not urls:
        if text and not text.lstrip().startswith("/"):
            await update.effective_message.reply_text(
                "Send a public Instagram or TikTok link, for example:\n"
                "https://www.instagram.com/reel/...\n"
                "https://www.tiktok.com/@user/video/..."
                if language == "en"
                else "Instagram அல்லது TikTok பொதுப் பதிவின் இணைப்பை அனுப்பவும்."
            )
        else:
            await update.effective_message.reply_text(
                "❌ Unsupported link!\n"
                "Please send an Instagram or TikTok URL."
            )
        return

    if is_rate_limited(user_id):
        await update.effective_message.reply_text(
            f"⚠️ {MESSAGES[language]['rate_limited']}"
        )
        return

    for url in urls:
        status = await update.effective_message.reply_text(
            f"⏳ {MESSAGES[language]['processing']}\nPlease wait.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⛔ Cancel", callback_data=f"cancel:{user_id}")]
            ]),
        )
        folder = tempfile.mkdtemp(prefix="media_bot_")
        progress = {"percent": 0, "active": True}
        cancel_requested.discard(user_id)

        try:
            async def run_download():
                async with download_semaphore:
                    return await asyncio.to_thread(
                        download_media,
                        url,
                        folder,
                        quality,
                        progress,
                    )

            download_task = asyncio.create_task(run_download())
            last_percent = -1

            async def update_progress():
                nonlocal last_percent
                while not download_task.done():
                    if user_id in cancel_requested:
                        progress["cancel_requested"] = True
                    percent = progress["percent"]
                    if percent != last_percent:
                        await status.edit_text(
                            f"⏳ {MESSAGES[language]['processing']} {percent}%",
                            reply_markup=InlineKeyboardMarkup([
                                [InlineKeyboardButton("⛔ Cancel", callback_data=f"cancel:{user_id}")]
                            ]),
                        )
                        last_percent = percent
                    await asyncio.sleep(3)

            progress_task = asyncio.create_task(update_progress())
            try:
                files = await asyncio.wait_for(
                    download_task,
                    timeout=DOWNLOAD_TIMEOUT_SECONDS,
                )
            finally:
                progress_task.cancel()

            if not files:
                if quality != "360":
                    await status.edit_text(
                        "↘️ Retrying at 360p to fit Telegram's 49 MB limit..."
                    )
                    folder_for_retry = folder
                    progress = {"percent": 0, "active": True}
                    files = await asyncio.to_thread(
                        download_media,
                        url,
                        folder_for_retry,
                        "360",
                        progress,
                    )

            if not files:
                add_history(user_id, url, "unavailable", 0)
                await status.edit_text(
                    "❌ Unable to download this media.\n"
                    "The post may be private, unavailable, or unsupported."
                )
                continue

            await status.edit_text(
                f"📤 Uploading {len(files)} media file(s)..."
            )

            deliverable_files = []
            for file in files:
                if file.stat().st_size > MAX_FILE_SIZE:
                    await update.effective_message.reply_text(
                        f"⚠️ {MESSAGES[language]['too_large']} {file.name}"
                    )
                else:
                    deliverable_files.append(file)

            sent_count = await send_media_files(update, deliverable_files)
            if sent_count:
                await status.edit_text(
                    f"✅ {MESSAGES[language]['completed']} Sent {sent_count} file(s)."
                )
            else:
                await status.edit_text(
                    "⚠️ Download completed, but Telegram could not upload the file."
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
            if isinstance(error, asyncio.TimeoutError) or isinstance(error, DownloadCancelled):
                if user_id in cancel_requested:
                    message = "⛔ Download cancelled."
                else:
                    message = MESSAGES[language]["timeout"]
                add_history(user_id, url, "cancelled" if user_id in cancel_requested else "timeout", 0)
            elif "requested format is not available" in error_text:
                message = MESSAGES[language]["unsupported"]
                add_history(user_id, url, "unsupported", 0)
            elif "rate limit" in error_text or "too many requests" in error_text:
                message = "The platform is busy. Please try again later."
                add_history(user_id, url, "platform_busy", 0)
            elif isinstance(error, asyncio.TimeoutError):
                message = MESSAGES[language]["timeout"]
                add_history(user_id, url, "timeout", 0)
            elif any(word in error_text for word in ("private", "login", "sign in")):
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


def ping_endpoint(url: str) -> int:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "telegram-media-bot-self-ping/1.0"},
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status


async def self_ping(context: ContextTypes.DEFAULT_TYPE):
    try:
        if SELF_PING_URL:
            status = await asyncio.to_thread(ping_endpoint, SELF_PING_URL)
            logger.info("Self-ping to %s returned HTTP %s", SELF_PING_URL, status)
        else:
            bot = await context.bot.get_me()
            logger.info("Self-ping succeeded for @%s", bot.username)
    except Exception as error:
        logger.warning("Self-ping failed gracefully: %s", error)


async def post_init(application):
    await application.bot.set_my_commands([
        ("start", "Welcome and main menu"),
        ("help", "Usage help"),
        ("quality", "Choose video quality"),
        ("language", "Choose Tamil or English"),
        ("history", "View download history"),
    ])

    if application.job_queue is not None:
        application.job_queue.run_repeating(
            self_ping,
            interval=600,
            first=600,
            name="self-ping",
        )
        logger.info("Self-ping scheduled every 10 minutes")


def main():
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN is missing from .env")

    try:
        health_thread = threading.Thread(
            target=run_health_server,
            name="health-server",
            daemon=True,
        )
        health_thread.start()
    except Exception as error:
        logger.exception("Could not start health server: %s", error)

    log_formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    file_handler = RotatingFileHandler(
        "bot.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(log_formatter)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(), file_handler],
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.INFO)
    init_database()
    logger.info(
        "Using FFmpeg %s",
        imageio_ffmpeg.get_ffmpeg_version(),
    )

    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .post_init(post_init)
        .build()
    )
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
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()
