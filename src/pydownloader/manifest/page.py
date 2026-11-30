r"""Manifest URLs written in the HTML of a page (spec 6.1).

A CDN signs each path for one load of the page: the URL the player already
fetched is refused to the downloader later, and the page itself carries the
address of the manifest of this session. phncdn keeps the signed master
playlist in the player JSON (``mediaMaster``, ``qualityOptions``, ``videoURL``),
so the page is asked with the same headers and cookies the browser used, and
the URLs the page gives become the recorded URLs of the row.
"""

from __future__ import annotations

import html
import re
from urllib.parse import urljoin, urlsplit

from pydownloader.util.urls import MANIFEST_EXTENSIONS, path_extension

#: A manifest URL as it is written in the page: quotes and JSON escapes cut off.
_MANIFEST_URL = re.compile(
    r"https?://[^\s\"'<>,;\\]+(?:\.m3u8|\.mpd)(?:\?[^\s\"'<>,;\\]*)?"
)


def page_manifest_urls(page_html: str, base: str) -> list[str]:
    r"""Absolute manifest URLs of a page, the master playlists first.

    A player keeps the addresses in quoted attributes and inside a JSON string,
    where ``/`` is escaped as ``\/`` and ``&`` shows as ``&amp;``; both forms are
    read. The HTML entities are expanded first, so a query that continues after
    an entity is not cut off. The address is made absolute against the page, so a
    relative path of the player is usable, and duplicates are dropped. Master
    playlists come first: the shortest path of a ``.m3u8`` URL is the master of
    the clip.
    """
    text = html.unescape(page_html.replace("\\/", "/"))
    found: list[str] = []
    for url in _MANIFEST_URL.findall(text):
        if path_extension(url) not in MANIFEST_EXTENSIONS:
            continue
        absolute = urljoin(base, url)
        if absolute not in found:
            found.append(absolute)
    found.sort(key=lambda url: (_rank(url), len(urlsplit(url).path)))
    return found


def _rank(url: str) -> int:
    """``0`` for a master playlist, ``1`` for the rest."""
    path = urlsplit(url).path.rstrip("/")
    return 0 if path.endswith("master.m3u8") else 1
