"""Newest released controller firmware, read from a small public file.

The controller doesn't know when newer firmware exists, so the integration looks it up in
``firmware.json`` at the root of its own GitHub repository. The request is a plain download:
nothing about the controller or the installation is sent.

Each entry names a version and its release notes, and may name an image to install. Without
an image the integration only announces the version. The SHA-256 in the file guards the
download; whether the image is genuine and built for this board is checked by the controller,
which refuses anything ATOM hasn't signed.

Free of Home Assistant imports, like api.py, so tests/test_firmware.py can run it on its own.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Final

import aiohttp

FEED_URL: Final = (
    "https://raw.githubusercontent.com/Joshua-Barr/ATOM-Oxygen-Home-Assistant/main/firmware.json"
)
FEED_SCHEMA: Final = 1
MAX_FEED_BYTES: Final = 64 * 1024
MAX_IMAGE_BYTES: Final = 3 * 1024 * 1024  # the controller's own limit
FEED_TIMEOUT = aiohttp.ClientTimeout(total=20)
IMAGE_TIMEOUT = aiohttp.ClientTimeout(total=300)

# Firmware that predates the "board" field in /api/system only ever ran on this board.
DEFAULT_BOARD: Final = "oxygen"

_VERSION = re.compile(r"\d+\.\d+\.\d+")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_IMAGE_MAGIC = 0xE9  # first byte of every ESP32 firmware image


class FirmwareFeedError(Exception):
    """The file or an image couldn't be downloaded, or isn't what it should be."""


@dataclass(frozen=True)
class FirmwareImage:
    url: str
    sha256: str


@dataclass(frozen=True)
class FirmwareRelease:
    version: str
    url: str
    summary: str | None = None
    image: FirmwareImage | None = None


def parse_feed(raw: Any) -> dict[str, FirmwareRelease]:
    """Validate the file and return the newest release per board."""
    if not isinstance(raw, dict) or raw.get("schema") != FEED_SCHEMA:
        raise FirmwareFeedError("unknown file format")
    boards = raw.get("boards")
    if not isinstance(boards, dict):
        raise FirmwareFeedError("no boards listed")

    releases: dict[str, FirmwareRelease] = {}
    for board, item in boards.items():
        if not isinstance(item, dict):
            raise FirmwareFeedError(f"{board}: not an object")
        version, url, summary = item.get("version"), item.get("url"), item.get("summary")
        if not isinstance(version, str) or not _VERSION.fullmatch(version):
            raise FirmwareFeedError(f"{board}: version must look like 1.2.3")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise FirmwareFeedError(f"{board}: url must start with https://")
        if summary is not None and not isinstance(summary, str):
            raise FirmwareFeedError(f"{board}: summary must be text")
        releases[board] = FirmwareRelease(
            version, url, summary or None, _parse_image(board, item.get("image"))
        )
    return releases


def _parse_image(board: str, item: Any) -> FirmwareImage | None:
    if item is None:
        return None
    if not isinstance(item, dict):
        raise FirmwareFeedError(f"{board}: image is not an object")
    url, sha256 = item.get("url"), item.get("sha256")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise FirmwareFeedError(f"{board}: image url must start with https://")
    if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
        raise FirmwareFeedError(f"{board}: image sha256 must be 64 lowercase hex digits")
    return FirmwareImage(url, sha256)


async def fetch_feed(session: aiohttp.ClientSession) -> dict[str, FirmwareRelease]:
    """Download and validate the file."""
    try:
        # GitHub serves the file as text/plain, so resp.json() would refuse it.
        return parse_feed(
            json.loads(await _download(session, FEED_URL, FEED_TIMEOUT, MAX_FEED_BYTES))
        )
    except ValueError as err:
        raise FirmwareFeedError(str(err)) from err


async def fetch_image(session: aiohttp.ClientSession, image: FirmwareImage) -> bytes:
    """Download a firmware image and check it against the published SHA-256."""
    data = await _download(session, image.url, IMAGE_TIMEOUT, MAX_IMAGE_BYTES)
    if hashlib.sha256(data).hexdigest() != image.sha256:
        raise FirmwareFeedError("the downloaded file doesn't match its checksum")
    if data[0] != _IMAGE_MAGIC:
        raise FirmwareFeedError("the downloaded file isn't a firmware image")
    return data


async def _download(
    session: aiohttp.ClientSession, url: str, timeout: aiohttp.ClientTimeout, limit: int
) -> bytes:
    data = bytearray()
    try:
        async with session.get(url, timeout=timeout) as resp:
            resp.raise_for_status()
            async for chunk in resp.content.iter_chunked(64 * 1024):
                data += chunk
                if len(data) > limit:
                    raise FirmwareFeedError("the file is too large")
    except (aiohttp.ClientError, TimeoutError) as err:
        raise FirmwareFeedError(str(err) or type(err).__name__) from err
    if not data:
        raise FirmwareFeedError("the file is empty")
    return bytes(data)
