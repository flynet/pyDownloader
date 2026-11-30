"""Registry of found sources: duplicate detection, MP4 ``Range`` merging, fragment skipping.

Spec 5.1/5.2 p.4:
  * duplicates are removed by a normalized URL (volatile query tokens are dropped);
  * the browser asks for the same MP4 file many times with ``Range`` requests,
    so requests with the same normalized URL are merged into one entry, the full
    size comes from ``Content-Range`` (``bytes 0-1/12345678``) or ``Content-Length``;
  * ``.m4s``/``.mp4`` fragments belonging to an already registered manifest do not
    appear in the list.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from itertools import count
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from pydownloader.download.http import capture_headers
from pydownloader.i18n import tr
from pydownloader.manifest.detector import Candidate, SourceKind
from pydownloader.manifest.quality import Choice
from pydownloader.util.urls import (
    MEDIA_EXTENSIONS,
    base_dir_url,
    clip_key,
    dir_prefix,
    is_windowed,
    last_segment,
    normalize_url,
    path_extension,
    path_of,
    stable_query,
    stream_key,
)

if TYPE_CHECKING:
    from pydownloader.browser.events import ResponseEvent

logger = logging.getLogger("pydownloader.registry")

MAX_PATH_LIMIT = 260
#: Segment GETs from one directory that synthesize an HLS row when no playlist was seen.
FAMILY_MIN_SEGMENTS = 3


@dataclass
class SourceEntry:
    """One row of the upper section (a card in the UI, M7)."""

    id: str
    kind: SourceKind
    url: str
    normalized: str
    title: str = ""
    page_url: str = ""
    #: Address of the still the page painted for the video (``og:image``, the
    #: poster of the player), ``""`` when the page has none. The card of a video
    #: shows it on the left of its texts; an audio source has none (spec 4.1).
    thumbnail: str = ""
    #: Headers of the request for the still: the headers of the page and the
    #: cookies of its host, so a CDN that checks where the picture is shown from
    #: answers the same way it answers the browser.
    thumbnail_headers: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    size: int | None = None
    height: int | None = None
    duration: float | None = None
    range_requests: int = 1
    skipped: bool = False
    #: ``True`` for an audio-only source: the file is saved as ``.mp3`` (spec 5.2 p.4).
    is_audio: bool = False
    #: Selected video/audio track, filled by the pipeline after the manifest is parsed.
    choice: Choice | None = None
    #: Signed URLs seen in browser traffic: path -> URL, in capture order.
    #: A CDN that signs every path individually (phncdn) rejects constructed URLs,
    #: so the downloader prefers these exact URLs. The registry shares one map
    #: between all rows of the page.
    recorded: dict[str, str] = field(default_factory=dict)
    #: The URLs of this row only, path -> URL, in capture order. ``recorded`` is
    #: shared by every row of the page, so a plan built from it would mix the
    #: segments of all streams the page has played: the family plan is built from
    #: this map, which only holds the files the registry attributed to this row.
    own: dict[str, str] = field(default_factory=dict)
    #: Every video variant of a master playlist, as chosen candidates.
    variants: list[Choice] = field(default_factory=list)
    #: Requested URL -> URL that actually answered (a recorded signed one).
    effective: dict[str, str] = field(default_factory=dict)
    #: ``True`` for an HLS row synthesized from segment GETs (playlist fetched in-page).
    family: bool = False
    #: Raw player response of a YouTube source, consumed by the download plan.
    payload: str = ""
    #: Manifest URLs read from the HTML of the page of the video, masters first.
    #: A CDN signs a path for one load of the page, so the URLs the browser played
    #: are refused later; the addresses written in the player JSON are signed for
    #: the load the downloader made itself, and those answer (spec 6.1).
    page_manifests: list[str] = field(default_factory=list)
    #: URLs the CDN refused with HTTP 4xx: the signature of such a URL is spent for
    #: this client, so a recorded one is not offered again as the signed file of a
    #: constructed path (spec 6.1).
    dead: set[str] = field(default_factory=set)
    #: Lock of the recorded maps: the sniffer thread writes the URLs it captures
    #: and the download thread writes the URLs read from the page of the video,
    #: and both read the same maps while building a plan (spec 6.1).
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    def mark_dead(self, url: str) -> None:
        """Forget a URL the CDN refused, so it is never preferred again."""
        with self.lock:
            self.dead.add(url)

    def live_own(self) -> dict[str, str]:
        """The files of this row the CDN has not refused, in capture order.

        A plan of recorded segments must not contain a URL whose signature is
        spent: the task would fail on it after the retries (spec 6.1).
        """
        with self.lock:
            dead = set(self.dead)
            return {key: value for key, value in self.own.items() if value not in dead}

    def own_snapshot(self) -> list[tuple[str, str]]:
        """A frozen copy of the files of this row, in capture order.

        The sniffer thread records new URLs while the download thread reads this
        map, and iterating a dict that grows raises ``RuntimeError``. Every lookup
        that scans the row works on this copy, never on the live dict.
        """
        with self.lock:
            return list(self.own.items())

    def record(self, url: str) -> None:
        """Remember the exact URL of a file, keyed by its path (capture order kept).

        The path, not the file name, is the key: adaptive streaming fetches the
        same segment names from the 720p and 1080p directories, and a name-only
        key would mix the resolutions.

        The URL is kept in two maps: ``recorded`` is the shared lookup of the page
        (a signed file of one row may be needed by the plan of another), ``own``
        is the list of the files of this row, and a plan is built only from it.

        A URL signed with a time window is never replaced by a single-use URL of
        the same path: phncdn answers the windowed address to the queue, and the
        address the player already fetched (``h``/``e``/``f``) answers nothing.
        """
        path_key = path_of(url)
        if path_key:
            with self.lock:
                kept = self.recorded.get(path_key)
                if kept is not None and is_windowed(kept) and not is_windowed(url):
                    return
                self.recorded[path_key] = url
                self.own[path_key] = url
            logger.debug(tr("mf_url_recorded", key=path_key, url=url))

    def recorded_url(self, url: str) -> str | None:
        """Exact signed URL for a constructed one, ``None`` when nothing was recorded.

        Only the files of this row answer. The page map (:attr:`recorded`) keeps the
        URLs of every stream the browser has played, and the file names of a CDN are
        the same for every clip (phncdn: ``index-v1-a1.m3u8``, ``init-v1-a1.mp4``),
        so a name match in the shared map gives the playlist of a clip that was
        played before: the plan of this row is built from that playlist, and the
        segments of the other video are glued into this file. A name is accepted
        only in the directory of the row, and only when it is unique there.
        """
        path_key = path_of(url)
        with self.lock:
            found = self.own.get(path_key)
            dead = set(self.dead)
        if found and found not in dead:
            return found
        snapshot = self.own_snapshot()
        if url in [value for _, value in snapshot] and url not in dead:
            return url
        # A constructed URL may differ in path encoding: accept a unique recorded
        # file of this row with the same name, in the directory it was asked for.
        name = last_segment(url)
        directory = dir_prefix(url)
        matches = [
            value
            for key, value in snapshot
            if last_segment(key) == name and dir_prefix(value) == directory and value not in dead
        ]
        matches.sort(key=lambda value: not is_windowed(value))
        return matches[0] if len(matches) == 1 else None

    def effective_url(self, requested: str) -> str:
        """URL that actually answered the last request for ``requested``.

        A recorded signed URL may have another path (a fallback playlist), and
        relative links of the body must be resolved against it, not against the
        URL that failed.
        """
        return self.effective.get(requested, requested)

    def display_size(self) -> str:
        if self.size is None:
            return ""
        mb = self.size / (1024 * 1024)
        return f"{mb:.1f} MB"

    def display_quality(self) -> str:
        """Quality of the card line: ``1080p``, ``MP3`` for an audio source (spec 4.1 p.2)."""
        if self.is_audio:
            return tr("mf_quality_mp3")
        return f"{self.height}p" if self.height else tr("mf_quality_unknown")


@dataclass
class AddResult:
    entry: SourceEntry
    is_new: bool
    merged: bool = False
    #: Text of the skip, in the language of the program; empty when the source is kept.
    reason: str = ""
    #: ``True`` when the request is a segment of a manifest already registered.
    fragment: bool = False


def _path_prefix(url: str) -> str:
    """Directory prefix of a URL, used to recognize segments of a manifest."""
    parts = urlsplit(url)
    path = parts.path
    trimmed = path.rsplit("/", 1)[0] if "/" in path else ""
    return f"{parts.scheme}://{parts.netloc}{trimmed}/"


class SourceRegistry:
    """All sources found by the sniffer, with the filters of spec 5.1 applied."""

    def __init__(self, min_mp4_size: int = 1024 * 1024) -> None:
        self.min_mp4_size = min_mp4_size
        self._entries: dict[str, SourceEntry] = {}
        self._prefixes: set[str] = set()
        #: Directory -> entry owning the files below it (signed URL recording).
        self._owners: dict[str, SourceEntry] = {}
        #: Clip (directory + stable parameters) -> entry of that clip. A feed that
        #: plays many clips from one directory needs this: the directory is the same
        #: for every clip, so it cannot tell which stream owns a file.
        self._stream_owners: dict[str, SourceEntry] = {}
        #: Group of one stream -> file name -> URL of segment GETs seen before a playlist.
        self._family: dict[str, dict[str, str]] = {}
        self._family_meta: dict[str, ResponseEvent] = {}
        #: Group of one stream -> the directory the master URL is built from.
        self._family_dir: dict[str, str] = {}
        #: Signed URLs of the whole page (path -> URL), shared by every entry: the
        #: download of one row may need a file recorded for another one (the
        #: variant the player actually fetched, a key of a nested playlist).
        self._recorded: dict[str, str] = {}
        self._counter = count(1)

    def entries(self) -> list[SourceEntry]:
        """Registration order."""
        return list(self._entries.values())

    def get(self, normalized: str) -> SourceEntry | None:
        return self._entries.get(normalized)

    def remove(self, normalized: str) -> None:
        """Drop an entry that was registered before the filters rejected it."""
        entry = self._entries.pop(normalized, None)
        if entry is None:
            return
        for directory, owner in list(self._owners.items()):
            if owner is entry:
                del self._owners[directory]
        for clip, owner in list(self._stream_owners.items()):
            if owner is entry:
                del self._stream_owners[clip]

    def clip_owner(self, url: str) -> SourceEntry | None:
        """Entry of the clip this URL belongs to, by directory and stable parameters.

        The directory is not enough on a feed page: every clip of the feed is served
        from the same CDN folder, and the files of the clip that played first are
        recorded under the same names. Only the parameters that name the clip tell
        the streams apart (spec 5.1).
        """
        return self._stream_owners.get(clip_key(url))

    def is_fragment_of_known(self, url: str) -> bool:
        """A segment of an already registered manifest (``.m4s``/``.mp4`` under its directory)."""
        if _path_prefix(url) in self._prefixes:
            return True
        # A variant lives in a subdirectory of the master (phncdn: 720P_.../),
        # so the owners are searched up the path.
        return self.owner_for(url) is not None

    def add_manifest(self, candidate: Candidate) -> AddResult:
        """Register an HLS/DASH manifest and remember its directory prefix."""
        normalized = normalize_url(candidate.url)
        existing = self._entries.get(normalized)
        if existing:
            return AddResult(entry=existing, is_new=False)
        if candidate.kind == "hls":
            # A playlist in a directory already owned by a stream (the media
            # playlist next to the master, a variant of it, an audio track) is a
            # part of it, not a second row: its URL is recorded for the
            # downloader instead. A clip of a feed that lives in the same folder
            # as the stream that played before is a second row: the parameters
            # that name the clip answer first.
            owner = self.clip_owner(candidate.url) or self.owner_for(candidate.url)
            if owner is not None:
                owner.record(candidate.url)
                logger.debug(tr("mf_playlist_owned", url=candidate.url, owner=owner.url))
                return AddResult(
                    entry=owner,
                    is_new=False,
                    reason=tr("mf_reason_playlist"),
                )
        entry = self._entry(candidate, normalized)
        self._entries[normalized] = entry
        self._prefixes.add(_path_prefix(candidate.url))
        self._prefixes.add(base_dir_url(candidate.url))
        self._owners[_path_prefix(candidate.url)] = entry
        self._stream_owners.setdefault(clip_key(candidate.url), entry)
        self.adopt_pending(candidate.url, entry)
        logger.debug(tr("mf_new_manifest", kind=candidate.kind, url=candidate.url))
        return AddResult(entry=entry, is_new=True)

    def add_mp4(self, candidate: Candidate) -> AddResult:
        """Register a direct MP4, merging repeated ``Range`` requests of the same file.

        Returns ``is_new=False`` when the request is a duplicate, ``merged=True``
        when it is a new ``Range`` of an already known file.
        """
        normalized = normalize_url(candidate.url)
        existing = self._entries.get(normalized)
        size = candidate.content_length
        if existing:
            if size is not None and existing.size is not None:
                existing.size = max(existing.size, size)
            elif size is not None:
                existing.size = size
            existing.range_requests += 1
            return AddResult(entry=existing, is_new=False, merged=True)
        if self.is_fragment_of_known(candidate.url):
            return AddResult(
                entry=SourceEntry(id="", kind="mp4", url=candidate.url, normalized=normalized),
                is_new=False,
                reason=tr("mf_reason_fragment"),
                fragment=True,
            )
        if size is not None and size < self.min_mp4_size:
            return AddResult(
                entry=SourceEntry(id="", kind="mp4", url=candidate.url, normalized=normalized),
                is_new=False,
                reason=tr("mf_reason_small_file"),
            )
        entry = self._entry(candidate, normalized)
        entry.size = size
        self._entries[normalized] = entry
        return AddResult(entry=entry, is_new=True)

    def add(self, candidate: Candidate) -> AddResult:
        """Register any candidate, dispatching on its kind."""
        if candidate.kind == "mp4":
            return self.add_mp4(candidate)
        return self.add_manifest(candidate)

    def remember_prefix(self, url: str, entry: SourceEntry | None = None) -> None:
        """Remember the directory of a manifest parsed from a playlist."""
        prefix = _path_prefix(url)
        self._prefixes.add(prefix)
        self._prefixes.add(base_dir_url(url))
        if entry is not None:
            self._owners[prefix] = entry
            self._stream_owners.setdefault(clip_key(url), entry)
            self.adopt_pending(url, entry)

    def adopt_pending(self, url: str, entry: SourceEntry) -> None:
        """Attach the URLs seen before the entry was registered to its recorded map.

        The groups of this clip are adopted: the segments the browser fetched before
        the playlist arrived belong to the stream that the parameters of ``url``
        name, not to the other clips of the same folder.
        """
        clip = clip_key(url)
        self._stream_owners.setdefault(clip, entry)
        for key in list(self._family):
            if clip_key(next(iter(self._family[key].values()))) != clip:
                continue
            pending = self._family.pop(key)
            for value in pending.values():
                entry.record(value)
            self._family_meta.pop(key, None)
            self._family_dir.pop(key, None)

    def owner_for(self, url: str) -> SourceEntry | None:
        """Entry owning the directory of a URL, searching the parent directories.

        A feed plays many clips from one CDN folder: the clips share the directory
        and the file names, and the stable parameters of the URL are what tells them
        apart. When the URL names its clip and the entry names its own, the directory
        is not enough, and the entry of another clip is not an owner (spec 5.1).
        """
        parts = urlsplit(url)
        stable = stable_query(url)
        path = parts.path
        while "/" in path:
            path = path.rsplit("/", 1)[0]
            owner = self._owners.get(f"{parts.scheme}://{parts.netloc}{path}/")
            if owner is None:
                continue
            owner_stable = stable_query(owner.url)
            if stable and owner_stable and owner_stable != stable:
                continue
            return owner
        return None

    def add_custom(
        self,
        *,
        kind: SourceKind,
        url: str,
        normalized: str,
        title: str = "",
        page_url: str = "",
        headers: dict[str, str] | None = None,
        height: int | None = None,
        duration: float | None = None,
        payload: str = "",
        family: bool = False,
        thumbnail: str = "",
    ) -> AddResult:
        """Register an entry built outside the classifier (YouTube, segment family)."""
        existing = self._entries.get(normalized)
        if existing is not None:
            return AddResult(entry=existing, is_new=False)
        entry = SourceEntry(
            id=f"s{next(self._counter)}",
            kind=kind,
            url=url,
            normalized=normalized,
            title=title,
            page_url=page_url,
            thumbnail=thumbnail,
            headers=dict(headers or {}),
            height=height,
            duration=duration,
            payload=payload,
            family=family,
            recorded=self._recorded,
        )
        self._entries[normalized] = entry
        return AddResult(entry=entry, is_new=True)

    def note_response(self, event: ResponseEvent) -> None:
        """Record the exact URL of every manifest/segment/key request in browser traffic.

        Only recording happens here: an entry can be synthesized later by
        :meth:`synthesize_families`, once the manifest events of the same burst
        have been processed (otherwise a playlist and its segments would produce
        two rows for one stream).
        """
        if event.status >= 400 or not event.url:
            return
        url = event.url
        ext = path_extension(url)
        name = last_segment(url)
        owner = self.clip_owner(url) or self.owner_for(url)
        media = ext in MEDIA_EXTENSIONS or ext in {".key", ".m3u8", ".mpd"}
        if not media:
            return
        if owner is not None:
            owner.record(url)
            return
        # No entry owns this clip yet: keep the URL until a playlist appears
        # (adopted by the entry) or until enough segments synthesize a family. The
        # group is the clip, not the folder: a feed serves every clip from one
        # directory, and the files of the clip that played first are not this clip's.
        key = stream_key(url)
        self._family.setdefault(key, {})[name] = url
        self._family_meta.setdefault(key, event)
        self._family_dir.setdefault(key, _path_prefix(url))
        logger.debug(tr("mf_segment_before_manifest", dir=_path_prefix(url), url=url))

    def synthesize_families(self) -> list[SourceEntry]:
        """Turn groups of segment GETs into HLS entries.

        hls.js fetches the playlist in-page, so Playwright sees only the segment
        requests. Three segments of one clip are enough to know that a stream
        exists; the recorded URLs are the download plan (init first).
        """
        created: list[SourceEntry] = []
        for key, seen in list(self._family.items()):
            media = [url for url in seen.values() if path_extension(url) in MEDIA_EXTENSIONS]
            if len(media) < FAMILY_MIN_SEGMENTS:
                continue
            owner = self.clip_owner(media[0]) or self.owner_for(media[0])
            directory = self._family_dir.get(key) or dir_prefix(media[0])
            if owner is not None:
                for url in seen.values():
                    owner.record(url)
                self._drop_family(key)
                continue
            event = self._family_meta.get(key)
            if event is None:
                continue
            last = media[-1]
            query = urlsplit(last).query
            master = f"{directory}index-v1-a1.m3u8" + (f"?{query}" if query else "")
            headers = capture_headers(event.request_headers, event.page_url)
            result = self.add_custom(
                kind="hls",
                url=master,
                normalized=normalize_url(master),
                title=event.page_title,
                page_url=event.page_url,
                headers=headers,
                family=True,
            )
            entry = result.entry
            if result.is_new:
                for url in seen.values():
                    entry.record(url)
                created.append(entry)
            self._owners[directory] = entry
            self._stream_owners[clip_key(last)] = entry
            self._prefixes.add(directory)
            self._drop_family(key)
        return created

    def _drop_family(self, key: str) -> None:
        """Forget a group of segments once it is a row or belongs to one."""
        for mapping in (self._family, self._family_meta, self._family_dir):
            mapping.pop(key, None)

    def _entry(self, candidate: Candidate, normalized: str) -> SourceEntry:
        return SourceEntry(
            id=f"s{next(self._counter)}",
            kind=candidate.kind,
            url=candidate.url,
            normalized=normalized,
            title=candidate.page_title,
            page_url=candidate.page_url,
            headers=dict(candidate.headers),
            size=candidate.content_length,
            recorded=self._recorded,
        )
