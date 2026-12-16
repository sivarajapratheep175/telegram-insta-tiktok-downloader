
import os
import asyncio
import logging
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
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
active_downloads = {}


class DownloadCancelled(Exception):
    pass


class DownloadTimedOut(asyncio.TimeoutError):
    pass


class DownloadTooLarge(Exception):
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
        "processing": "Processing your media...",
        "completed": "Download completed!",
        "too_large": "File too large to send:",
        "no_history": "No download history yet.",
        "history_title": "Recent downloads:",
        "settings": "Choose a setting:",
        "timeout": "The download timed out. Please try again.",
        "links_skipped": "I'll process the first {limit} links. Please send the other {count} separately.",
        "rate_limited": "You've reached 5 download requests per minute. Try again in {seconds} seconds.",
        "cancel_requested": "Cancellation requested. Stopping the current download...",
        "cancelled": "Download batch cancelled.",
        "retrying_360": "A file exceeded Telegram's 49 MB limit. Retrying at 360p...",
        "file_too_large": "This file is over Telegram's 49 MB limit. Choose a lower quality with /quality, then resend the link.",
        "uploading": "Uploading {count} media file(s)...",
        "upload_success": "Sent {count} file(s).",
        "upload_failed": "Download finished, but Telegram could not upload the file.",
        "platform_busy": "The platform is busy or rate-limiting requests. Please try again later.",
        "failed": "Couldn't download this. Check that the link opens in your browser, then send it again.",
    },
    "ta": {
        "choose_quality": "பதிவிறக்க தரத்தை தேர்வு செய்யவும்:",
        "quality_set": "தரம் {quality} ஆக அமைக்கப்பட்டது.",
        "choose_language": "மொழியை தேர்வு செய்யவும்:",
        "private": "இந்த பதிவு தனிப்பட்டதாக உள்ளது அல்லது அணுகல் முடியாது.",
        "deleted": "இந்த பதிவு நீக்கப்பட்டது அல்லது இனி கிடைக்காது.",
        "unsupported": "இந்த பதிவின் வடிவம் ஆதரிக்கப்படவில்லை அல்லது கிடைக்கவில்லை.",
        "processing": "மீடியாவை செயலாக்குகிறோம்...",
        "completed": "பதிவிறக்கம் முடிந்தது!",
        "too_large": "அனுப்ப முடியாத அளவிற்கு பெரிய கோப்பு:",
        "no_history": "இன்னும் பதிவிறக்க வரலாறு இல்லை.",
        "history_title": "சமீபத்திய பதிவிறக்கங்கள்:",
        "settings": "அமைப்பை தேர்வு செய்யவும்:",
        "timeout": "பதிவிறக்கம் நேரம் முடிந்தது. மீண்டும் முயற்சிக்கவும்.",
        "links_skipped": "முதல் {limit} இணைப்புகளை மட்டும் பதிவிறக்குகிறேன். மீதமுள்ள {count} இணைப்புகளை தனியாக அனுப்பவும்.",
        "rate_limited": "ஒரு நிமிடத்தில் 5 பதிவிறக்க கோரிக்கைகள் முடிந்துவிட்டன. {seconds} விநாடிகளில் மீண்டும் முயற்சிக்கவும்.",
        "cancel_requested": "ரத்து கோரிக்கை பெறப்பட்டது. பதிவிறக்கம் நிறுத்தப்படுகிறது...",
        "cancelled": "பதிவிறக்கத் தொகுப்பு ரத்து செய்யப்பட்டது.",
        "retrying_360": "கோப்பு 49 MB-ஐ கடந்தது. 360p-ல் மீண்டும் முயற்சிக்கிறேன்...",
        "file_too_large": "இந்த கோப்பு Telegram-ன் 49 MB வரம்பை கடந்தது. /quality மூலம் குறைந்த தரத்தைத் தேர்வு செய்து மீண்டும் அனுப்பவும்.",
        "uploading": "{count} மீடியா கோப்புகள் அனுப்பப்படுகின்றன...",
        "upload_success": "{count} கோப்புகள் அனுப்பப்பட்டன.",
        "upload_failed": "பதிவிறக்கம் முடிந்தது, ஆனால் Telegram-க்கு கோப்பை அனுப்ப முடியவில்லை.",
        "platform_busy": "தளம் தற்போது செயல்பாட்டில் உள்ளது அல்லது கோரிக்கைகளை கட்டுப்படுத்துகிறது. பின்னர் முயற்சிக்கவும்.",
        "failed": "பதிவிறக்க முடியவில்லை. இணைப்பு browser-ல் திறக்கிறதா சரிபார்த்து மீண்டும் அனுப்பவும்.",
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


def rate_limit_retry_after(user_id: int) -> int:
    now = time.monotonic()
    timestamps = recent_user_requests.setdefault(user_id, [])
    timestamps[:] = [
        timestamp for timestamp in timestamps
        if now - timestamp < RATE_LIMIT_WINDOW_SECONDS
    ]
    if len(timestamps) >= RATE_LIMIT_REQUESTS:
        return max(1, int(RATE_LIMIT_WINDOW_SECONDS - (now - timestamps[0])))
    timestamps.append(now)
    return 0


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
    return urls


def download_media(
    url: str,
    folder: str,
    quality: str = "best",
    progress: dict | None = None,
    cancel_event: threading.Event | None = None,
):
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
            writable_cookie_path = Path(folder) / "cookies.txt"
            try:
                shutil.copyfile(cookie_path, writable_cookie_path)
            except OSError:
                logger.exception("Could not copy COOKIEFILE into the download folder")
                raise
            options["cookiefile"] = str(writable_cookie_path)
        else:
            logger.warning("COOKIEFILE does not exist: %s", cookie_path)

    if progress is not None:
        progress["started_at"] = time.monotonic()

        def progress_hook(status):
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelled("Download cancelled by user")
            if time.monotonic() - progress["started_at"] > DOWNLOAD_TIMEOUT_SECONDS:
                raise DownloadTimedOut("Download timed out")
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


async def download_attempt(
    url: str,
    folder: str,
    quality: str,
    progress: dict,
    job: dict,
    status,
    language: str,
    job_id: str,
):
    async def perform_download():
        acquire_task = asyncio.create_task(download_semaphore.acquire())
        cancel_task = asyncio.create_task(job["cancel_async"].wait())
        await asyncio.wait(
            (acquire_task, cancel_task),
            return_when=asyncio.FIRST_COMPLETED,
        )

        if job["cancel_event"].is_set():
            if acquire_task.done() and not acquire_task.cancelled():
                if acquire_task.result():
                    download_semaphore.release()
            else:
                acquire_task.cancel()
            await asyncio.gather(acquire_task, cancel_task, return_exceptions=True)
            raise DownloadCancelled("Download cancelled by user")

        cancel_task.cancel()
        await asyncio.gather(cancel_task, return_exceptions=True)
        try:
            if job["cancel_event"].is_set():
                raise DownloadCancelled("Download cancelled by user")
            return await asyncio.to_thread(
                download_media,
                url,
                folder,
                quality,
                progress,
                job["cancel_event"],
            )
        finally:
            download_semaphore.release()

    download_task = asyncio.create_task(perform_download())

    async def update_progress():
        last_percent = None
        while not download_task.done():
            if job["cancel_event"].is_set():
                return
            percent = progress.get("percent", 0)
            if percent != last_percent:
                try:
                    await status.edit_text(
                        f"⏳ {MESSAGES[language]['processing']} {percent}%",
                        reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton("⛔ Cancel", callback_data=f"cancel:{job_id}")]
                        ]),
                    )
                except TelegramError as error:
                    logger.warning("Could not update download progress: %s", error)
                last_percent = percent
            await asyncio.sleep(4)

    progress_task = asyncio.create_task(update_progress())
    try:
        done, _ = await asyncio.wait(
            (download_task,),
            timeout=DOWNLOAD_TIMEOUT_SECONDS,
        )
        if not done:
            job["timed_out"] = True
            job["cancel_event"].set()
            job["cancel_async"].set()
            try:
                await download_task
            except (DownloadCancelled, DownloadTimedOut):
                pass
            raise DownloadTimedOut
        return await download_task
    finally:
        progress_task.cancel()
        await asyncio.gather(progress_task, return_exceptions=True)


async def download_with_size_fallback(
    url: str,
    folder: str,
    quality: str,
    progress: dict,
    job: dict,
    status,
    language: str,
    job_id: str,
):
    async def retry_at_360():
        await status.edit_text(
            f"↘️ {MESSAGES[language]['retrying_360']}",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⛔ Cancel batch", callback_data=f"cancel:{job_id}")]
            ]),
        )
        retry_folder = str(Path(folder) / "retry_360")
        Path(retry_folder).mkdir(exist_ok=True)
        return await download_attempt(
            url,
            retry_folder,
            "360",
            {"percent": 0},
            job,
            status,
            language,
            job_id,
        )

    try:
        files = await download_attempt(
            url,
            folder,
            quality,
            progress,
            job,
            status,
            language,
            job_id,
        )
    except Exception as error:
        error_text = str(error).lower()
        is_size_limit_error = any(
            phrase in error_text
            for phrase in ("max-filesize", "file is larger than", "exceeds the maximum file size")
        )
        if quality == "360" or not is_size_limit_error:
            raise
        files = await retry_at_360()
        if not files:
            raise DownloadTooLarge("No file under Telegram's size limit was available") from error
        return files

    if quality != "360" and any(
        file.stat().st_size > MAX_FILE_SIZE for file in files
    ):
        retry_files = await retry_at_360()
        if retry_files:
            return retry_files
    return files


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
    user_id = update.effective_user.id
    if query.data.startswith("cancel:"):
        job_id = query.data.partition(":")[2]
        job = active_downloads.get(job_id)
        if not job or job["user_id"] != user_id:
            await query.answer("This download is no longer active.", show_alert=True)
            return
        job["cancel_event"].set()
        job["cancel_async"].set()
        job["user_cancelled"] = True
        language = get_preferences(user_id)["language"]
        await query.answer(MESSAGES[language]["cancel_requested"])
        return

    await query.answer()
    if ALLOWED_USER_IDS and user_id not in ALLOWED_USER_IDS:
        await query.edit_message_text("This bot is not available for your account.")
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


async def send_media_files(
    update: Update,
    files: list[Path],
    cancel_event: threading.Event | None = None,
):
    sent_count = 0
    image_and_video = [
        file for file in files
        if file.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mkv", ".webm", ".mov"}
    ]
    documents = [file for file in files if file not in image_and_video]

    for start in range(0, len(image_and_video), 10):
        if cancel_event and cancel_event.is_set():
            return sent_count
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
                if cancel_event and cancel_event.is_set():
                    return sent_count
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
        if cancel_event and cancel_event.is_set():
            break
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
    all_urls = extract_supported_urls(text)
    user_id = update.effective_user.id
    if ALLOWED_USER_IDS and user_id not in ALLOWED_USER_IDS:
        await update.effective_message.reply_text(
            "This bot is not available for your account."
        )
        return
    preferences = get_preferences(user_id)
    language = preferences["language"]
    quality = preferences["quality"]

    if not all_urls:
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

    retry_after = rate_limit_retry_after(user_id)
    if retry_after:
        await update.effective_message.reply_text(
            f"⚠️ {MESSAGES[language]['rate_limited'].format(seconds=retry_after)}"
        )
        return

    urls = all_urls[:MAX_MESSAGE_LINKS]
    skipped_count = len(all_urls) - len(urls)
    if skipped_count:
        await update.effective_message.reply_text(
            MESSAGES[language]["links_skipped"].format(
                limit=MAX_MESSAGE_LINKS,
                count=skipped_count,
            )
        )

    job_id = uuid.uuid4().hex[:10]
    job = {
        "user_id": user_id,
        "cancel_event": threading.Event(),
        "cancel_async": asyncio.Event(),
        "user_cancelled": False,
    }
    active_downloads[job_id] = job
    cancel_markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("⛔ Cancel batch", callback_data=f"cancel:{job_id}")]
    ])

    try:
        for url in urls:
            if job["cancel_event"].is_set():
                break

            status = await update.effective_message.reply_text(
                f"⏳ {MESSAGES[language]['processing']}\nPlease wait.",
                reply_markup=cancel_markup,
            )
            folder = tempfile.mkdtemp(prefix="media_bot_")
            try:
                progress = {"percent": 0}
                files = await download_with_size_fallback(
                    url,
                    folder,
                    quality,
                    progress,
                    job,
                    status,
                    language,
                    job_id,
                )

                if job["cancel_event"].is_set():
                    raise DownloadCancelled("Download cancelled by user")

                if not files:
                    add_history(user_id, url, "unavailable", 0)
                    await status.edit_text(
                        "❌ Unable to download this media.\n"
                        "The post may be private, unavailable, or unsupported."
                    )
                    continue

                deliverable_files = []
                for file in files:
                    if file.stat().st_size > MAX_FILE_SIZE:
                        await update.effective_message.reply_text(
                            f"⚠️ {MESSAGES[language]['file_too_large']}"
                        )
                    else:
                        deliverable_files.append(file)

                if job["cancel_event"].is_set():
                    raise DownloadCancelled("Download cancelled by user")
                await status.edit_text(
                    f"📤 {MESSAGES[language]['uploading'].format(count=len(deliverable_files))}",
                    reply_markup=cancel_markup,
                )
                sent_count = await send_media_files(
                    update,
                    deliverable_files,
                    job["cancel_event"],
                )

                if job["cancel_event"].is_set():
                    add_history(user_id, url, "cancelled", sent_count)
                    await status.edit_text(
                        f"⛔ {MESSAGES[language]['cancelled']} "
                        f"({sent_count} file(s) already sent)."
                    )
                    break

                if sent_count:
                    await status.edit_text(
                        f"✅ {MESSAGES[language]['completed']} "
                        f"{MESSAGES[language]['upload_success'].format(count=sent_count)}"
                    )
                else:
                    await status.edit_text(
                        f"⚠️ {MESSAGES[language]['upload_failed']}"
                    )

                add_history(
                    user_id,
                    url,
                    "success" if sent_count else "downloaded_not_sent",
                    sent_count,
                )

            except Exception as error:
                error_text = str(error).lower()
                if job["user_cancelled"] or isinstance(error, DownloadCancelled):
                    add_history(user_id, url, "cancelled", 0)
                    await status.edit_text(f"⛔ {MESSAGES[language]['cancelled']}")
                    break
                if isinstance(error, asyncio.TimeoutError):
                    add_history(user_id, url, "timeout", 0)
                    await status.edit_text(f"❌ {MESSAGES[language]['timeout']}")
                    job["cancel_event"].clear()
                    job["cancel_async"].clear()
                    job.pop("timed_out", None)
                    continue
                if isinstance(error, DownloadTooLarge) or "max-filesize" in error_text:
                    add_history(user_id, url, "too_large", 0)
                    await status.edit_text(f"⚠️ {MESSAGES[language]['file_too_large']}")
                    continue

                logger.exception("Download failed for %s", url)
                if any(word in error_text for word in (
                    "rate limit", "rate-limit", "too many requests"
                )):
                    message = MESSAGES[language]["platform_busy"]
                    history_status = "platform_busy"
                elif "requested format is not available" in error_text:
                    message = MESSAGES[language]["unsupported"]
                    history_status = "unsupported"
                elif any(word in error_text for word in ("private", "login", "sign in")):
                    message = MESSAGES[language]["private"]
                    history_status = "private"
                elif any(word in error_text for word in ("deleted", "removed")):
                    message = MESSAGES[language]["deleted"]
                    history_status = "deleted"
                elif any(word in error_text for word in ("unsupported", "unavailable", "no video formats")):
                    message = MESSAGES[language]["unsupported"]
                    history_status = "unsupported"
                else:
                    message = MESSAGES[language]["failed"]
                    history_status = "failed"

                add_history(user_id, url, history_status, 0)
                await status.edit_text(f"❌ {message}")

            finally:
                shutil.rmtree(folder, ignore_errors=True)
    finally:
        active_downloads.pop(job_id, None)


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
