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

   `imageio-ffmpeg` is installed from `requirements.txt` and supplies FFmpeg for merging separate video and audio streams.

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

The Quality menu also toggles separate MP3 audio delivery (on by default). For each downloaded video, the bot extracts audio from that same file with the bundled FFmpeg binary and sends the video followed by its MP3. Instagram photo posts and carousel photos are sent as images; each carousel video gets its own audio extraction. Missing audio tracks or MP3s over Telegram's 49 MB limit are reported without blocking video delivery.

The bot reports download progress, downloads Instagram carousel entries when the extractor exposes them, and records local download history in `bot_history.sqlite3` with Asia/Colombo timestamps. Telegram limits each upload to 49 MB. Private or restricted posts may require a valid `COOKIEFILE`. Watermark-free TikTok output is used only when the extractor provides that format.

The bot limits concurrent downloads, applies a per-user request limit, and stops stalled downloads after five minutes. Logs are written to `bot.log` with automatic rotation.

## Deploying on Render

1. Push this project to GitHub. In the Render Dashboard, choose **New + → Web Service** and connect the repository. Do not select **Background Worker**.
2. Configure the service:
   - **Runtime:** Python
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python bot.py`
3. Under **Environment → Add Environment Variable**, add the values you need:

   | Key | Value |
   | --- | --- |
   | `BOT_TOKEN` | The Telegram bot token from BotFather |
   | `ALLOWED_USER_IDS` | Allowed Telegram user IDs, e.g. `123456789,987654321` |
   | `COOKIEFILE` | Full path to the cookies Secret File, if used |

   Render sets `PORT` automatically, so do not set it manually. The bot starts its health endpoint (`/`) on that port.
4. If Instagram cookies are required, do not commit the Netscape-format cookies file to GitHub. Add it under Render **Secret Files**, then set `COOKIEFILE` to its mount path. Before each download, the bot copies that read-only secret into the download's temporary writable folder and gives the copy to yt-dlp. The temporary copy is removed with the download files. Restrict access with `ALLOWED_USER_IDS` when using account cookies.
5. Select **Create Web Service** to deploy. Check the deploy logs for `Application started` and `Health server listening on port ...`. Opening the Render service URL should show `Bot is running!`.

Run only one active polling instance for a Telegram bot token: set the Render instance count to one and do not run `bot.py` on a laptop or another host at the same time. Multiple `getUpdates` pollers for the same token cause Telegram `Conflict` errors.

Do not upload `.env` to Render or commit it to Git. Store secrets only in the Dashboard's Environment Variables or Secret Files. Free Web Services may spin down after inactivity; the HTTP health endpoint alone does not guarantee 24/7 uptime. Check Render's current free-tier terms and limits when choosing a plan.
