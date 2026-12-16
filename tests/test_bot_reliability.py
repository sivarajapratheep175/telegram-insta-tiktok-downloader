import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import bot


class DownloadReliabilityTests(unittest.IsolatedAsyncioTestCase):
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


if __name__ == "__main__":
    unittest.main()
