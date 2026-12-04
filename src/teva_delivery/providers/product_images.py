"""Download catalog pictures without forwarding any Konimbo credentials."""

from collections.abc import Collection
from dataclasses import dataclass

import httpx

MAX_BYTES = 4 * 1024 * 1024
IMAGE_HOSTS = frozenset(
    {
        "d3m9l0v76dty0.cloudfront.net",
        "konimbo-hybrid-files-production.s3.eu-west-1.amazonaws.com",
        "levinteva.co.il",
        "www.levinteva.co.il",
    }
)


@dataclass(frozen=True, slots=True)
class Picture:
    media_type: str
    content: bytes


def download(client: httpx.Client, source: str, extra_hosts: Collection[str]) -> Picture | None:
    try:
        url = httpx.URL(source)
        if (
            url.scheme not in {"http", "https"}
            or url.host not in IMAGE_HOSTS.union(extra_hosts)
            or url.port not in {None, 80, 443}
            or url.userinfo
        ):
            return None
        # Older catalog entries can advertise HTTP URLs for the same HTTPS assets.
        url = url.copy_with(scheme="https", port=None, fragment=None)
        with client.stream("GET", url, follow_redirects=False) as response:
            if response.status_code != 200:
                return None
            content = bytearray()
            for chunk in response.iter_bytes(chunk_size=64 * 1024):
                if len(content) + len(chunk) > MAX_BYTES:
                    return None
                content.extend(chunk)
    except httpx.HTTPError, httpx.InvalidURL:
        return None
    payload = bytes(content)
    media_type = _raster_type(payload)
    return Picture(media_type, payload) if media_type else None


def _raster_type(content: bytes) -> str | None:
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp"
    if content[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif"
    return None
