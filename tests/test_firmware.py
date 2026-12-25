"""firmware.py: the published firmware.json and how downloads of it are handled.

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import sys
import unittest

import aiohttp
from aiohttp import web

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Load firmware.py directly — importing the package would pull in homeassistant.
_spec = importlib.util.spec_from_file_location(
    "atom_firmware", ROOT / "custom_components" / "atom_irrigation" / "firmware.py"
)
firmware = importlib.util.module_from_spec(_spec)
sys.modules["atom_firmware"] = firmware  # dataclasses look the module up by name
_spec.loader.exec_module(firmware)  # type: ignore[union-attr]

IMAGE = b"\xe9" + b"firmware" * 1000
GOOD_IMAGE = {"url": "https://example.com/fw.bin", "sha256": hashlib.sha256(IMAGE).hexdigest()}
GOOD = {"version": "1.2.3", "url": "https://example.com/notes", "summary": "Fixes"}


def feed(**changes):
    return {"schema": 1, "boards": {"oxygen": {**GOOD, **changes}}}


class PublishedFileTests(unittest.TestCase):
    def test_published_file_is_valid(self):
        raw = json.loads((ROOT / "firmware.json").read_text(encoding="utf-8"))
        self.assertIn(firmware.DEFAULT_BOARD, firmware.parse_feed(raw))


class ParseTests(unittest.TestCase):
    def test_reads_a_release(self):
        self.assertEqual(
            firmware.parse_feed(feed()),
            {"oxygen": firmware.FirmwareRelease("1.2.3", "https://example.com/notes", "Fixes")},
        )

    def test_summary_is_optional(self):
        self.assertIsNone(firmware.parse_feed(feed(summary=None))["oxygen"].summary)
        self.assertIsNone(firmware.parse_feed(feed(summary=""))["oxygen"].summary)

    def test_image_is_optional(self):
        self.assertIsNone(firmware.parse_feed(feed())["oxygen"].image)
        self.assertEqual(
            firmware.parse_feed(feed(image=GOOD_IMAGE))["oxygen"].image,
            firmware.FirmwareImage(**GOOD_IMAGE),
        )

    def test_rejects_bad_files(self):
        bad = {
            "not an object": [],
            "newer format": {**feed(), "schema": 2},
            "no boards": {"schema": 1},
            "board is text": {"schema": 1, "boards": {"oxygen": "1.2.3"}},
            "version with v": feed(version="v1.2.3"),
            "short version": feed(version="1.2"),
            "version is a number": feed(version=1.2),
            "no version": feed(version=None),
            "http link": feed(url="http://example.com"),
            "script link": feed(url="javascript:alert(1)"),
            "summary is a list": feed(summary=["a"]),
            "image is text": feed(image="https://example.com/fw.bin"),
            "http image": feed(image={**GOOD_IMAGE, "url": "http://example.com/fw.bin"}),
            "image without checksum": feed(image={"url": GOOD_IMAGE["url"]}),
            "short checksum": feed(image={**GOOD_IMAGE, "sha256": "abc"}),
        }
        for name, raw in bad.items():
            with self.subTest(name), self.assertRaises(firmware.FirmwareFeedError):
                firmware.parse_feed(raw)


class FetchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reply = lambda: web.Response(text=json.dumps(feed()))  # text/plain, like GitHub

        async def handler(_req):
            return self.reply()

        app = web.Application()
        app.router.add_get("/firmware.json", handler)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self._url, firmware.FEED_URL = firmware.FEED_URL, f"http://127.0.0.1:{port}/firmware.json"
        self.session = aiohttp.ClientSession()

    async def asyncTearDown(self):
        firmware.FEED_URL = self._url
        await self.session.close()
        await self.runner.cleanup()

    async def test_download(self):
        self.assertEqual((await firmware.fetch_feed(self.session))["oxygen"].version, "1.2.3")

    async def test_failures_raise_one_error_type(self):
        replies = {
            "missing": lambda: web.Response(status=404),
            "server error": lambda: web.Response(status=500),
            "not JSON": lambda: web.Response(text="<html>"),
            "not text": lambda: web.Response(body=b"\xff\xfe\x00"),
            "too large": lambda: web.Response(text=" " * (firmware.MAX_FEED_BYTES + 1)),
        }
        for name, reply in replies.items():
            self.reply = reply
            with self.subTest(name), self.assertRaises(firmware.FirmwareFeedError):
                await firmware.fetch_feed(self.session)

    async def test_image_download(self):
        def image(data):
            return firmware.FirmwareImage(firmware.FEED_URL, hashlib.sha256(data).hexdigest())

        self.reply = lambda: web.Response(body=IMAGE)
        self.assertEqual(await firmware.fetch_image(self.session, image(IMAGE)), IMAGE)

        huge = b"\xe9" * (firmware.MAX_IMAGE_BYTES + 1)
        for name, served, expected in (
            ("wrong checksum", IMAGE, image(b"something else")),
            ("not firmware", b"<html>", image(b"<html>")),
            ("empty", b"", image(b"")),
            ("too large", huge, image(huge)),
        ):
            self.reply = lambda served=served: web.Response(body=served)
            with self.subTest(name), self.assertRaises(firmware.FirmwareFeedError):
                await firmware.fetch_image(self.session, expected)

    async def test_no_connection(self):
        await self.runner.cleanup()
        with self.assertRaises(firmware.FirmwareFeedError):
            await firmware.fetch_feed(self.session)


if __name__ == "__main__":
    unittest.main()
