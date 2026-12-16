
import os
import asyncio
import logging
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import uuid
import urllib.request
import threading
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import yt_dlp
import imageio_ffmpeg
from dotenv import load_dotenv
from telegram import (
    Update,
    InputMediaPhoto,
    BotCommand,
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


class NoAudioTrack(Exception):
    pass


class AudioExtractionError(Exception):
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
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".webm", ".mov"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}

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
        "welcome": "Hi! Send a public Instagram or TikTok link to download media.",
        "home_quality": "🎞 Quality",
        "home_language": "🌐 Language",
        "home_history": "📊 History",
        "home_help": "❔ Help",
        "back": "⬅ Back",
        "quality_title": "Choose video quality and audio preference:",
        "quality_best": "Best Available",
        "language_title": "Choose your language:",
        "quality_set": "Quality: {quality}",
        "audio_on": "Audio: On ✓",
        "audio_off": "Audio: Off ✓",
        "language_en": "English ✓",
        "language_ta": "தமிழ்",
        "cancel_button": "⛔ Cancel batch",
        "cancel_requested": "Cancellation requested.",
        "cancelled": "Download batch cancelled.",
        "cancelled_sent": "Download batch cancelled. {count} file(s) were already sent.",
        "processing": "Getting ready...",
        "downloading": "Downloading: {percent}%",
        "preparing": "Preparing media and audio...",
        "preparing_media": "Preparing media...",
        "uploading": "Uploading {count} file(s)...",
        "completed": "Done! Sent {count} file(s).",
        "no_media": "No downloadable media was found. Check that the public link opens in your browser.",
        "no_links": "Send a public Instagram or TikTok link to download media.",
        "unsupported_link": "That link is not from Instagram or TikTok. Send a supported public link.",
        "private": "This post appears private or login-restricted. Try a public post, or configure valid cookies and restrict bot access.",
        "deleted": "This post may have been deleted or is unavailable. Check that the link opens in your browser.",
        "unsupported": "This media format is not supported. Try a public Reel, post, or TikTok video.",
        "timeout": "The download took too long. Try a shorter video or lower quality.",
        "platform_busy": "The platform is rate-limiting requests. Wait a little and try again.",
        "failed": "Couldn't download this media. Check the link in your browser and try again.",
        "rate_limited": "You've reached 5 download requests per minute. Try again in {seconds} seconds.",
        "links_skipped": "I'll process the first {limit} links. Please send the remaining {count} separately.",
        "retrying_360": "The file exceeds Telegram's 49 MB limit. Retrying at 360p...",
        "file_too_large": "This file exceeds Telegram's 49 MB upload limit. Choose a lower quality with /quality and resend the link.",
        "audio_missing": "No audio track was found in {title}; sending the video only.",
        "audio_extract_failed": "Couldn't extract audio from {title}; sending the video only.",
        "audio_too_large": "The MP3 for {title} exceeds Telegram's 49 MB limit; the video will still be sent.",
        "audio_upload_failed": "Couldn't send the MP3 for {title}; the video was sent.",
        "video_upload_failed": "Couldn't send {title}. Check the file size and try a lower quality.",
        "photo_upload_failed": "Couldn't send {title}. The photo may exceed Telegram's upload limit.",
        "upload_failed": "Media downloaded, but Telegram couldn't upload it. Try a smaller quality.",
        "no_history": "No download history yet. Send a public media link to get started.",
        "history_title": "Recent downloads:",
        "history_entry": "• {platform} · {status} · {local_time}\n{url}",
        "status_success": "Completed",
        "status_cancelled": "Cancelled",
        "status_timeout": "Timed out",
        "status_too_large": "Too large",
        "status_platform_busy": "Platform busy",
        "status_private": "Private/restricted",
        "status_deleted": "Unavailable",
        "status_unavailable": "Unavailable",
        "status_unsupported": "Unsupported",
        "status_failed": "Failed",
        "status_downloaded_not_sent": "Downloaded, not sent",
        "unexpected_error": "Something went wrong. Please try again.",
        "unauthorized": "This bot is not available for your account.",
        "cancel_inactive": "This download is no longer active.",
        "help_text": (
            "Send a public Instagram or TikTok link. The bot supports Reels, posts, "
            "carousels and TikTok videos.\n\n"
            "Use Quality to choose 360p, 720p, 1080p or Best. Audio extraction can "
            "be turned on or off there. Each Telegram upload must be 49 MB or less. "
            "Private or restricted posts may not be available."
        ),
    },
    "ta": {
        "welcome": "வணக்கம்! பொதுவான Instagram அல்லது TikTok இணைப்பை அனுப்பி மீடியாவைப் பதிவிறக்கவும்.",
        "home_quality": "🎞 தரம்",
        "home_language": "🌐 மொழி",
        "home_history": "📊 வரலாறு",
        "home_help": "❔ உதவி",
        "back": "⬅ பின்னால்",
        "quality_title": "வீடியோ தரத்தையும் ஆடியோ விருப்பத்தையும் தேர்வு செய்யவும்:",
        "quality_best": "கிடைக்கும் சிறந்த தரம்",
        "language_title": "மொழியைத் தேர்வு செய்யவும்:",
        "quality_set": "தரம்: {quality}",
        "audio_on": "ஆடியோ: இயக்கு ✓",
        "audio_off": "ஆடியோ: முடக்கு ✓",
        "language_en": "English",
        "language_ta": "தமிழ் ✓",
        "cancel_button": "⛔ தொகுப்பை ரத்து செய்",
        "cancel_requested": "ரத்து கோரிக்கை பெறப்பட்டது.",
        "cancelled": "பதிவிறக்கத் தொகுப்பு ரத்து செய்யப்பட்டது.",
        "cancelled_sent": "பதிவிறக்கத் தொகுப்பு ரத்து செய்யப்பட்டது. ஏற்கனவே {count} கோப்புகள் அனுப்பப்பட்டன.",
        "processing": "தயாராகிறது...",
        "downloading": "பதிவிறக்கம்: {percent}%",
        "preparing": "மீடியாவையும் ஆடியோவையும் தயார் செய்கிறோம்...",
        "preparing_media": "மீடியாவைத் தயார் செய்கிறோம்...",
        "uploading": "{count} கோப்புகள் அனுப்பப்படுகின்றன...",
        "completed": "முடிந்தது! {count} கோப்புகள் அனுப்பப்பட்டன.",
        "no_media": "பதிவிறக்கக்கூடிய மீடியா கிடைக்கவில்லை. பொதுவான இணைப்பு browser-ல் திறக்கிறதா பார்க்கவும்.",
        "no_links": "பொதுவான Instagram அல்லது TikTok இணைப்பை அனுப்பவும்.",
        "unsupported_link": "இந்த இணைப்பு Instagram அல்லது TikTok-ஐச் சேர்ந்ததல்ல. ஆதரிக்கப்படும் பொதுவான இணைப்பை அனுப்பவும்.",
        "private": "இந்த பதிவு தனிப்பட்டதாகவோ உள்நுழைவு தேவைப்படுவதாகவோ இருக்கலாம். பொதுப் பதிவை முயற்சிக்கவும் அல்லது சரியான cookies அமைக்கவும்.",
        "deleted": "இந்த பதிவு நீக்கப்பட்டிருக்கலாம் அல்லது கிடைக்கவில்லை. இணைப்பு browser-ல் திறக்கிறதா பார்க்கவும்.",
        "unsupported": "இந்த மீடியா வடிவம் ஆதரிக்கப்படவில்லை. பொதுவான Reel, post அல்லது TikTok வீடியோவை முயற்சிக்கவும்.",
        "timeout": "பதிவிறக்கத்திற்கு அதிக நேரம் ஆனது. குறுகிய வீடியோ அல்லது குறைந்த தரத்தை முயற்சிக்கவும்.",
        "platform_busy": "தளம் கோரிக்கைகளை கட்டுப்படுத்துகிறது. சிறிது நேரம் கழித்து மீண்டும் முயற்சிக்கவும்.",
        "failed": "மீடியாவைப் பதிவிறக்க முடியவில்லை. இணைப்பை browser-ல் சரிபார்த்து மீண்டும் முயற்சிக்கவும்.",
        "rate_limited": "ஒரு நிமிடத்தில் 5 பதிவிறக்க கோரிக்கைகள் முடிந்துவிட்டன. {seconds} விநாடிகளில் மீண்டும் முயற்சிக்கவும்.",
        "links_skipped": "முதல் {limit} இணைப்புகளைச் செயல்படுத்துகிறேன். மீதமுள்ள {count} இணைப்புகளைத் தனியாக அனுப்பவும்.",
        "retrying_360": "கோப்பு Telegram-ன் 49 MB வரம்பை மீறுகிறது. 360p-ல் மீண்டும் முயற்சிக்கிறேன்...",
        "file_too_large": "இந்த கோப்பு Telegram-ன் 49 MB பதிவேற்ற வரம்பை மீறுகிறது. /quality மூலம் குறைந்த தரத்தைத் தேர்ந்தெடுத்து மீண்டும் அனுப்பவும்.",
        "audio_missing": "{title} வீடியோவில் ஆடியோ இல்லை; வீடியோவை மட்டும் அனுப்புகிறேன்.",
        "audio_extract_failed": "{title} வீடியோவிலிருந்து ஆடியோ எடுக்க முடியவில்லை; வீடியோவை மட்டும் அனுப்புகிறேன்.",
        "audio_too_large": "{title} வீடியோவின் MP3 Telegram-ன் 49 MB வரம்பை மீறுகிறது; வீடியோ அனுப்பப்படும்.",
        "audio_upload_failed": "{title} வீடியோவின் MP3-ஐ அனுப்ப முடியவில்லை; வீடியோ அனுப்பப்பட்டது.",
        "video_upload_failed": "{title}-ஐ அனுப்ப முடியவில்லை. கோப்பு அளவைச் சரிபார்த்து குறைந்த தரத்தை முயற்சிக்கவும்.",
        "photo_upload_failed": "{title} படத்தை அனுப்ப முடியவில்லை. Telegram வரம்பை மீறியிருக்கலாம்.",
        "upload_failed": "மீடியா பதிவிறக்கப்பட்டது, ஆனால் Telegram-க்கு அனுப்ப முடியவில்லை. குறைந்த தரத்தை முயற்சிக்கவும்.",
        "no_history": "பதிவிறக்க வரலாறு இல்லை. தொடங்க பொதுவான மீடியா இணைப்பை அனுப்பவும்.",
        "history_title": "சமீபத்திய பதிவிறக்கங்கள்:",
        "history_entry": "• {platform} · {status} · {local_time}\n{url}",
        "status_success": "முடிந்தது",
        "status_cancelled": "ரத்து செய்யப்பட்டது",
        "status_timeout": "நேரம் முடிந்தது",
        "status_too_large": "அளவு அதிகம்",
        "status_platform_busy": "தளம் busy",
        "status_private": "தனிப்பட்டது/கட்டுப்பாடு",
        "status_deleted": "கிடைக்கவில்லை",
        "status_unavailable": "கிடைக்கவில்லை",
        "status_unsupported": "ஆதரிக்கப்படவில்லை",
        "status_failed": "தோல்வி",
        "status_downloaded_not_sent": "பதிவிறக்கம் ஆனது, அனுப்பப்படவில்லை",
        "unexpected_error": "ஏதோ தவறு ஏற்பட்டது. மீண்டும் முயற்சிக்கவும்.",
        "unauthorized": "இந்த bot உங்கள் கணக்கிற்கு அனுமதிக்கப்படவில்லை.",
        "cancel_inactive": "இந்த பதிவிறக்கம் இனி செயலில் இல்லை.",
        "help_text": (
            "பொதுவான Instagram அல்லது TikTok இணைப்பை அனுப்பவும். Reels, posts, "
            "carousels மற்றும் TikTok வீடியோக்கள் ஆதரிக்கப்படுகின்றன.\n\n"
            "தரம் பகுதியில் 360p, 720p, 1080p அல்லது Best தேர்வு செய்யலாம்; "
            "ஆடியோ எடுப்பதையும் அங்கே இயக்க/முடக்கலாம். ஒவ்வொரு கோப்பும் "
            "Telegram-ன் 49 MB வரம்புக்குள் இருக்க வேண்டும். தனிப்பட்ட பதிவுகள் "
            "கிடைக்காமல் போகலாம்."
        ),
    },
}


def init_database():
    with closing(sqlite3.connect(HISTORY_DB)) as connection, connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=5000")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS preferences (
                user_id INTEGER PRIMARY KEY,
                language TEXT NOT NULL DEFAULT 'en',
                quality TEXT NOT NULL DEFAULT 'best',
                audio_enabled INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        preference_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(preferences)")
        }
        if "audio_enabled" not in preference_columns:
            connection.execute(
                "ALTER TABLE preferences ADD COLUMN audio_enabled "
                "INTEGER NOT NULL DEFAULT 1"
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
    with closing(sqlite3.connect(HISTORY_DB)) as connection, connection:
        connection.execute("PRAGMA busy_timeout=5000")
        row = connection.execute(
            "SELECT language, quality, audio_enabled "
            "FROM preferences WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if row:
        return {
            "language": row[0],
            "quality": row[1],
            "audio_enabled": bool(row[2]),
        }
    return {"language": "en", "quality": "best", "audio_enabled": True}


def set_preference(user_id: int, name: str, value: str | bool):
    preferences = get_preferences(user_id)
    preferences[name] = value
    with closing(sqlite3.connect(HISTORY_DB)) as connection, connection:
        connection.execute("PRAGMA busy_timeout=5000")
        connection.execute(
            """
            INSERT INTO preferences (user_id, language, quality, audio_enabled)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                language = excluded.language,
                quality = excluded.quality,
                audio_enabled = excluded.audio_enabled
            """,
            (
                user_id,
                preferences["language"],
                preferences["quality"],
                int(preferences["audio_enabled"]),
            ),
        )


def add_history(user_id: int, url: str, status: str, file_count: int = 0):
    platform = "Instagram" if "instagram.com" in url else "TikTok"
    with closing(sqlite3.connect(HISTORY_DB)) as connection, connection:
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
    with closing(sqlite3.connect(HISTORY_DB)) as connection, connection:
        return connection.execute(
            """
            SELECT platform, status, file_count, created_at, url
            FROM download_history
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()


def format_history_time(created_at: str) -> str:
    timestamp = datetime.fromisoformat(created_at)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    local_timestamp = timestamp.astimezone(ZoneInfo("Asia/Colombo"))
    return local_timestamp.strftime("%d %b, %I:%M %p")


def history_status_label(status: str, language: str) -> str:
    return MESSAGES[language].get(
        f"status_{status}",
        status.replace("_", " ").title(),
    )


def home_keyboard(language: str) -> InlineKeyboardMarkup:
    messages = MESSAGES[language]
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(messages["home_quality"], callback_data="menu:quality"),
            InlineKeyboardButton(messages["home_language"], callback_data="menu:language"),
        ],
        [
            InlineKeyboardButton(messages["home_history"], callback_data="menu:history"),
            InlineKeyboardButton(messages["home_help"], callback_data="menu:help"),
        ],
    ])


def back_keyboard(language: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(MESSAGES[language]["back"], callback_data="menu:home")
    ]])


def quality_keyboard(preferences: dict, language: str) -> InlineKeyboardMarkup:
    messages = MESSAGES[language]
    quality_options = [
        ("360", "360p"),
        ("720", "720p"),
        ("1080", "1080p"),
        ("best", messages["quality_best"]),
    ]
    buttons = [
        InlineKeyboardButton(
            f"{'✓ ' if preferences['quality'] == value else ''}{label}",
            callback_data=f"quality:{value}",
        )
        for value, label in quality_options
    ]
    audio_text = messages["audio_on"] if preferences["audio_enabled"] else messages["audio_off"]
    return InlineKeyboardMarkup([
        buttons[:2],
        buttons[2:],
        [InlineKeyboardButton(audio_text, callback_data="audio:toggle")],
        [InlineKeyboardButton(messages["back"], callback_data="menu:home")],
    ])


def language_keyboard(language: str) -> InlineKeyboardMarkup:
    messages = MESSAGES[language]
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(messages["language_en"], callback_data="language:en"),
            InlineKeyboardButton(messages["language_ta"], callback_data="language:ta"),
        ],
        [InlineKeyboardButton(messages["back"], callback_data="menu:home")],
    ])


def history_view(user_id: int, language: str) -> str:
    rows = get_history(user_id)
    if not rows:
        return MESSAGES[language]["no_history"]

    messages = MESSAGES[language]
    lines = [messages["history_title"]]
    for platform, status, _, created_at, url in rows:
        lines.append(messages["history_entry"].format(
            platform=platform,
            status=history_status_label(status, language),
            local_time=format_history_time(created_at),
            url=url,
        ))
    return "\n\n".join(lines)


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
                    item_percent = ((item_index - 1) * 100 + item_percent) / item_count
                base = progress.get("base", 0)
                span = progress.get("span", 100)
                candidate = round(base + item_percent * span / 100, 1)
                progress["percent"] = max(progress.get("percent", 0), candidate)
                progress["active"] = True
            elif status.get("status") == "finished":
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


def media_title(file: Path) -> str:
    title = re.sub(r"_\d+$", "", file.stem).replace("_", " ").strip()
    return title or file.stem


def extract_audio_mp3(
    video_file: Path,
    output_folder: str,
    cancel_event: threading.Event,
) -> Path:
    title = media_title(video_file)
    audio_file = Path(output_folder) / f"{video_file.stem}_{uuid.uuid4().hex[:8]}.mp3"
    command = [
        FFMPEG_EXECUTABLE,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(video_file),
        "-map",
        "0:a:0",
        "-vn",
        "-codec:a",
        "libmp3lame",
        "-b:a",
        "128k",
        "-metadata",
        f"title={title}",
        str(audio_file),
    ]

    with tempfile.TemporaryFile() as error_output:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=error_output,
        )
        started = time.monotonic()
        try:
            while process.poll() is None:
                if cancel_event.is_set():
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    raise DownloadCancelled("Audio extraction cancelled")
                if time.monotonic() - started > DOWNLOAD_TIMEOUT_SECONDS:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    raise DownloadTimedOut("Audio extraction timed out")
                time.sleep(0.2)
        except Exception:
            if process.poll() is None:
                process.kill()
                process.wait()
            audio_file.unlink(missing_ok=True)
            raise

        error_output.seek(0)
        error_text = error_output.read().decode("utf-8", errors="replace")
        if process.returncode:
            audio_file.unlink(missing_ok=True)
            if any(
                phrase in error_text.lower()
                for phrase in ("matches no streams", "does not contain any stream", "no audio stream")
            ):
                raise NoAudioTrack("The media file has no audio stream")
            raise AudioExtractionError(error_text[-2000:] or "FFmpeg audio extraction failed")

    if not audio_file.is_file() or audio_file.stat().st_size == 0:
        audio_file.unlink(missing_ok=True)
        raise AudioExtractionError("FFmpeg produced an empty MP3")
    return audio_file


async def prepare_audio_files(
    files: list[Path],
    output_folder: str,
    audio_enabled: bool,
    cancel_event: threading.Event,
) -> dict[Path, tuple[str, Path | None]]:
    if not audio_enabled:
        return {}

    audio_folder = Path(output_folder) / "audio"
    audio_folder.mkdir(exist_ok=True)
    audio_files = {}
    for file in files:
        if file.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        if cancel_event.is_set():
            raise DownloadCancelled("Audio preparation cancelled")
        try:
            audio_file = await asyncio.to_thread(
                extract_audio_mp3,
                file,
                str(audio_folder),
                cancel_event,
            )
            audio_files[file] = ("ready", audio_file)
        except NoAudioTrack:
            audio_files[file] = ("no_audio", None)
        except DownloadCancelled:
            raise
        except DownloadTimedOut:
            logger.warning("Audio extraction timed out for %s", file.name)
            audio_files[file] = ("failed", None)
        except Exception:
            logger.exception("Could not extract audio from %s", file.name)
            audio_files[file] = ("failed", None)
    return audio_files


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
                        f"⏳ {MESSAGES[language]['downloading'].format(percent=percent)}",
                        reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton(
                                MESSAGES[language]["cancel_button"],
                                callback_data=f"cancel:{job_id}",
                            )]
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
                [InlineKeyboardButton(
                    MESSAGES[language]["cancel_button"],
                    callback_data=f"cancel:{job_id}",
                )]
            ]),
        )
        retry_folder = str(Path(folder) / "retry_360")
        Path(retry_folder).mkdir(exist_ok=True)
        return await download_attempt(
            url,
            retry_folder,
            "360",
            {"percent": 50, "base": 50, "span": 50},
            job,
            status,
            language,
            job_id,
        )

    try:
        progress["base"] = 0
        progress["span"] = 50 if quality != "360" else 100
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
        progress["percent"] = 100
        return files

    if quality != "360" and any(
        file.stat().st_size > MAX_FILE_SIZE for file in files
    ):
        retry_files = await retry_at_360()
        if retry_files:
            progress["percent"] = 100
            return retry_files
    progress["percent"] = 100
    return files


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    language = get_preferences(update.effective_user.id)["language"]
    await update.effective_message.reply_text(
        f"👋 {MESSAGES[language]['welcome']}",
        reply_markup=home_keyboard(language),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    language = get_preferences(update.effective_user.id)["language"]
    await update.effective_message.reply_text(
        MESSAGES[language]["help_text"],
        reply_markup=back_keyboard(language),
    )


async def quality_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    preferences = get_preferences(update.effective_user.id)
    language = preferences["language"]
    await update.effective_message.reply_text(
        MESSAGES[language]["quality_title"],
        reply_markup=quality_keyboard(preferences, language),
    )


async def language_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    language = get_preferences(update.effective_user.id)["language"]
    await update.effective_message.reply_text(
        MESSAGES[language]["language_title"],
        reply_markup=language_keyboard(language),
    )


async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    language = get_preferences(update.effective_user.id)["language"]
    await update.effective_message.reply_text(
        history_view(update.effective_user.id, language),
        reply_markup=back_keyboard(language),
    )


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = update.effective_user.id
    if query.data.startswith("cancel:"):
        job_id = query.data.partition(":")[2]
        job = active_downloads.get(job_id)
        if not job or job["user_id"] != user_id:
            language = get_preferences(user_id)["language"]
            await query.answer(
                MESSAGES[language]["cancel_inactive"],
                show_alert=True,
            )
            return
        job["cancel_event"].set()
        job["cancel_async"].set()
        job["user_cancelled"] = True
        language = get_preferences(user_id)["language"]
        await query.answer(MESSAGES[language]["cancel_requested"])
        return

    await query.answer()
    if ALLOWED_USER_IDS and user_id not in ALLOWED_USER_IDS:
        language = get_preferences(user_id)["language"]
        await query.edit_message_text(MESSAGES[language]["unauthorized"])
        return
    action, value = query.data.split(":", 1)
    preferences = get_preferences(user_id)
    language = preferences["language"]

    if action == "menu":
        if value == "home":
            await query.edit_message_text(
                f"👋 {MESSAGES[language]['welcome']}",
                reply_markup=home_keyboard(language),
            )
        elif value == "quality":
            await query.edit_message_text(
                MESSAGES[language]["quality_title"],
                reply_markup=quality_keyboard(preferences, language),
            )
        elif value == "language":
            await query.edit_message_text(
                MESSAGES[language]["language_title"],
                reply_markup=language_keyboard(language),
            )
        elif value == "history":
            await query.edit_message_text(
                history_view(user_id, language),
                reply_markup=back_keyboard(language),
            )
        elif value == "help":
            await query.edit_message_text(
                MESSAGES[language]["help_text"],
                reply_markup=back_keyboard(language),
            )
    elif action == "quality":
        set_preference(user_id, "quality", value)
        preferences = get_preferences(user_id)
        language = preferences["language"]
        label = MESSAGES[language]["quality_best"] if value == "best" else f"{value}p"
        await query.edit_message_text(
            f"{MESSAGES[language]['quality_title']}\n"
            f"{MESSAGES[language]['quality_set'].format(quality=label)}",
            reply_markup=quality_keyboard(preferences, language),
        )
    elif action == "audio":
        set_preference(user_id, "audio_enabled", not preferences["audio_enabled"])
        preferences = get_preferences(user_id)
        language = preferences["language"]
        await query.edit_message_text(
            MESSAGES[language]["quality_title"],
            reply_markup=quality_keyboard(preferences, language),
        )
    elif action == "language":
        set_preference(user_id, "language", value)
        language = value
        await query.edit_message_text(
            MESSAGES[language]["language_title"],
            reply_markup=language_keyboard(language),
        )


async def send_media_files(
    update: Update,
    files: list[Path],
    audio_files: dict[Path, tuple[str, Path | None]],
    language: str,
    cancel_event: threading.Event,
):
    messages = MESSAGES[language]
    sent_count = 0
    index = 0
    while index < len(files):
        if cancel_event.is_set():
            break
        file = files[index]
        suffix = file.suffix.lower()
        title = media_title(file)

        if suffix in IMAGE_EXTENSIONS:
            photo_batch = []
            while (
                index < len(files)
                and len(photo_batch) < 10
                and files[index].suffix.lower() in IMAGE_EXTENSIONS
            ):
                photo_batch.append(files[index])
                index += 1
            for photo in photo_batch:
                if photo.stat().st_size > MAX_FILE_SIZE:
                    await update.effective_message.reply_text(messages["file_too_large"])
            photo_batch = [
                photo for photo in photo_batch
                if photo.stat().st_size <= MAX_FILE_SIZE
            ]
            if not photo_batch:
                continue
            if len(photo_batch) > 1:
                handles = []
                try:
                    media = []
                    for photo in photo_batch:
                        handle = photo.open("rb")
                        handles.append(handle)
                        media.append(InputMediaPhoto(handle))
                    await update.effective_message.reply_media_group(media=media)
                    sent_count += len(photo_batch)
                except (BadRequest, NetworkError, TelegramError) as error:
                    logger.warning("Could not send photo album: %s", error)
                    for photo in photo_batch:
                        if cancel_event.is_set():
                            break
                        try:
                            with photo.open("rb") as handle:
                                await update.effective_message.reply_photo(photo=handle)
                            sent_count += 1
                        except (BadRequest, NetworkError, TelegramError):
                            try:
                                with photo.open("rb") as handle:
                                    await update.effective_message.reply_document(document=handle)
                                sent_count += 1
                            except (BadRequest, NetworkError, TelegramError) as send_error:
                                logger.warning("Could not send photo %s: %s", photo.name, send_error)
                                await update.effective_message.reply_text(
                                    messages["photo_upload_failed"].format(
                                        title=media_title(photo)
                                    )
                                )
                finally:
                    for handle in handles:
                        handle.close()
            else:
                photo = photo_batch[0]
                try:
                    with photo.open("rb") as handle:
                        await update.effective_message.reply_photo(photo=handle)
                    sent_count += 1
                except (BadRequest, NetworkError, TelegramError) as error:
                    logger.warning("Could not send photo %s: %s", photo.name, error)
                    try:
                        with photo.open("rb") as handle:
                            await update.effective_message.reply_document(document=handle)
                        sent_count += 1
                    except (BadRequest, NetworkError, TelegramError):
                        await update.effective_message.reply_text(
                            messages["photo_upload_failed"].format(title=title)
                        )
            continue

        index += 1
        if suffix in VIDEO_EXTENSIONS:
            if file.stat().st_size > MAX_FILE_SIZE:
                await update.effective_message.reply_text(messages["file_too_large"])
                continue
            video_sent = False
            try:
                with file.open("rb") as handle:
                    await update.effective_message.reply_video(
                        video=handle,
                        caption=title,
                    )
                video_sent = True
            except (BadRequest, NetworkError, TelegramError) as error:
                logger.warning("Could not send video %s as video: %s", file.name, error)
                try:
                    with file.open("rb") as handle:
                        await update.effective_message.reply_document(
                            document=handle,
                            caption=title,
                        )
                    video_sent = True
                except (BadRequest, NetworkError, TelegramError) as send_error:
                    logger.warning("Could not send video %s: %s", file.name, send_error)
                    await update.effective_message.reply_text(
                        messages["video_upload_failed"].format(title=title)
                    )
            if not video_sent:
                continue
            sent_count += 1

            audio_state, audio_file = audio_files.get(file, ("disabled", None))
            if audio_state == "no_audio":
                await update.effective_message.reply_text(
                    messages["audio_missing"].format(title=title)
                )
            elif audio_state == "failed":
                await update.effective_message.reply_text(
                    messages["audio_extract_failed"].format(title=title)
                )
            elif audio_file is not None:
                if audio_file.stat().st_size > MAX_FILE_SIZE:
                    await update.effective_message.reply_text(
                        messages["audio_too_large"].format(title=title)
                    )
                elif not cancel_event.is_set():
                    try:
                        with audio_file.open("rb") as handle:
                            await update.effective_message.reply_audio(
                                audio=handle,
                                title=title,
                            )
                        sent_count += 1
                    except (BadRequest, NetworkError, TelegramError) as error:
                        logger.warning("Could not send audio for %s: %s", file.name, error)
                        await update.effective_message.reply_text(
                            messages["audio_upload_failed"].format(title=title)
                        )
            continue

        if file.stat().st_size > MAX_FILE_SIZE:
            await update.effective_message.reply_text(messages["file_too_large"])
            continue
        try:
            with file.open("rb") as handle:
                await update.effective_message.reply_document(
                    document=handle,
                    caption=title,
                )
            sent_count += 1
        except (BadRequest, NetworkError, TelegramError) as error:
            logger.warning("Could not send %s: %s", file.name, error)

    return sent_count


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.effective_message.text or ""
    all_urls = extract_supported_urls(text)
    user_id = update.effective_user.id
    preferences = get_preferences(user_id)
    language = preferences["language"]
    if ALLOWED_USER_IDS and user_id not in ALLOWED_USER_IDS:
        await update.effective_message.reply_text(
            MESSAGES[language]["unauthorized"]
        )
        return
    quality = preferences["quality"]

    if not all_urls:
        key = "unsupported_link" if re.search(r"https?://", text, re.I) else "no_links"
        await update.effective_message.reply_text(MESSAGES[language][key])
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
        [InlineKeyboardButton(MESSAGES[language]["cancel_button"], callback_data=f"cancel:{job_id}")]
    ])

    try:
        for url in urls:
            if job["cancel_event"].is_set():
                break

            status = await update.effective_message.reply_text(
                f"⏳ {MESSAGES[language]['processing']}",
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
                    await status.edit_text(f"❌ {MESSAGES[language]['no_media']}")
                    continue

                deliverable_files = []
                for file in files:
                    if file.stat().st_size > MAX_FILE_SIZE:
                        await update.effective_message.reply_text(
                            f"⚠️ {MESSAGES[language]['file_too_large']}"
                        )
                    else:
                        deliverable_files.append(file)

                if not deliverable_files:
                    add_history(user_id, url, "too_large", 0)
                    await status.edit_text(f"⚠️ {MESSAGES[language]['file_too_large']}")
                    continue

                if job["cancel_event"].is_set():
                    raise DownloadCancelled("Download cancelled by user")
                preparing_key = (
                    "preparing" if preferences["audio_enabled"] else "preparing_media"
                )
                await status.edit_text(
                    f"🛠 {MESSAGES[language][preparing_key]}",
                    reply_markup=cancel_markup,
                )
                audio_files = await prepare_audio_files(
                    deliverable_files,
                    folder,
                    preferences["audio_enabled"],
                    job["cancel_event"],
                )

                if job["cancel_event"].is_set():
                    raise DownloadCancelled("Download cancelled by user")
                expected_uploads = len(deliverable_files) + sum(
                    1
                    for state, audio_file in audio_files.values()
                    if state == "ready"
                    and audio_file is not None
                    and audio_file.stat().st_size <= MAX_FILE_SIZE
                )
                await status.edit_text(
                    f"📤 {MESSAGES[language]['uploading'].format(count=expected_uploads)}",
                    reply_markup=cancel_markup,
                )
                sent_count = await send_media_files(
                    update,
                    deliverable_files,
                    audio_files,
                    language,
                    job["cancel_event"],
                )

                if job["cancel_event"].is_set():
                    add_history(user_id, url, "cancelled", sent_count)
                    await status.edit_text(
                        f"⛔ {MESSAGES[language]['cancelled_sent'].format(count=sent_count)}"
                    )
                    break

                if sent_count:
                    await status.edit_text(
                        f"✅ {MESSAGES[language]['completed'].format(count=sent_count)}"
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
        user = update.effective_user
        language = get_preferences(user.id)["language"] if user else "en"
        await update.effective_message.reply_text(
            f"❌ {MESSAGES[language]['unexpected_error']}"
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
        BotCommand("start", "Open the main menu"),
        BotCommand("help", "How to use the bot"),
        BotCommand("quality", "Choose quality and audio"),
        BotCommand("language", "Choose the language"),
        BotCommand("history", "View recent downloads"),
    ])
    await application.bot.set_my_commands([
        BotCommand("start", "முதன்மை பட்டியலைத் திற"),
        BotCommand("help", "பயன்பாட்டு உதவி"),
        BotCommand("quality", "தரம் மற்றும் ஆடியோவைத் தேர்வு"),
        BotCommand("language", "மொழியைத் தேர்வு"),
        BotCommand("history", "சமீபத்திய பதிவிறக்கங்கள்"),
    ], language_code="ta")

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
