# Telegram Instagram & TikTok Downloader

A Telegram bot that downloads public Instagram posts/reels and TikTok videos using `yt-dlp`.

## Setup

1. Install Python 3.10 or newer.
2. Install dependencies:

   ```powershell
   python -m pip install -r requirements.txt
   ```

3. Create `.env` in the project directory:

   ```text
   BOT_TOKEN=your_telegram_bot_token
   COOKIEFILE=C:\path\to\cookies.txt
   PORT=10000
   ```

   When deployed as a Render Web Service, set `PORT` automatically from Render
   or leave it unset to use port `10000`. The lightweight health endpoint is
   available at `/` and returns `Bot is running!`.

   If a platform asks the downloader to sign in, you can also add the path to
   an exported Netscape-format cookies file. Do not commit that file.

   ```text
   COOKIEFILE=C:\path\to\cookies.txt
   ```

   To restrict the bot to specific Telegram user IDs, add:

   ```text
   ALLOWED_USER_IDS=123456789,987654321
   ```

   For hosting platforms that provide a public health endpoint, add:

   ```text
   SELF_PING_URL=https://your-bot.example.com/health
   ```

   The bot sends a lightweight ping every 10 minutes. If `SELF_PING_URL` is not
   set, it performs a lightweight Telegram `getMe` request instead.

   Installing `ffmpeg` is recommended for merging separate video and audio streams.

4. Run:

   ```powershell
   python bot.py
   ```

## Usage

- `/start` - Show the welcome message
- `/help` - Show usage details
- `/quality` - Choose 360p, 720p, 1080p, or best available
- `/language` - Switch between Tamil and English
- `/history` - View recent download results
- Send a public Instagram or TikTok URL
- Up to 5 URLs can be processed in one message

The bot reports download progress, downloads Instagram carousel entries when the extractor exposes them, and records local download history in `bot_history.sqlite3`. Telegram limits bot uploads to 49 MB per file. Private or restricted posts may require a valid `COOKIEFILE`. Watermark-free TikTok output is used only when the extractor provides that format.

The bot limits concurrent downloads, applies a per-user request limit, and stops stalled downloads after five minutes. Logs are written to `bot.log` with automatic rotation.
