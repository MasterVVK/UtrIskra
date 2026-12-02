"""Qwen Chat: повтор скачивания картинки с CDN (providers/image/qwen_chat.py).

    .venv/bin/python -m unittest tests.test_qwen_chat_download -v
"""
import asyncio
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402

from providers.image import qwen_chat  # noqa: E402

URL = "https://cdn.example/output/x.png?key=secret"


def http_error(status):
    request = httpx.Request("GET", URL)
    return httpx.HTTPStatusError("x", request=request, response=httpx.Response(status, request=request))


def run(outcomes):
    calls = []

    async def fake(url):
        calls.append(url)
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    with mock.patch.object(qwen_chat, "download_bytes", fake), \
         mock.patch.object(qwen_chat, "DOWNLOAD_DELAY", 0):
        try:
            return asyncio.run(qwen_chat._download_with_retries("qwen_chat", URL)), calls
        except Exception as exc:  # noqa: BLE001
            return exc, calls


class DownloadRetryTest(unittest.TestCase):
    def test_404_then_ok(self):
        with self.assertLogs(qwen_chat.logger, "WARNING") as logs:
            result, calls = run([http_error(404), http_error(404), b"png"])
        self.assertEqual(result, b"png")
        self.assertEqual(len(calls), 3)
        self.assertNotIn("secret", "\n".join(logs.output))

    def test_transport_error_and_5xx_are_retried(self):
        result, calls = run([httpx.ConnectError("reset"), http_error(502), b"png"])
        self.assertEqual(result, b"png")

    def test_403_is_not_retried(self):
        result, calls = run([http_error(403)])
        self.assertIsInstance(result, httpx.HTTPStatusError)
        self.assertEqual(len(calls), 1)

    def test_gives_up_after_limit(self):
        result, calls = run([http_error(404)] * qwen_chat.DOWNLOAD_ATTEMPTS)
        self.assertIsInstance(result, httpx.HTTPStatusError)
        self.assertEqual(len(calls), qwen_chat.DOWNLOAD_ATTEMPTS)


def png(width, height):
    from io import BytesIO

    from PIL import Image
    buffer = BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, "PNG")
    return buffer.getvalue()


FULL = png(2752, 1536)


def generate(config, link="/generated/a.png", images=None):
    """Провайдер с поддельным Qwen2API; images — что отдаёт каждое скачивание по порядку."""
    images = list(images or [FULL])
    seen = {"generations": 0}

    class FakeService:
        def __init__(self, base_url, timeout):
            seen["timeout"] = timeout

        async def generate_image(self, prompt, **kwargs):
            seen["generations"] += 1
            return link

    async def fake_download(name, url):
        seen["url"] = url
        return images.pop(0)

    from services import qwen_chat_service
    provider = qwen_chat.QwenChatProvider("qwen_chat", config)
    with mock.patch.object(qwen_chat_service, "QwenChatService", FakeService), \
         mock.patch.object(qwen_chat, "_download_with_retries", fake_download):
        try:
            seen["result"] = asyncio.run(provider.generate("p", {}))
        except Exception as exc:  # noqa: BLE001
            seen["result"] = exc
    return seen


class ProviderTest(unittest.TestCase):
    """Тайм-аут из конфига инстанса и ссылки Qwen2API: абсолютная и относительная."""

    def generate(self, config, link):
        seen = generate(config, link)
        self.assertEqual(seen["result"], FULL)
        return seen

    def test_default_timeout_and_absolute_link(self):
        seen = self.generate({"base_url": "http://localhost:3001/v1"},
                             "http://192.0.2.1:3001/generated/a.png")
        self.assertEqual(seen["timeout"], qwen_chat.DEFAULT_TIMEOUT)
        self.assertEqual(seen["url"], "http://192.0.2.1:3001/generated/a.png")

    def test_timeout_from_config_and_relative_link(self):
        seen = self.generate({"base_url": "http://localhost:3001/v1", "timeout": 600},
                             "/generated/a.png")
        self.assertEqual(seen["timeout"], 600)
        self.assertEqual(seen["url"], "http://localhost:3001/generated/a.png")


class SmallImageTest(unittest.TestCase):
    """01.12.2026: превью 806×450 вместо оригинала — рисовать заново, а не публиковать."""

    CONFIG = {"base_url": "http://localhost:3001/v1"}

    def test_full_size_is_taken_at_once(self):
        seen = generate(self.CONFIG)
        self.assertEqual(seen["result"], FULL)
        self.assertEqual(seen["generations"], 1)

    def test_thumbnail_then_full_size(self):
        with self.assertLogs(qwen_chat.logger, "WARNING") as logs:
            seen = generate(self.CONFIG, images=[png(806, 450), FULL])
        self.assertEqual(seen["result"], FULL)
        self.assertEqual(seen["generations"], 2)
        self.assertIn("806x450", "\n".join(logs.output))

    def test_thumbnail_twice_fails_instead_of_posting(self):
        with self.assertLogs(qwen_chat.logger, "WARNING"):
            seen = generate(self.CONFIG, images=[png(806, 450), png(806, 450)])
        self.assertIsInstance(seen["result"], RuntimeError)
        self.assertIn("806x450", str(seen["result"]))
        self.assertEqual(seen["generations"], 2)

    def test_broken_bytes_are_not_posted(self):
        seen = generate({**self.CONFIG, "small_image_retries": 0}, images=[b"<html>"])
        self.assertIsInstance(seen["result"], RuntimeError)
        self.assertEqual(seen["generations"], 1)

    def test_limits_from_config(self):
        seen = generate({**self.CONFIG, "min_long_side": 800, "small_image_retries": 0},
                        images=[png(806, 450)])
        self.assertEqual(seen["generations"], 1)
        self.assertIsInstance(seen["result"], bytes)


if __name__ == "__main__":
    unittest.main()
