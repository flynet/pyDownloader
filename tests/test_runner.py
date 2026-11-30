"""Runner tests: one task from the manifest to the file (spec 6.2), no FFmpeg."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from pydownloader.browser.events import ResponseEvent
from pydownloader.download import runner
from pydownloader.download.engine import CancelledError, DownloadError
from pydownloader.download.runner import (
    RunContext,
    build_task,
    make_plan,
    output_path,
    output_suffix,
    run_task,
    task_root,
)
from pydownloader.ffmpeg.locate import Ffmpeg
from pydownloader.ffmpeg.mux import MuxResult
from pydownloader.i18n import set_language
from pydownloader.manifest.pipeline import process_event
from pydownloader.manifest.quality import Choice, QualityFilter
from pydownloader.manifest.registry import SourceEntry, SourceRegistry
from tests.conftest import HLS_URL, MPD_URL

DATA = Path(__file__).parent / "data"
FFMPEG = Ffmpeg(path=Path("ffmpeg.exe"), label="test")
ROOT = Path("D:/downloads")
VARIANT_1080 = "https://cdn.example.com/video/video/1080.m3u8?token=abc"
AUDIO_URL = "https://cdn.example.com/video/audio/ru.m3u8"
MASTER = (DATA / "master.m3u8").read_text(encoding="utf-8")
MEDIA = (DATA / "media.m3u8").read_text(encoding="utf-8")
FMP4 = (DATA / "fmp4.m3u8").read_text(encoding="utf-8")
MPD = (DATA / "template.mpd").read_text(encoding="utf-8")
AUDIO_MASTER = (DATA / "audio_master.m3u8").read_text(encoding="utf-8")
AUDIO_MEDIA = (DATA / "audio_media.m3u8").read_text(encoding="utf-8")
AUDIO_MPD = (DATA / "audio_mpd.mpd").read_text(encoding="utf-8")
#: SoundCloud master: the highest bandwidth variant is the one to download.
AUDIO_VARIANT = "https://cdn.example.com/video/audio-128.m3u8"
AUDIO_TEXTS = {HLS_URL: AUDIO_MASTER, AUDIO_VARIANT: AUDIO_MEDIA}
AUDIO_BODIES = {
    "https://cdn.example.com/video/init.mp4": b"I",
    "https://cdn.example.com/video/seg-0.m4a": b"S0",
    "https://cdn.example.com/video/seg-1.m4a": b"S1",
}
#: A relative segment reference inherits the token of the variant playlist.
SEGMENTS = {
    "https://cdn.example.com/video/video/seg100.ts?token=abc": b"A",
    "https://cdn.example.com/video/video/seg101.ts?token=abc": b"B",
    "https://cdn.example.com/video/video/seg102.ts?token=abc": b"C",
}
TEXTS = {HLS_URL: MASTER, VARIANT_1080: MEDIA}


@pytest.fixture(autouse=True)
def russian():
    """The words of this file are read in Russian: the runner reports a task in the
    language the user reads (spec 4.3, 6.2).
    """
    previous = set_language("ru")
    yield
    set_language(previous)


def entry_for(texts: dict[str, str], url: str, kind: str) -> SourceEntry:
    """Registry entry built by the real pipeline, so the plan is the real one."""
    registry = SourceRegistry(min_mp4_size=5 * 1024 * 1024)
    event = ResponseEvent(
        url=url,
        page_url="https://site.example/watch/42",
        page_title="Мой клип",
        content_type="application/vnd.apple.mpegurl" if kind == "hls" else "application/dash+xml",
        request_headers={"referer": "https://site.example/watch/42"},
    )
    process_event(event, registry, lambda target, headers: texts.get(target), QualityFilter())
    return registry.entries()[0]


def make_context(
    texts: dict[str, str],
    bodies: dict[str, bytes],
    stopped: list[bool] | None = None,
    calls: list[str] | None = None,
) -> RunContext:
    used = calls if calls is not None else []
    stop = stopped if stopped is not None else [False]

    def fetch_text(url: str, headers: dict) -> str | None:
        used.append(url)
        return texts.get(url)

    def fetch_bytes(url: str, headers: dict, byte_range) -> bytes:
        used.append(url)
        if url not in bodies:
            raise RuntimeError(f"404 {url}")
        return bodies[url]

    return RunContext(
        headers={"Referer": "https://site.example/watch/42"},
        fetch_text=fetch_text,
        fetch_bytes=fetch_bytes,
        ffmpeg=FFMPEG,
        should_stop=lambda: stop[0],
        log=lambda message: None,
        progress=lambda done, total: None,
        parallel=2,
        sleep=None,
    )


class FakeMux:
    """FFmpeg is replaced: the merged stream file is written as the output."""

    def __init__(self) -> None:
        self.video: list[Path] = []
        self.audio: list[Path] = []
        self.bitrate: int | None = None

    def __call__(
        self, files, out_path, ffmpeg, work_dir, audio_files=(), mp3_bitrate=None, on_line=None
    ):
        self.video = list(files)
        self.audio = list(audio_files)
        self.bitrate = mp3_bitrate
        out_path.write_bytes(b"merged")
        return MuxResult(out_path=out_path, log="ok")


@pytest.fixture
def mux(monkeypatch):
    fake = FakeMux()
    monkeypatch.setattr(runner, "assemble", fake)
    return fake


def test_hls_task_produces_the_file(tmp_path, mux):
    texts = TEXTS
    entry = entry_for(texts, HLS_URL, "hls")
    task = build_task(entry, tmp_path)
    out = run_task(task, make_context(texts, SEGMENTS))
    assert out.exists()
    assert out.read_bytes() == b"merged"
    assert [f.name for f in mux.video] == ["video-00000.ts", "video-00001.ts", "video-00002.ts"]
    assert not task.tmp_dir.exists()
    assert out.parent == tmp_path
    assert out.suffix == ".mp4"
    assert "Мой клип" in out.name


def test_audio_track_is_muxed_with_video(tmp_path, mux):
    texts = {**TEXTS, AUDIO_URL: FMP4}
    bodies = dict(SEGMENTS)
    bodies.update(
        {
            "https://cdn.example.com/video/audio/init.mp4": b"I",
            "https://cdn.example.com/video/audio/seg-1.m4s": b"S1",
            "https://cdn.example.com/video/audio/seg-2.m4s": b"S2",
        }
    )
    entry = entry_for(texts, HLS_URL, "hls")
    task = build_task(entry, tmp_path)
    run_task(task, make_context(texts, bodies))
    assert mux.audio[0].name == "audio-init.mp4"
    assert len(mux.audio) == 3
    assert len(mux.video) == 3


def test_dash_task(tmp_path, mux):
    texts = {MPD_URL: MPD}
    bodies = {"https://cdn.example.com/dash/init-video.m4s": b"I"}
    for number in range(1, 6):
        bodies[f"https://cdn.example.com/dash/video/video-{number:05d}.m4s"] = b"S"
        bodies[f"https://cdn.example.com/dash/audio/audio-{number}.m4s"] = b"A"
    bodies["https://cdn.example.com/dash/init-audio.m4s"] = b"AI"
    entry = entry_for(texts, MPD_URL, "dash")
    task = build_task(entry, tmp_path)
    out = run_task(task, make_context(texts, bodies))
    assert out.read_bytes() == b"merged"
    assert mux.video[0].name == "video-init.m4s"
    assert len(mux.video) == 6
    assert len(mux.audio) == 6


def test_direct_mp4_is_copied_without_ffmpeg(tmp_path, mux):
    url = "https://cdn.example.com/movie.mp4"
    entry = SourceEntry(
        id="s1", kind="mp4", url=url, normalized=url, title="Фильм", size=12_000_000, height=1080
    )
    entry.choice = Choice(kind="mp4", url=url, height=1080)
    task = build_task(entry, tmp_path)
    calls: list[str] = []
    ctx = make_context({}, {url: b"MP4-DATA"}, calls=calls)
    out = run_task(task, ctx)
    assert out.read_bytes() == b"MP4-DATA"
    assert mux.video == []
    assert calls == [url]
    assert not task.tmp_dir.exists()


def test_cancel_stops_the_task(tmp_path, mux):
    texts = TEXTS
    stop = [False]
    calls: list[str] = []
    entry = entry_for(texts, HLS_URL, "hls")
    task = build_task(entry, tmp_path)
    ctx = make_context(texts, SEGMENTS, stopped=stop, calls=calls)

    def fetch_bytes(url: str, headers: dict, byte_range) -> bytes:
        calls.append(url)
        stop[0] = True
        return SEGMENTS[url]

    ctx.fetch_bytes = fetch_bytes
    ctx.parallel = 1
    with pytest.raises(CancelledError):
        run_task(task, ctx)
    # The temp files of a cancelled task are deleted (spec 6.2 p.7).
    assert not task.tmp_dir.exists()
    # Only the first segment was fetched, the rest of the plan was cancelled.
    segments = [url for url in calls if ".ts" in url]
    assert segments == ["https://cdn.example.com/video/video/seg100.ts?token=abc"]


def test_missing_manifest_is_an_error(tmp_path, mux):
    entry = entry_for(TEXTS, HLS_URL, "hls")
    task = build_task(entry, tmp_path)
    with pytest.raises(DownloadError, match="Не получен манифест"):
        run_task(task, make_context({}, {}))


def test_the_segments_of_a_failed_task_stay_with_their_source(tmp_path, mux):
    """A failed task keeps its segments (spec 3 p.6), and the next source does not read them.

    The folder of a task is named by the id of the row, and the id restarts at
    ``s1`` in every launch of the program. A folder shared by two sources lets the
    rule «a segment that is on disk is not downloaded again» (spec 6.2 p.5) take the
    segments of the old video into the stream file of the new one.
    """
    entry = entry_for(TEXTS, HLS_URL, "hls")
    task = build_task(entry, tmp_path)
    bodies = {"https://cdn.example.com/video/video/seg100.ts?token=abc": b"A"}
    ctx = make_context(TEXTS, bodies)
    ctx.parallel = 1
    with pytest.raises(DownloadError, match="Сегмент не скачан"):
        run_task(task, ctx)
    assert (task.tmp_dir / "video-00000.ts").exists()
    other = dataclasses.replace(entry, normalized="https://cdn.example.com/other/master.m3u8")
    next_task = build_task(other, tmp_path)
    assert next_task.tmp_dir != task.tmp_dir
    assert not (next_task.tmp_dir / "video-00000.ts").exists()


def test_task_paths(tmp_path):
    entry = entry_for(TEXTS, HLS_URL, "hls")
    task = build_task(entry, ROOT)
    assert task.tmp_dir.parent == ROOT / ".tmp"
    assert task.tmp_dir.name.startswith(entry.id)
    out = output_path(tmp_path, entry)
    assert out.name.startswith("Мой клип")


def test_two_sources_never_share_one_temp_folder(tmp_path):
    """The row id restarts at ``s1`` in every launch, so the id alone is not a folder.

    A folder left by an old download is reused by the plan (spec 6.2 p.5), and the
    segments of the old video join the stream file of the new one.
    """
    entry = entry_for(TEXTS, HLS_URL, "hls")
    other = dataclasses.replace(entry, normalized="https://cdn.example.com/other/master.m3u8")
    assert other.id == entry.id
    assert task_root(tmp_path, entry) != task_root(tmp_path, other)


def test_plan_descends_into_a_master_playlist(tmp_path):
    entry = entry_for(TEXTS, HLS_URL, "hls")
    entry.choice = dataclasses.replace(entry.choice, url=HLS_URL)  # a nested master
    plan = make_plan(entry, make_context(TEXTS, {}))
    # The 1080p variant of the master is selected and parsed into a plan.
    assert [item.name for item in plan] == ["video-00000.ts", "video-00001.ts", "video-00002.ts"]


def test_name_conflicts_get_a_suffix(tmp_path):
    entry = entry_for(TEXTS, HLS_URL, "hls")
    first = output_path(tmp_path, entry)
    first.write_bytes(b"x")
    second = output_path(tmp_path, entry)
    assert second.name.endswith(" (1).mp4")
    assert first != second


def test_playlists_are_parsed_for_the_plan():
    entry = entry_for(TEXTS, HLS_URL, "hls")
    plan = make_plan(entry, make_context(TEXTS, {}))
    assert [item.name for item in plan] == ["video-00000.ts", "video-00001.ts", "video-00002.ts"]
    assert task_root(Path("D:/x"), entry).parent == Path("D:/x") / ".tmp"


def test_output_suffix_is_mp3_only_for_audio_sources(tmp_path):
    url = "https://cdn.example.com/track.mp3"
    entry = SourceEntry(id="s1", kind="mp4", url=url, normalized=url, title="Трек")
    assert output_suffix(entry) == ".mp4"
    entry.is_audio = True
    assert output_suffix(entry) == ".mp3"
    assert build_task(entry, tmp_path).out_path.suffix == ".mp3"


def test_an_audio_hls_source_is_saved_as_an_mp3_file(tmp_path, mux):
    """The plan of an audio-only variant has no video stream, target is ``.mp3``."""
    entry = entry_for(AUDIO_TEXTS, HLS_URL, "hls")
    assert entry.is_audio
    task = build_task(entry, tmp_path)
    out = run_task(task, make_context(AUDIO_TEXTS, AUDIO_BODIES))
    assert out.suffix == ".mp3"
    assert out.read_bytes() == b"merged"
    assert mux.video == []
    assert [f.name for f in mux.audio] == [
        "audio-init.mp4",
        "audio-00000.m4a",
        "audio-00001.m4a",
    ]


def test_the_mp3_bitrate_of_the_settings_is_passed_to_ffmpeg(tmp_path, mux):
    entry = entry_for(AUDIO_TEXTS, HLS_URL, "hls")
    ctx = make_context(AUDIO_TEXTS, AUDIO_BODIES)
    ctx.mp3_bitrate = 320
    run_task(build_task(entry, tmp_path), ctx)
    assert mux.bitrate == 320


def test_a_video_task_is_remuxed_with_no_bitrate(tmp_path, mux):
    """A video source keeps ``-c copy``: the MP3 bitrate is not part of its command."""
    entry = entry_for(TEXTS, HLS_URL, "hls")
    ctx = make_context(TEXTS, SEGMENTS)
    ctx.mp3_bitrate = 320
    run_task(build_task(entry, tmp_path), ctx)
    assert mux.bitrate is None


def test_a_direct_audio_file_goes_through_the_mp3_step(tmp_path, monkeypatch):
    """A direct MP3 download is written by :func:`to_mp3`, not by the remux path."""
    url = "https://cdn.example.com/track.mp3"
    entry = SourceEntry(id="s1", kind="mp4", url=url, normalized=url, title="Трек", is_audio=True)
    entry.choice = Choice(kind="mp4", url=url, height=None, audio_only=True)
    seen: dict[str, object] = {}

    def fake_to_mp3(src, out_path, ffmpeg, bitrate):
        seen["src"] = src.name
        seen["bitrate"] = bitrate
        out_path.write_bytes(b"ID3")
        return MuxResult(out_path=out_path, log="ok")

    monkeypatch.setattr(runner, "to_mp3", fake_to_mp3)
    ctx = make_context({}, {url: b"ID3"})
    ctx.mp3_bitrate = 128
    task = build_task(entry, tmp_path)
    out = run_task(task, ctx)
    # The plan fetches one file, named by the URL of the source.
    assert seen["src"] == "file.mp3"
    assert seen["bitrate"] == 128
    assert out.suffix == ".mp3"
    assert not task.tmp_dir.exists()


def test_a_dash_audio_manifest_is_planned_as_audio(tmp_path, mux):
    mpd_url = "https://cdn.example.com/audio/manifest.mpd"
    texts = {mpd_url: AUDIO_MPD}
    bodies = {"https://cdn.example.com/audio/init-audio.m4s": b"AI"}
    for number in range(1, 6):
        bodies[f"https://cdn.example.com/audio/audio/audio-{number}.m4s"] = b"A"
    entry = entry_for(texts, mpd_url, "dash")
    assert entry.is_audio
    task = build_task(entry, tmp_path)
    assert task.out_path.suffix == ".mp3"
    run_task(task, make_context(texts, bodies))
    assert mux.video == []
    assert mux.audio[0].name == "audio-init.m4s"
    assert len(mux.audio) == 6


def test_the_family_of_audio_segments_is_planned_as_audio(tmp_path):
    """A segment family of an audio stream is named as audio, so the MP3 step finds it."""
    entry = SourceEntry(
        id="s1",
        kind="hls",
        url="https://cdn.example.com/audio/master.m3u8",
        normalized="https://cdn.example.com/audio/master.m3u8",
        title="Трек",
        is_audio=True,
        family=True,
    )
    for url in (
        "https://cdn.example.com/audio/init.mp4",
        "https://cdn.example.com/audio/a-1.m4a",
        "https://cdn.example.com/audio/a-2.m4a",
    ):
        entry.record(url)
    plan = make_plan(entry, make_context({}, {}))
    # The init segment is first, the media segments keep the capture order (spec 6.2 p.2).
    assert [item.name for item in plan] == [
        "audio-init.mp4",
        "audio-00001.m4a",
        "audio-00002.m4a",
    ]
