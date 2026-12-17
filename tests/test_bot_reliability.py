import asyncio
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import bot


class DownloadReliabilityTests(unittest.IsolatedAsyncioTestCase):
    def test_quality_keyboard_marks_current_quality_audio_and_back(self):
        markup = bot.quality_keyboard(
            {
                "quality": "720",
                "audio_enabled": False,
            },
            "en",
        )
        labels = [button.text for row in markup.inline_keyboard for button in row]
        callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]

        self.assertIn("✓ 720p", labels)
        self.assertIn("Audio: Off ✓", labels)
        self.assertEqual(callbacks[-1], "menu:home")

    def test_language_catalogs_have_matching_keys_and_local_history_time(self):
        self.assertEqual(set(bot.MESSAGES["en"]), set(bot.MESSAGES["ta"]))
        self.assertEqual(
            bot.format_history_time("2026-01-01 00:00:00"),
            "01 Jan, 05:30 AM",
        )

    def test_history_includes_platform_status_local_time_and_link(self):
        url = "https://www.instagram.com/reel/example/"
        with tempfile.TemporaryDirectory() as folder, patch.object(
            bot,
            "HISTORY_DB",
            Path(folder) / "history.sqlite3",
        ):
            bot.init_database()
            bot.add_history(123, url, "success", 2)

            english_history = bot.history_view(123, "en")
            tamil_history = bot.history_view(123, "ta")

        self.assertIn("Instagram", english_history)
        self.assertIn("Completed", english_history)
        self.assertIn(url, english_history)
        self.assertIn("முடிந்தது", tamil_history)

    def test_existing_preferences_migrate_audio_enabled_without_data_loss(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / "legacy.sqlite3"
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute(
                    """
                    CREATE TABLE preferences (
                        user_id INTEGER PRIMARY KEY,
                        language TEXT NOT NULL DEFAULT 'en',
                        quality TEXT NOT NULL DEFAULT 'best'
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO preferences (user_id, language, quality) "
                    "VALUES (123, 'ta', '720')"
                )

            with patch.object(bot, "HISTORY_DB", database):
                bot.init_database()
                preferences = bot.get_preferences(123)
                self.assertEqual(preferences, {
                    "language": "ta",
                    "quality": "720",
                    "audio_enabled": True,
                })
                bot.set_preference(123, "audio_enabled", False)
                self.assertFalse(bot.get_preferences(123)["audio_enabled"])

    def test_audio_extraction_creates_mp3_and_detects_missing_track(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with_audio = root / "with_audio.mp4"
            generated_audio = subprocess.run(
                [
                    bot.FFMPEG_EXECUTABLE,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=1000:duration=1",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "64k",
                    "-f",
                    "mp4",
                    str(with_audio),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(generated_audio.returncode, 0, generated_audio.stderr)
            mp3 = bot.extract_audio_mp3(with_audio, folder, threading.Event())
            self.assertEqual(mp3.suffix, ".mp3")
            self.assertGreater(mp3.stat().st_size, 0)

            silent_video = root / "silent.mkv"
            generated_silent = subprocess.run(
                [
                    bot.FFMPEG_EXECUTABLE,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=black:s=64x64:d=1",
                    "-an",
                    "-c:v",
                    "mpeg4",
                    str(silent_video),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(generated_silent.returncode, 0, generated_silent.stderr)
            with self.assertRaises(bot.NoAudioTrack):
                bot.extract_audio_mp3(silent_video, folder, threading.Event())

    def test_secret_cookie_file_is_copied_into_writable_download_folder(self):
        captured_options = {}

        class FakeYoutubeDL:
            def __init__(self, options):
                captured_options.update(options)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def extract_info(self, url, download):
                return {}

        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            secret_cookie = root_path / "secret-cookie.txt"
            download_folder = root_path / "download"
            download_folder.mkdir()
            cookie_contents = "# Netscape HTTP Cookie File\nexample.com\tTRUE\t/\tFALSE\t0\tname\tvalue\n"
            secret_cookie.write_text(cookie_contents, encoding="utf-8")

            with patch.object(bot, "COOKIEFILE", str(secret_cookie)), patch.object(
                bot.yt_dlp,
                "YoutubeDL",
                FakeYoutubeDL,
            ):
                bot.download_media(
                    "https://www.instagram.com/reel/example/",
                    str(download_folder),
                )

            copied_cookie = Path(captured_options["cookiefile"])
            self.assertEqual(copied_cookie.parent, download_folder)
            self.assertNotEqual(copied_cookie, secret_cookie)
            self.assertEqual(copied_cookie.read_text(encoding="utf-8"), cookie_contents)
            with copied_cookie.open("a", encoding="utf-8") as cookie_file:
                cookie_file.write("# writable copy\n")
            self.assertEqual(secret_cookie.read_text(encoding="utf-8"), cookie_contents)

    def test_download_options_support_vertical_quality_and_unicode_titles(self):
        captured_options = {}

        class FakeYoutubeDL:
            def __init__(self, options):
                captured_options.update(options)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def extract_info(self, url, download):
                return {}

        expected_sorts = {
            "360": ["res:360", "vcodec:h264"],
            "720": ["res:720", "vcodec:h264"],
            "1080": ["res:1080", "vcodec:h264"],
            "best": ["res", "vcodec:h264"],
        }
        with tempfile.TemporaryDirectory() as folder, patch.object(
            bot.yt_dlp,
            "YoutubeDL",
            FakeYoutubeDL,
        ):
            for quality, expected_sort in expected_sorts.items():
                bot.download_media(
                    "https://www.tiktok.com/@user/video/1",
                    folder,
                    quality=quality,
                )
                self.assertEqual(captured_options["format"], "bv*+ba/b/all")
                self.assertEqual(captured_options["format_sort"], expected_sort)

        self.assertFalse(captured_options["restrictfilenames"])
        self.assertTrue(captured_options["windowsfilenames"])

    def test_download_format_selector_accepts_instagram_photo_posts(self):
        captured_options = {}

        class FakeYoutubeDL:
            def __init__(self, options):
                captured_options.update(options)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def extract_info(self, url, download):
                return {}

        with tempfile.TemporaryDirectory() as folder, patch.object(
            bot.yt_dlp,
            "YoutubeDL",
            FakeYoutubeDL,
        ):
            bot.download_media(
                "https://www.instagram.com/p/example/",
                folder,
            )

        photo_format = {
            "format_id": "image",
            "ext": "jpg",
            "url": "https://example.invalid/photo.jpg",
            "vcodec": "none",
            "acodec": "none",
            "width": 1080,
            "height": 1080,
            "filesize": 100000,
        }
        with bot.yt_dlp.YoutubeDL({"quiet": True}) as ydl:
            selected = list(
                ydl.build_format_selector(captured_options["format"])({
                    "id": "photo-post",
                    "title": "Photo",
                    "formats": [photo_format],
                    "incomplete_formats": [],
                })
            )

        self.assertEqual([item["format_id"] for item in selected], ["image"])

    def test_extract_keeps_links_beyond_per_message_limit(self):
        message = " ".join(
            f"https://www.tiktok.com/@user/video/{index}"
            for index in range(7)
        )

        urls = bot.extract_supported_urls(message)

        self.assertEqual(len(urls), 7)
        self.assertEqual(len(urls[:bot.MAX_MESSAGE_LINKS]), 5)

    def test_rate_limit_reports_remaining_wait(self):
        user_id = 701234567
        bot.recent_user_requests.pop(user_id, None)

        with patch("bot.time.monotonic", side_effect=[100, 100, 100, 100, 100, 110]):
            for _ in range(bot.RATE_LIMIT_REQUESTS):
                self.assertEqual(bot.rate_limit_retry_after(user_id), 0)
            self.assertEqual(bot.rate_limit_retry_after(user_id), 50)

        bot.recent_user_requests.pop(user_id, None)

    async def test_cancel_while_waiting_for_download_slot(self):
        await bot.download_semaphore.acquire()
        job = {
            "cancel_event": threading.Event(),
            "cancel_async": asyncio.Event(),
            "user_cancelled": False,
        }

        class FakeStatus:
            async def edit_text(self, *args, **kwargs):
                return None

        try:
            task = asyncio.create_task(
                bot.download_attempt(
                    "https://www.tiktok.com/@user/video/1",
                    tempfile.gettempdir(),
                    "best",
                    {"percent": 0},
                    job,
                    FakeStatus(),
                    "en",
                    "test-job",
                )
            )
            await asyncio.sleep(0)
            job["cancel_event"].set()
            job["cancel_async"].set()

            with self.assertRaises(bot.DownloadCancelled):
                await task
        finally:
            bot.download_semaphore.release()

    async def test_size_error_retries_through_shared_attempt(self):
        calls = []

        async def fake_attempt(url, folder, quality, progress, job, status, language, job_id):
            calls.append((quality, job))
            if len(calls) == 1:
                raise RuntimeError("File is larger than max-filesize")
            return [Path(folder) / "smaller.mp4"]

        class FakeStatus:
            async def edit_text(self, *args, **kwargs):
                return None

        job = {
            "cancel_event": threading.Event(),
            "cancel_async": asyncio.Event(),
            "user_cancelled": False,
        }
        with tempfile.TemporaryDirectory() as folder, patch.object(
            bot,
            "download_attempt",
            new=fake_attempt,
        ):
            files = await bot.download_with_size_fallback(
                "https://www.tiktok.com/@user/video/1",
                folder,
                "1080",
                {"percent": 0},
                job,
                FakeStatus(),
                "en",
                "test-job",
            )

        self.assertEqual([quality for quality, _ in calls], ["1080", "360"])
        self.assertTrue(all(attempt_job is job for _, attempt_job in calls))
        self.assertEqual(files[0].name, "smaller.mp4")

    async def test_oversized_download_retries_at_360p(self):
        calls = []

        async def fake_attempt(url, folder, quality, progress, job, status, language, job_id):
            calls.append(quality)
            output = Path(folder) / "video.mp4"
            output.parent.mkdir(parents=True, exist_ok=True)
            if quality == "1080":
                with output.open("wb") as file:
                    file.seek(bot.MAX_FILE_SIZE)
                    file.write(b"x")
            else:
                output.write_bytes(b"small video")
            return [output]

        class FakeStatus:
            async def edit_text(self, *args, **kwargs):
                return None

        job = {
            "cancel_event": threading.Event(),
            "cancel_async": asyncio.Event(),
            "user_cancelled": False,
        }
        with tempfile.TemporaryDirectory() as folder, patch.object(
            bot,
            "download_attempt",
            new=fake_attempt,
        ):
            files = await bot.download_with_size_fallback(
                "https://www.tiktok.com/@user/video/1",
                folder,
                "1080",
                {"percent": 0},
                job,
                FakeStatus(),
                "en",
                "test-job",
            )
            final_size = files[0].stat().st_size

        self.assertEqual(calls, ["1080", "360"])
        self.assertEqual(final_size, len(b"small video"))

    async def test_missing_files_retries_at_360p(self):
        calls = []

        async def fake_attempt(url, folder, quality, progress, job, status, language, job_id):
            calls.append(quality)
            output = Path(folder) / "video.mp4"
            if quality == "1080":
                return []
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b"small video")
            return [output]

        class FakeStatus:
            async def edit_text(self, *args, **kwargs):
                return None

        job = {
            "cancel_event": threading.Event(),
            "cancel_async": asyncio.Event(),
            "user_cancelled": False,
        }
        with tempfile.TemporaryDirectory() as folder, patch.object(
            bot,
            "download_attempt",
            new=fake_attempt,
        ):
            files = await bot.download_with_size_fallback(
                "https://www.tiktok.com/@user/video/1",
                folder,
                "1080",
                {"percent": 0},
                job,
                FakeStatus(),
                "en",
                "test-job",
            )

        self.assertEqual(calls, ["1080", "360"])
        self.assertEqual(files[0].name, "video.mp4")


if __name__ == "__main__":
    unittest.main()
