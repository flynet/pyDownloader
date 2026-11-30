"""Signed URLs: query inheritance, recorded URLs, segment families (spec 6.1)."""

from __future__ import annotations

from pathlib import Path

import pytest

from pydownloader.browser.events import ResponseEvent
from pydownloader.download.engine import DownloadError
from pydownloader.download.plan import plan_family
from pydownloader.download.runner import RunContext, make_plan
from pydownloader.ffmpeg.locate import Ffmpeg
from pydownloader.i18n import set_language
from pydownloader.manifest.detector import Candidate
from pydownloader.manifest.quality import Choice
from pydownloader.manifest.registry import SourceEntry, SourceRegistry
from pydownloader.util.urls import clip_key, dir_prefix, normalize_url, page_key, resolve_url

FFMPEG = Ffmpeg(path=Path("ffmpeg.exe"), label="test")
PLAYLIST = "https://cdn.example.com/v/index-v1-a1.m3u8?h=9"


@pytest.fixture(autouse=True)
def russian():
    """The words of this file are read in Russian: the plan reports a missing URL in
    the language the user reads (spec 4.3, 6.1).
    """
    previous = set_language("ru")
    yield
    set_language(previous)


def segment_event(url: str, title: str = "Клип") -> ResponseEvent:
    return ResponseEvent(
        url=url,
        page_url="https://site.example/watch/42",
        page_title=title,
        content_type="video/mp4",
        request_headers={"referer": "https://site.example/watch/42"},
    )


def test_relative_reference_inherits_manifest_query():
    resolved = resolve_url("https://cdn.example.com/v/index.m3u8?h=1&e=2", "seg-1.m4s")
    assert resolved == "https://cdn.example.com/v/seg-1.m4s?h=1&e=2"


def test_absolute_reference_keeps_its_own_query():
    target = "https://cdn2.example.com/v/seg.ts?x=2"
    assert resolve_url("https://cdn.example.com/v/index.m3u8?h=1", target) == target


def test_reference_with_query_wins():
    resolved = resolve_url("https://cdn.example.com/v/index.m3u8?h=1", "seg.ts?x=2")
    assert resolved == "https://cdn.example.com/v/seg.ts?x=2"


def test_entry_recorded_url_by_file_name():
    entry = SourceEntry(id="s1", kind="hls", url="u", normalized="u")
    entry.record("https://cdn.example.com/v/seg-1.m4s?h=7&e=8")
    assert (
        entry.recorded_url("https://cdn.example.com/v/seg-1.m4s")
        == "https://cdn.example.com/v/seg-1.m4s?h=7&e=8"
    )
    assert entry.recorded_url("https://cdn.example.com/v/other.m4s") is None


def test_segments_are_recorded_into_their_manifest_entry():
    registry = SourceRegistry()
    registry.add_manifest(Candidate(url="https://cdn.example.com/v/master.m3u8?h=1", kind="hls"))
    registry.note_response(segment_event("https://cdn.example.com/v/seg-1.m4s?h=2"))
    entry = registry.entries()[0]
    assert entry.recorded["/v/seg-1.m4s"] == "https://cdn.example.com/v/seg-1.m4s?h=2"


def test_same_file_name_in_two_variant_directories_does_not_collide():
    entry = SourceEntry(id="s1", kind="hls", url="u", normalized="u")
    entry.record("https://cdn.example.com/v/720/seg-1.m4s?h=1")
    entry.record("https://cdn.example.com/v/1080/seg-1.m4s?h=2")
    assert (
        entry.recorded_url("https://cdn.example.com/v/1080/seg-1.m4s")
        == "https://cdn.example.com/v/1080/seg-1.m4s?h=2"
    )
    assert (
        entry.recorded_url("https://cdn.example.com/v/720/seg-1.m4s")
        == "https://cdn.example.com/v/720/seg-1.m4s?h=1"
    )
    # An unknown directory is not guessed when the name is ambiguous.
    assert entry.recorded_url("https://cdn.example.com/v/480/seg-1.m4s") is None


def test_url_seen_before_the_manifest_is_adopted():
    registry = SourceRegistry()
    variant = "https://cdn.example.com/v/1080/v.m3u8?h=9"
    registry.note_response(segment_event(variant))
    registry.add_manifest(Candidate(url="https://cdn.example.com/v/master.m3u8?h=1", kind="hls"))
    entry = registry.entries()[0]
    registry.adopt_pending(variant, entry)
    assert entry.recorded_url(variant) == variant


def test_family_is_synthesized_after_three_segments():
    registry = SourceRegistry()
    for index in range(1, 3):
        registry.note_response(
            segment_event(f"https://cdn.example.com/v/seg-{index}.m4s?h={index}")
        )
    assert registry.synthesize_families() == []

    registry.note_response(segment_event("https://cdn.example.com/v/seg-3.m4s?h=3"))
    created = registry.synthesize_families()
    assert len(created) == 1
    entry = created[0]
    assert entry.family is True
    assert entry.kind == "hls"
    assert entry.title == "Клип"
    assert list(entry.recorded) == ["/v/seg-1.m4s", "/v/seg-2.m4s", "/v/seg-3.m4s"]
    assert entry.recorded["/v/seg-2.m4s"].endswith("h=2")
    # The synthesized row is registered once and owns its directory afterwards.
    assert registry.entries() == [entry]
    registry.note_response(segment_event("https://cdn.example.com/v/seg-4.m4s?h=4"))
    assert registry.synthesize_families() == []
    assert entry.recorded["/v/seg-4.m4s"].endswith("h=4")


def test_family_is_not_created_when_a_manifest_owns_the_directory():
    registry = SourceRegistry()
    registry.add_manifest(Candidate(url="https://cdn.example.com/v/master.m3u8", kind="hls"))
    for index in range(1, 4):
        registry.note_response(segment_event(f"https://cdn.example.com/v/seg-{index}.m4s"))
    assert registry.synthesize_families() == []
    assert len(registry.entries()) == 1


def test_plan_family_puts_the_init_segment_first():
    recorded = {
        "seg-1.m4s": "https://cdn.example.com/v/seg-1.m4s",
        "init.mp4": "https://cdn.example.com/v/init.mp4",
        "seg-2.m4s": "https://cdn.example.com/v/seg-2.m4s",
    }
    plan = plan_family(recorded)
    assert [item.name for item in plan] == ["video-init.mp4", "video-00001.m4s", "video-00002.m4s"]
    assert [item.url for item in plan] == [
        "https://cdn.example.com/v/init.mp4",
        "https://cdn.example.com/v/seg-1.m4s",
        "https://cdn.example.com/v/seg-2.m4s",
    ]


def test_plan_family_skips_the_files_of_another_directory():
    """A family plan is built from the row's own files, not from the page's map."""
    recorded = {
        "/v/seg-1.m4s": "https://cdn.example.com/v/seg-1.m4s",
        "/v/init.mp4": "https://cdn.example.com/v/init.mp4",
        "/w/seg-9.m4s": "https://cdn.example.com/w/seg-9.m4s",
        "/w/init.mp4": "https://cdn.example.com/w/init.mp4",
    }
    plan = plan_family(recorded, dirs={dir_prefix("https://cdn.example.com/v/seg-1.m4s")})
    assert [item.url for item in plan] == [
        "https://cdn.example.com/v/init.mp4",
        "https://cdn.example.com/v/seg-1.m4s",
    ]


def family_entry(recorded: dict[str, str]) -> SourceEntry:
    entry = SourceEntry(
        id="s1",
        kind="hls",
        url="https://cdn.example.com/v/index-v1-a1.m3u8",
        normalized="family",
        family=True,
    )
    for url in recorded.values():
        entry.record(url)
    return entry


def make_context(texts: dict[str, str], calls: list[str] | None = None) -> RunContext:
    used = calls if calls is not None else []

    def fetch_text(url: str, headers: dict) -> str | None:
        used.append(url)
        return texts.get(url)

    return RunContext(
        headers={},
        fetch_text=fetch_text,
        fetch_bytes=lambda url, headers, byte_range: b"",
        ffmpeg=FFMPEG,
        should_stop=lambda: False,
        log=lambda message: None,
        progress=lambda done, total: None,
    )


def test_variant_playlist_in_a_subdirectory_belongs_to_the_master():
    """phncdn puts every quality in its own directory under the master (720P_...)."""
    registry = SourceRegistry()
    registry.add_manifest(
        Candidate(url="https://cdn.example.com/v/master.m3u8?h=1", kind="hls")
    )
    result = registry.add_manifest(
        Candidate(url="https://cdn.example.com/v/720P/master.m3u8?h=2", kind="hls")
    )
    assert result.is_new is False
    assert result.reason == "плейлист уже найденного потока"
    assert len(registry.entries()) == 1
    entry = registry.entries()[0]
    assert entry.recorded["/v/720P/master.m3u8"].endswith("h=2")
    # A segment of that variant is a fragment of the stream, not a direct MP4.
    assert registry.is_fragment_of_known("https://cdn.example.com/v/720P/seg-1.m4s")


def test_a_row_does_not_take_the_signed_url_of_another_row():
    """The page map is not a plan: a row resolves the URLs of its own files only."""
    registry = SourceRegistry()
    master = registry.add_manifest(
        Candidate(url="https://cdn.example.com/v/master.m3u8", kind="hls")
    ).entry
    other = registry.add_custom(kind="mp4", url="https://cdn.example.com/f.mp4", normalized="f")
    other.entry.record("https://cdn.example.com/v/seg-1.m4s?h=7")
    # The segment belongs to the second row. Answering with its URL would build the
    # plan of the first row from the stream of the second, and the file of one video
    # would carry the fragments of the other.
    assert master.recorded_url("https://cdn.example.com/v/seg-1.m4s") is None
    assert master.own == {}


def test_plan_falls_back_to_the_variant_the_browser_fetched():
    variant_1080 = "https://cdn.example.com/v/1080P/master.m3u8?h=1"
    master_720 = "https://cdn.example.com/v/720P/master.m3u8"
    index_720 = "https://cdn.example.com/v/720P/index-v1-a1.m3u8"
    entry = SourceEntry(
        id="s1",
        kind="hls",
        url="https://cdn.example.com/v/master.m3u8",
        normalized="m",
        height=1080,
    )
    entry.choice = Choice(kind="hls-variant", url=variant_1080, height=1080)
    entry.variants = [
        Choice(kind="hls-variant", url=variant_1080, height=1080),
        Choice(kind="hls-variant", url=master_720, height=720),
    ]
    entry.record(master_720 + "?h=2")
    entry.record(index_720 + "?h=3")
    texts = {
        master_720 + "?h=2": (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1280x720\n"
            "index-v1-a1.m3u8\n"
        ),
        index_720 + "?h=3": (
            "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10,\nseg-1.m4s\n#EXT-X-ENDLIST\n"
        ),
    }
    plan = make_plan(entry, make_context(texts))
    # The 1080p URL inherited from the master is rejected by the CDN; the signed
    # URL of the variant the player really fetched is used instead.
    assert [item.url for item in plan] == ["https://cdn.example.com/v/720P/seg-1.m4s?h=3"]


def test_plan_does_not_guess_an_unrecorded_variant():
    variant_1080 = "https://cdn.example.com/v/1080P/master.m3u8?h=1"
    entry = SourceEntry(
        id="s1",
        kind="hls",
        url="https://cdn.example.com/v/master.m3u8",
        normalized="m",
        height=1080,
    )
    entry.choice = Choice(kind="hls-variant", url=variant_1080, height=1080)
    entry.variants = [
        Choice(kind="hls-variant", url=variant_1080, height=1080),
        Choice(kind="hls-variant", url="https://cdn.example.com/v/720P/master.m3u8", height=720),
    ]
    with pytest.raises(DownloadError, match="Не получен манифест"):
        make_plan(entry, make_context({}))


def test_family_plan_prefers_the_recorded_playlist(read):
    recorded = {
        "seg-1.m4s": "https://cdn.example.com/v/seg-1.m4s?h=1",
        "seg-2.m4s": "https://cdn.example.com/v/seg-2.m4s?h=2",
        "seg-3.m4s": "https://cdn.example.com/v/seg-3.m4s?h=3",
        "index-v1-a1.m3u8": PLAYLIST,
    }
    plan = make_plan(family_entry(recorded), make_context({PLAYLIST: read("fmp4.m3u8")}))
    # The playlist has the complete list (two segments, not three) and its own
    # signature is inherited by the relative references.
    assert [item.url for item in plan] == [
        "https://cdn.example.com/v/init.mp4?h=9",
        "https://cdn.example.com/v/seg-1.m4s?h=9",
        "https://cdn.example.com/v/seg-2.m4s?h=9",
    ]


def test_family_plan_without_a_playlist_uses_the_recorded_urls():
    recorded = {
        "init.mp4": "https://cdn.example.com/v/init.mp4?h=1",
        "seg-1.m4s": "https://cdn.example.com/v/seg-1.m4s?h=2",
        "seg-2.m4s": "https://cdn.example.com/v/seg-2.m4s?h=3",
    }
    calls: list[str] = []
    plan = make_plan(family_entry(recorded), make_context({}, calls))
    # No guessed playlist is requested: a per-path signature would reject it.
    assert calls == []
    assert [item.url for item in plan] == list(recorded.values())


def test_family_plan_rejects_a_recorded_live_playlist(read):
    recorded = {"index-v1-a1.m3u8": PLAYLIST}
    with pytest.raises(DownloadError, match="Live"):
        make_plan(family_entry(recorded), make_context({PLAYLIST: read("live.m3u8")}))


def family_rows() -> list[SourceEntry]:
    """Two segment families of one page: the clips of a feed, each in its folder."""
    registry = SourceRegistry()
    for directory in ("/v1/", "/v2/"):
        for index in range(1, 4):
            registry.note_response(
                segment_event(f"https://cdn.example.com{directory}seg-{index}.m4s?h={index}")
            )
    return registry.synthesize_families()


def segments_of(directory: str) -> list[str]:
    return [
        f"https://cdn.example.com{directory}seg-{index}.m4s?h={index}" for index in (1, 2, 3)
    ]


def test_two_families_of_one_page_plan_their_own_segments():
    """The segments of an earlier clip must not join the stream file of a later one."""
    rows = family_rows()
    plans = [[item.url for item in make_plan(row, make_context({}))] for row in rows]
    assert plans[0] == segments_of("/v1/")
    assert plans[1] == segments_of("/v2/")
    assert set(plans[0]).isdisjoint(plans[1])


def test_family_plan_uses_the_playlist_of_its_own_row(read):
    """The first recorded playlist of the page is the playlist of an earlier clip."""
    rows = family_rows()
    playlist_first = "https://cdn.example.com/v1/index-v1-a1.m3u8?h=9"
    rows[0].record(playlist_first)
    # The rows share the page map, so the playlist of the first clip is visible to
    # the second row; its plan must be built from the files of its own folder.
    assert playlist_first in rows[1].recorded.values()
    plan = make_plan(rows[1], make_context({playlist_first: read("fmp4.m3u8")}))
    assert [item.url for item in plan] == segments_of("/v2/")


def test_a_family_key_is_not_taken_from_another_stream():
    """An AES-128 key of a clip is not attached to the segments of the next one."""
    rows = family_rows()
    key = "https://cdn.example.com/v1/key.key?h=4"
    rows[0].record(key)
    plan = make_plan(rows[1], make_context({}))
    assert [item.key for item in plan] == [None, None, None]
    assert make_plan(rows[0], make_context({}))[0].key is not None


PHNCDN_A = "https://hv-h.phncdn.com/hls/videos/202302/18/425728851/1080P_4000K_425728851.mp4/"
PHNCDN_B = "https://hv-h.phncdn.com/hls/videos/202302/18/425728877/1080P_4000K_425728877.mp4/"


def phncdn_rows() -> list[SourceEntry]:
    """Two clips of phncdn on one page: the first played, the second was opened."""
    registry = SourceRegistry()
    registry.add_manifest(Candidate(url=f"{PHNCDN_A}master.m3u8?h=a1&e=1&f=1", kind="hls"))
    registry.note_response(segment_event(f"{PHNCDN_A}index-v1-a1.m3u8?h=a2&e=1&f=1"))
    registry.note_response(segment_event(f"{PHNCDN_A}init-v1-a1.mp4?h=a2&e=1&f=1"))
    registry.add_manifest(Candidate(url=f"{PHNCDN_B}master.m3u8?h=b1&e=1&f=1", kind="hls"))
    registry.note_response(segment_event(f"{PHNCDN_B}index-v1-a1.m3u8?h=b2&e=1&f=1"))
    return registry.entries()


def test_a_playlist_of_another_clip_is_not_taken():
    """phncdn signs every path, and the media playlist has the same file name for
    every clip, so a name match in the shared page map plays one clip inside another.
    """
    rows = phncdn_rows()
    assert len(rows) == 2
    first, second = rows
    playlist = "/hls/videos/202302/18/425728877/1080P_4000K_425728877.mp4/index-v1-a1.m3u8"
    # The playlist of the second clip is recorded for its own row, not for the row
    # of the clip that played first.
    assert second.own[playlist]
    assert playlist not in first.own
    # A quality the player never streamed has no recorded URL: nothing answers, and
    # the plan fails instead of taking the playlist of the first clip.
    assert second.recorded_url(f"{PHNCDN_A}index-v1-a1.m3u8") is None


def test_mp4_segments_of_a_stream_are_recorded():
    """phncdn names its media segments ``.mp4``; the signed URL the browser fetched
    is the only URL the CDN accepts, so each segment of the row is recorded (spec 6.1).
    """
    first = phncdn_rows()[0]
    init = f"{PHNCDN_A}init-v1-a1.mp4"
    assert first.recorded_url(init) is not None
    assert first.recorded_url(init).endswith("h=a2&e=1&f=1")


def test_feed_of_one_directory_makes_a_row_per_clip():
    """A feed serves every clip from one CDN folder, and the names of the segments are
    the same for every clip. The parameter that names the clip separates the streams,
    so each clip gets its own row and its own plan (spec 5.1).
    """
    registry = SourceRegistry()
    for clip in ("A", "B"):
        for index in range(1, 4):
            registry.note_response(
                segment_event(
                    f"https://cdn.example.com/videos/seg-{index}.m4s?vid={clip}&tok=x{index}"
                )
            )
    rows = registry.synthesize_families()
    assert len(rows) == 2
    plans = [[item.url for item in make_plan(row, make_context({}))] for row in rows]
    assert set(plans[0]).isdisjoint(plans[1])
    assert all("vid=A" in url for url in plans[0])
    assert all("vid=B" in url for url in plans[1])


def test_a_refused_playlist_is_planned_from_the_streamed_segments():
    """phncdn answers the media playlist of the page with HTTP 410, and the segments
    the player streamed carry their own signatures: they are the files the CDN
    accepts, so the plan is built from them (spec 6.1).
    """
    directory = "https://cdn.example.com/hls/videos/202610/20/66446405/1080P_4000K_66446405.mp4/"
    playlist = f"{directory}index-v1-a1.m3u8?h=x&e=1&f=1"
    entry = SourceEntry(
        id="s4",
        kind="hls",
        url=f"{directory}master.m3u8?h=x&e=1&f=1",
        normalized="master",
        choice=Choice(kind="hls-variant", url=playlist, height=1080),
    )
    # The playlist is not answered, so the plan builder never sees its body.
    entry.record(f"{directory}init-v1-a1.mp4?h=s0")
    for index in (1, 2, 3):
        entry.record(f"{directory}seg-{index}.mp4?h=s{index}")
    plan = make_plan(entry, make_context({}))
    assert [item.url for item in plan] == [
        f"{directory}init-v1-a1.mp4?h=s0",
        f"{directory}seg-1.mp4?h=s1",
        f"{directory}seg-2.mp4?h=s2",
        f"{directory}seg-3.mp4?h=s3",
    ]


def test_no_segments_no_plan():
    """Nothing streamed and no playlist is not a video: the task reports the manifest."""
    directory = "https://cdn.example.com/hls/videos/202610/20/66446405/1080P_4000K_66446405.mp4/"
    playlist = f"{directory}index-v1-a1.m3u8?h=x&e=1&f=1"
    entry = SourceEntry(
        id="s5",
        kind="hls",
        url=f"{directory}master.m3u8?h=x&e=1&f=1",
        normalized="master",
        choice=Choice(kind="hls-variant", url=playlist, height=1080),
    )
    entry.record(f"{directory}master.m3u8?h=x&e=1&f=1")
    with pytest.raises(DownloadError, match="Не получен манифест"):
        make_plan(entry, make_context({}))


def test_two_mirrors_of_a_cdn_are_one_stream():
    """phncdn serves one file from many mirror hosts (``hv-h``, ``ev-h``).

    Which mirror the player asks for is picked per load of the page, so the page
    opened again gives the same path on another host. The keys of the row must stay
    the same, or one reload adds a second card for the same clip: the fresh windowed
    addresses are recorded into the new row, and the task of the first row keeps
    asking the addresses the player already spent.
    """
    windowed = (
        "https://ev-h.phncdn.com/hls/c6541/videos/202012/22/378844182/1080P/master.m3u8"
        "?validfrom=1&validto=2&hash=x"
    )
    spent = (
        "https://hv-h.phncdn.com/hls/c6541/videos/202012/22/378844182/1080P/master.m3u8"
        "?h=abc&e=1&f=1"
    )
    assert dir_prefix(spent) == dir_prefix(windowed)
    assert clip_key(spent) == clip_key(windowed)
    assert normalize_url(spent) == normalize_url(windowed)


def test_the_page_of_the_window_is_the_page_of_the_row():
    """The site spells the address of the page in its own way after a redirect.

    The queue asks the window for the document of the row, and the row keeps the
    address the browser answered with: ``www.`` and the order of the parameters of
    the player must not make the page of the row a page nobody has open.
    """
    kept = "https://rt.pornhub.com/view_video.php?viewkey=6af59e6ae6311"
    window = "https://www.pornhub.com/view_video.php?viewkey=6af59e6ae6311"
    assert page_key(kept) == page_key(window)
