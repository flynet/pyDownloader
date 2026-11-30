"""Running one download task (spec 6.2), Qt-free so it is testable.

The task is: parse the manifest of the source, build the plan, download the
segments in parallel, run FFmpeg, move the result to the destination folder
and delete the temporary directory. Cancellation stops the download and
removes the temporary files.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from pydownloader.config.settings import DEFAULT_MP3_BITRATE, DEFAULT_TARGET_HEIGHT
from pydownloader.dash.models import DashRepresentation
from pydownloader.dash.parser import ManifestParseError, parse_mpd
from pydownloader.download.engine import (
    MAX_PARALLEL,
    CancelledError,
    DownloadError,
    FetchBytes,
    Sleep,
    Task,
    cleanup_tmp,
    download_plan,
)
from pydownloader.download.plan import StreamId, build_plan, plan_family, plan_hls, plan_mp4
from pydownloader.ffmpeg.locate import Ffmpeg
from pydownloader.ffmpeg.mux import assemble, copy_single, to_mp3
from pydownloader.hls.models import Playlist
from pydownloader.hls.parser import PlaylistParseError, parse_playlist
from pydownloader.i18n import tr
from pydownloader.manifest.drm import detect_dash, detect_hls
from pydownloader.manifest.quality import Choice, best_variant
from pydownloader.manifest.registry import SourceEntry
from pydownloader.util.filenames import unique_path
from pydownloader.util.urls import (
    MEDIA_EXTENSIONS,
    dir_prefix,
    height_of_url,
    is_windowed,
    path_extension,
)
from pydownloader.youtube.downloader import YoutubeError, youtube_plan

FetchText = Callable[[str, dict[str, str]], str | None]
Progress = Callable[[int, int], None]
Log = Callable[[str], None]

#: The directory of segments inside the download folder (spec 6.2 p.2).
TMP_DIR_NAME = ".tmp"

logger = logging.getLogger("pydownloader.runner")


@dataclass
class RunContext:
    """Callbacks the worker injects: network, FFmpeg, cancellation, console."""

    headers: dict[str, str]
    fetch_text: FetchText
    fetch_bytes: FetchBytes
    ffmpeg: Ffmpeg
    should_stop: Callable[[], bool]
    log: Log
    progress: Progress
    parallel: int = MAX_PARALLEL
    sleep: Sleep | None = None
    #: Asks the page of the video for the manifest URLs of this load (spec 6.1).
    #: A CDN that signs every path answers only the address the page carries now,
    #: so the plan is built from those addresses, not from the spent ones.
    refresh: Callable[[], list[str]] | None = None
    #: Quality cap for sources without a manifest (YouTube adaptive formats).
    target_height: int = DEFAULT_TARGET_HEIGHT
    #: MP3 bitrate of an audio source, the setting of the program (spec 5.2 p.4).
    mp3_bitrate: int = DEFAULT_MP3_BITRATE


def task_root(root: Path, entry: SourceEntry) -> Path:
    """Directory of the segments: ``<downloads>/.tmp/<id>-<source>/`` (spec 6.2 p.2).

    The id of a row counts from ``1`` in every launch of the program, so
    ``.tmp/s1`` of the previous run belongs to another video. A plan reuses a
    segment that is already on disk (spec 6.2 p.5), so sharing one folder between
    two sources pastes the segments of the old video into the new file. The hash
    of the source URL makes the folder belong to one download: every file found in
    it is a file of this task, and an interrupted task can be started again.
    """
    token = hashlib.sha1(entry.normalized.encode("utf-8")).hexdigest()[:10]
    return root / TMP_DIR_NAME / f"{entry.id}-{token}"


def output_suffix(entry: SourceEntry) -> str:
    """Suffix of the destination file: ``.mp3`` for an audio source, ``.mp4`` for a video.

    The audio sources are the ones the FFmpeg probe or the content type marked as
    audio-only, and they are saved as MP3 (spec 5.2 p.4).
    """
    return ".mp3" if entry.is_audio else ".mp4"


def output_path(root: Path, entry: SourceEntry, suffix: str = ".mp4") -> Path:
    """Destination file name: the page title, sanitized, with a unique suffix."""
    return unique_path(root, entry.title or entry.page_url, suffix)


def build_task(
    entry: SourceEntry,
    root: Path,
    suffix: str | None = None,
) -> Task:
    """Task with the temporary and destination paths of the source."""
    return Task(
        id=entry.id,
        entry=entry,
        tmp_dir=task_root(root, entry),
        out_path=output_path(root, entry, suffix if suffix is not None else output_suffix(entry)),
        plan=[],
    )


def make_plan(entry: SourceEntry, ctx: RunContext) -> list:
    """Plan of a source: the manifest body is fetched with the browser headers."""
    # A segment family has no playlist unless the browser's one was recorded.
    if entry.family:
        return _family_plan(entry, ctx)
    if entry.kind == "youtube":
        try:
            return youtube_plan(entry.payload, ctx.target_height)
        except YoutubeError as exc:
            raise DownloadError(str(exc)) from exc
    choice = entry.choice
    if choice is None:
        raise DownloadError(tr("dl_source_not_parsed", url=entry.url))
    if entry.kind == "mp4":
        return plan_mp4(entry.url)
    if entry.kind == "dash":
        return _dash_plan(entry, choice, ctx)
    return _hls_plan(entry, choice, ctx)


def _family_plan(entry: SourceEntry, ctx: RunContext) -> list:
    """Plan of a synthesized family (no playlist was parsed by the pipeline).

    When the browser's playlist was recorded, it is the better source: it has the
    real segment order, the media sequence used for the AES-128 IV and every
    segment, including the ones the browser did not play. Otherwise the recorded
    segment URLs are the plan, in capture order with the init segment first.

    A playlist the player already fetched is signed for that one request
    (``h``/``e``/``f``), so it answers nothing to the queue; the playlist of the
    page with a time window (``validfrom``/``validto``) answers the download, and
    it is tried first (spec 6.1). When no recorded address answers, the page is
    asked for its addresses of this load.

    An audio family (the segments of an audio stream, no playlist) is planned as
    the audio stream, so the MP3 target of the task finds the files it needs.

    Only the files of this row are read. ``SourceEntry.recorded`` is one map for
    all rows of the page, so its first playlist and its segment list belong to
    the streams the page played before: that is how fragments of an earlier video
    end up in the file of a later one.
    """
    stream: StreamId = "audio" if entry.is_audio else "video"
    own = entry.live_own()
    dirs = {dir_prefix(url) for url in own.values()}
    playlists = [url for url in own.values() if path_extension(url) == ".m3u8"]
    playlists.sort(key=lambda url: not is_windowed(url))
    for playlist_url in playlists:
        playlist = _playlist_plan(entry, playlist_url, ctx, stream)
        if playlist is not None and playlist.segments:
            return plan_hls(playlist, stream)
    # Every address the row has is spent: the page carries the addresses signed
    # for this load of the page, and those are the files that answer the queue.
    if ctx.refresh is not None:
        for url in ctx.refresh():
            playlist = _playlist_plan(entry, url, ctx, stream)
            if playlist is not None and playlist.segments:
                return plan_hls(playlist, stream)
    return plan_family(own, stream, dirs)


def _playlist_plan(
    entry: SourceEntry, url: str, ctx: RunContext, stream: StreamId
) -> Playlist | None:
    """Playlist of a URL, ``None`` when the body is not a playlist of a video.

    A live stream and DRM stop the task: the page of a site refuses the download,
    and a protected stream is not downloaded (spec 3.4).
    """
    text = ctx.fetch_text(url, ctx.headers)
    if text is None:
        return None
    try:
        playlist = parse_playlist(text, entry.effective_url(url))
    except PlaylistParseError as exc:
        ctx.log(tr("dl_family_playlist_not_parsed", error=exc))
        return None
    if playlist.kind != "media":
        return None
    if playlist.is_live:
        raise DownloadError(tr("dl_live_skipped"))
    verdict = detect_hls(playlist)
    if verdict.is_drm:
        raise DownloadError(tr("dl_drm_detected", message=verdict.message, system=verdict.system))
    return playlist


def _segment_plan(entry: SourceEntry, ctx: RunContext) -> list:
    """Plan of the segments the browser streamed, when no playlist answers.

    phncdn signs every path with a single-use token: the media playlist the page
    asked for is answered with HTTP 410, so its recorded URL is dead for this
    client, and the URL built from the master is dead too (spec 6.1). The segments
    the player fetched carry their own signatures, and those are the files the CDN
    accepts. The plan is the recorded files of this row, init first, and the file
    is as long as the player streamed.
    """
    stream: StreamId = "audio" if entry.is_audio else "video"
    live = entry.live_own()
    snapshot = list(live.items())
    dirs = {dir_prefix(value) for _, value in snapshot}
    media = [value for _, value in snapshot if path_extension(value) in MEDIA_EXTENSIONS]
    if not media:
        return []
    return plan_family(live, stream, dirs)


def page_manifest_order(urls: list[str], target_height: int) -> list[str]:
    """Order in which the manifest addresses of the page are asked.

    A windowed address (`validfrom`/`validto`) answers the queue, the single-use
    address of the player does not, so it is tried last. Inside the two groups the
    height written in the folder of the CDN (``1080P_4000K_…``) rules: the best
    quality is asked first, and the cap of the settings is kept — a page of phncdn
    carries the masters of every quality, and the plan takes the best quality the
    user asked for, not the highest the site gives.
    """
    ordered = sorted(
        urls,
        key=lambda url: (not is_windowed(url), -height_of_url(url), len(urlsplit(url).path)),
    )
    capped = [url for url in ordered if height_of_url(url) and height_of_url(url) <= target_height]
    return capped + [url for url in ordered if url not in capped]


def _page_plan(entry: SourceEntry, ctx: RunContext) -> list:
    """Plan of a manifest URL written in the HTML of the page (spec 6.1).

    phncdn signs each path for one load of the page: the address the browser
    played is spent by the time the queue reaches this task, while the page asked
    by the downloader itself carries a signature of that request. The master of
    the page is tried from the highest quality down, and the media playlist that
    answers gives the segment URLs signed for this download. The cap of the
    settings is kept first: the page lists every quality of the clip, and the plan
    takes the best quality the user asked for, not the highest the site gives.
    """
    stream: StreamId = "audio" if entry.is_audio else "video"
    for url in page_manifest_order(entry.page_manifests, ctx.target_height):
        try:
            playlist = _media_playlist(entry, url, ctx)
        except DownloadError as exc:
            logger.debug(tr("dl_page_manifest_failed", url=url, error=exc))
            continue
        if playlist is None:
            continue
        ctx.log(tr("dl_page_manifest_accepted", url=url))
        return plan_hls(playlist, stream)
    return []


def _hls_plan(entry: SourceEntry, choice: Choice, ctx: RunContext) -> list:
    # The page of phncdn carries the addresses signed for the load the queue asks
    # for itself; the address the browser played is spent by the time the task
    # runs, and the segment URLs of the spent playlist answer nothing (410). A
    # windowed address of the page is asked before the recorded playlist.
    if any(is_windowed(url) for url in entry.page_manifests):
        planned = _page_plan(entry, ctx)
        if planned:
            return planned
    playlist = _media_playlist(entry, choice.url, ctx)
    if playlist is None:
        # The chosen quality is not signed for this client: take the best
        # variant the browser really fetched (a lower quality is still a video).
        fallback = _recorded_variant(entry, choice, ctx)
        if fallback is not None:
            choice, playlist = fallback
    if playlist is None:
        planned = _page_plan(entry, ctx)
        if planned:
            return planned
        planned = _segment_plan(entry, ctx)
        if planned:
            ctx.log(tr("dl_plan_from_segments", count=len(planned), url=choice.url))
            return planned
        raise DownloadError(tr("dl_manifest_not_fetched", url=choice.url))
    if choice.audio_only:
        # The stream carries audio only: the variant playlist is planned as the
        # audio stream, and an ``EXT-X-MEDIA`` track of the same variant is the
        # better source, because that is where the player reads the audio.
        track = None
        if choice.audio_url:
            track = _media_playlist(entry, choice.audio_url, ctx)
        return build_plan(audio_playlist=track or playlist)
    audio: Playlist | None = None
    if choice.audio_url:
        audio = _media_playlist(entry, choice.audio_url, ctx)
        if audio is None:
            ctx.log(tr("dl_audio_not_fetched", url=choice.audio_url))
    return build_plan(video_playlist=playlist, audio_playlist=audio)


def _recorded_variant(
    entry: SourceEntry, choice: Choice, ctx: RunContext
) -> tuple[Choice, Playlist] | None:
    """Best master variant whose exact URL the browser requested.

    phncdn signs every path: the URL of a quality the player did not request is
    rejected (HTTP 410), while the requested one is recorded from the traffic.
    """
    candidates = [variant for variant in entry.variants if variant.url != choice.url]
    candidates.sort(key=lambda variant: (variant.height or 0, variant.bandwidth or 0), reverse=True)
    for variant in candidates:
        recorded = entry.recorded_url(variant.url)
        if recorded is None:
            continue
        playlist = _media_playlist(entry, recorded, ctx)
        if playlist is None:
            continue
        logger.info(
            tr(
                "dl_variant_fallback",
                height=choice.height,
                fallback=variant.height,
                url=recorded,
            )
        )
        ctx.log(tr("dl_variant_fallback_short", height=choice.height, fallback=variant.height))
        return variant, playlist
    return None


def _media_playlist(
    entry: SourceEntry, url: str, ctx: RunContext, depth: int = 2
) -> Playlist | None:
    """Media playlist of a variant, descending into a nested master (phncdn).

    The live and DRM checks happen here as well: the pipeline may have shown a
    master whose variant URL it could not fetch (a per-path signature), so the
    download is the last place where these filters can be applied.
    """
    text = ctx.fetch_text(url, ctx.headers)
    if text is None:
        return None
    # The body may come from another recorded URL (a signed playlist of the same
    # stream), so its relative links must be resolved against that URL.
    base = entry.effective_url(url)
    try:
        playlist = parse_playlist(text, base)
    except PlaylistParseError as exc:
        raise DownloadError(tr("dl_manifest_not_parsed", error=exc)) from exc
    if playlist.kind == "media":
        if playlist.is_live:
            raise DownloadError(tr("dl_live_skipped"))
        verdict = detect_hls(playlist)
        if verdict.is_drm:
            raise DownloadError(
                tr("dl_drm_detected", message=verdict.message, system=verdict.system)
            )
        return playlist
    if depth <= 0:
        raise DownloadError(tr("dl_nested_master_deep"))
    variant = best_variant(playlist.variants, ctx.target_height)
    if variant is None:
        variants = sorted(
            playlist.variants,
            key=lambda item: (item.height or 0, item.bandwidth),
            reverse=True,
        )
        if not variants:
            raise DownloadError(tr("dl_no_variants"))
        variant = variants[0]
    next_url = entry.recorded_url(variant.url) or variant.url
    logger.debug(tr("dl_nested_master", url=url, target=next_url))
    return _media_playlist(entry, next_url, ctx, depth - 1)


def _dash_plan(entry: SourceEntry, choice: Choice, ctx: RunContext) -> list:
    text = ctx.fetch_text(entry.url, ctx.headers)
    if text is None:
        raise DownloadError(tr("dl_manifest_not_fetched", url=entry.url))
    try:
        # The body is re-parsed: the plan uses the representations chosen by the filters,
        # and a broken manifest must fail the task here, not in the middle of the download.
        mpd = parse_mpd(text, entry.effective_url(entry.url))
    except ManifestParseError as exc:
        raise DownloadError(tr("dl_manifest_not_parsed", error=exc)) from exc
    if mpd.is_live:
        raise DownloadError(tr("dl_live_skipped"))
    verdict = detect_dash(mpd)
    if verdict.is_drm:
        raise DownloadError(tr("dl_drm_detected", message=verdict.message, system=verdict.system))
    video: DashRepresentation | None = choice.video
    audio: DashRepresentation | None = choice.audio
    if video is None:
        if audio is not None:
            # The manifest has no video representation: the audio of the stream is
            # the whole source, and the task saves it as ``.mp3`` (spec 5.2 p.4).
            return build_plan(audio_rep=audio)
        raise DownloadError(tr("dl_no_video_track"))
    return build_plan(video_rep=video, audio_rep=audio)


def run_task(task: Task, ctx: RunContext) -> Path:
    """Download one task and return the path of the finished file.

    Raises :class:`CancelledError` when the user cancels,
    :class:`DownloadError` when a segment fails, and the FFmpeg/parse
    errors of the modules used.
    """
    if ctx.should_stop():
        raise CancelledError(tr("dl_task_cancelled"))
    # The addresses the browser played are signed for one load of the page and are
    # spent by the time the queue reaches this task. The page is asked for its
    # addresses of this load before the plan is built, so the plan is made of the
    # files that answer the queue (spec 6.1).
    if ctx.refresh is not None:
        ctx.refresh()
    task.plan = make_plan(task.entry, ctx)
    if not task.plan:
        raise DownloadError(tr("dl_nothing_to_download"))
    logger.debug(
        tr(
            "dl_plan_of_task",
            id=task.id,
            count=len(task.plan),
            streams=", ".join(sorted({item.stream for item in task.plan})),
        )
    )
    try:
        files = download_plan(
            task.plan,
            task.tmp_dir,
            ctx.fetch_bytes,
            ctx.headers,
            ctx.should_stop,
            parallel=ctx.parallel,
            sleep=ctx.sleep,
            on_progress=ctx.progress,
        )
    except CancelledError:
        # A cancelled task leaves no temp files (spec 6.2 p.7).
        cleanup_tmp(task.tmp_dir)
        raise
    if ctx.should_stop():
        cleanup_tmp(task.tmp_dir)
        raise CancelledError(tr("dl_task_cancelled"))
    streams = [path for path in files if path.stem != "file"]
    single = [path for path in files if path.stem == "file"]
    # The MP3 target is the audio source: the stream is decoded once with the
    # bitrate of the settings (spec 5.2 p.4), a video source is remuxed with copy.
    mp3_target = task.out_path.suffix == ".mp3"
    if single:
        if mp3_target:
            result = to_mp3(single[0], task.out_path, ctx.ffmpeg, ctx.mp3_bitrate)
        else:
            result = copy_single(single[0], task.out_path)
        cleanup_tmp(task.tmp_dir)
        return result.out_path
    audio_files = [path for path in streams if path.name.startswith("audio-")]
    video_files = [path for path in streams if not path.name.startswith("audio-")]
    result = assemble(
        video_files,
        task.out_path,
        ctx.ffmpeg,
        task.tmp_dir,
        audio_files,
        ctx.mp3_bitrate if mp3_target else None,
        ctx.log,
    )
    cleanup_tmp(task.tmp_dir)
    return result.out_path
