"""Queue worker tests: sequential tasks, progress, cancel (spec 6.2 p.1)."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from pydownloader.browser.events import ResponseEvent
from pydownloader.config.settings import DEFAULT_MP3_BITRATE, DEFAULT_TARGET_HEIGHT
from pydownloader.download import worker as worker_mod
from pydownloader.download.http import FetchError
from pydownloader.download.runner import build_task, make_plan, run_task, task_root
from pydownloader.download.worker import QueueWorker
from pydownloader.ffmpeg.locate import Ffmpeg
from pydownloader.i18n import set_language
from pydownloader.manifest.pipeline import process_event
from pydownloader.manifest.quality import QualityFilter
from pydownloader.manifest.registry import SourceEntry, SourceRegistry
from pydownloader.util.urls import is_windowed

DATA = Path(__file__).parent / "data"
MASTER = (DATA / "master.m3u8").read_text(encoding="utf-8")
MEDIA = (DATA / "media.m3u8").read_text(encoding="utf-8")
AUDIO_MASTER = (DATA / "audio_master.m3u8").read_text(encoding="utf-8")
AUDIO_MEDIA = (DATA / "audio_media.m3u8").read_text(encoding="utf-8")
HLS_URL = "https://cdn.example.com/video/master.m3u8"
VARIANT = "https://cdn.example.com/video/video/1080.m3u8?token=abc"
#: The master of SoundCloud has no ``RESOLUTION``, the highest bandwidth wins.
AUDIO_VARIANT = "https://cdn.example.com/video/audio-128.m3u8"
SEGMENTS = {
    "https://cdn.example.com/video/video/seg100.ts?token=abc": b"A",
    "https://cdn.example.com/video/video/seg101.ts?token=abc": b"B",
    "https://cdn.example.com/video/video/seg102.ts?token=abc": b"C",
}
AUDIO_SEGMENTS = {
    "https://cdn.example.com/video/init.mp4": b"I",
    "https://cdn.example.com/video/seg-0.m4a": b"S0",
    "https://cdn.example.com/video/seg-1.m4a": b"S1",
}
FFMPEG = Ffmpeg(path=Path("ffmpeg.exe"), label="test")


@pytest.fixture(autouse=True)
def russian():
    """The words of this file are read in Russian: the queue writes the start and the
    end of a task in the language the user reads (spec 4.3, 6.2).
    """
    previous = set_language("ru")
    yield
    set_language(previous)


def entry(id: str = "s1") -> SourceEntry:
    return entry_from(MASTER, MEDIA, HLS_URL, VARIANT, "Клип", id)


def audio_entry(id: str = "s1") -> SourceEntry:
    """Registry entry of an audio master: the card is marked MP3, the target is ``.mp3``."""
    return entry_from(AUDIO_MASTER, AUDIO_MEDIA, HLS_URL, AUDIO_VARIANT, "Трек", id)


def entry_from(
    master: str, media: str, url: str, variant: str, title: str, id: str
) -> SourceEntry:
    """Registry entry built by the real pipeline, so the plan and the flags are the real ones."""
    registry = SourceRegistry(min_mp4_size=5 * 1024 * 1024)
    event = ResponseEvent(
        url=url,
        page_url="https://site.example/watch/42",
        page_title=title,
        content_type="application/vnd.apple.mpegurl",
        request_headers={"referer": "https://site.example/watch/42"},
    )
    process_event(
        event,
        registry,
        lambda u, headers: {url: master, variant: media}.get(u),
        QualityFilter(),
    )
    entry_obj = registry.entries()[0]
    entry_obj.id = id
    return entry_obj


@pytest.fixture
def http(monkeypatch):
    """The network is replaced: the manifests and the segments come from the fixtures."""

    def fetch_text(url, headers, timeout=20.0):
        return {HLS_URL: MASTER, VARIANT: MEDIA}.get(url)

    def fetch_bytes(url, headers, byte_range=None, timeout=60.0):
        if url not in SEGMENTS:
            raise RuntimeError(f"404 {url}")
        return SEGMENTS[url]

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    monkeypatch.setattr(worker_mod, "fetch_bytes", fetch_bytes)

    def assemble(files, out_path, ffmpeg, work_dir, audio_files=(), mp3_bitrate=None, on_line=None):
        out_path.write_bytes(b"merged")
        return type("R", (), {"out_path": out_path, "log": "ok"})()

    monkeypatch.setattr("pydownloader.download.runner.assemble", assemble)


@pytest.fixture
def audio_http(monkeypatch):
    """The network of an audio master: the FFmpeg call records the bitrate (spec 5.2 p.4)."""

    def fetch_text(url, headers, timeout=20.0):
        return {HLS_URL: AUDIO_MASTER, AUDIO_VARIANT: AUDIO_MEDIA}.get(url)

    def fetch_bytes(url, headers, byte_range=None, timeout=60.0):
        if url not in AUDIO_SEGMENTS:
            raise RuntimeError(f"404 {url}")
        return AUDIO_SEGMENTS[url]

    seen: dict[str, object] = {}

    def assemble(files, out_path, ffmpeg, work_dir, audio_files=(), mp3_bitrate=None, on_line=None):
        seen["bitrate"] = mp3_bitrate
        seen["audio"] = [file.name for file in audio_files]
        out_path.write_bytes(b"ID3")
        return type("R", (), {"out_path": out_path, "log": "ok"})()

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    monkeypatch.setattr(worker_mod, "fetch_bytes", fetch_bytes)
    monkeypatch.setattr("pydownloader.download.runner.assemble", assemble)
    return seen


def signals(worker: QueueWorker):
    """Collect the signals with a direct connection: the tests call ``run()`` directly."""
    from PySide6.QtCore import Qt

    collected = {"finished": [], "failed": [], "started": [], "progress": [], "log": []}
    worker.task_finished.connect(
        lambda tid, path: collected["finished"].append((tid, path)), Qt.DirectConnection
    )
    worker.task_failed.connect(
        lambda tid, message: collected["failed"].append((tid, message)), Qt.DirectConnection
    )
    worker.task_started.connect(
        lambda tid, name: collected["started"].append((tid, name)), Qt.DirectConnection
    )
    worker.progress.connect(
        lambda tid, done, total: collected["progress"].append((tid, done, total)),
        Qt.DirectConnection,
    )
    worker.log.connect(collected["log"].append, Qt.DirectConnection)
    return collected


def run_queue(worker: QueueWorker, collected: dict, expected: int, timeout: float = 20.0) -> None:
    """Run the real thread loop until ``expected`` tasks are reported, then stop it."""
    worker.start()
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(collected["finished"]) + len(collected["failed"]) >= expected:
                return
            time.sleep(0.02)
        raise AssertionError(f"очередь не завершилась: {collected}")
    finally:
        worker.stop()
        worker.wait(5000)


def test_an_audio_task_is_saved_as_an_mp3_file(qapp, tmp_path, audio_http):
    """The queue of a SoundCloud master writes ``.mp3`` with the chosen bitrate (spec 5.2 p.4)."""
    worker = QueueWorker(None, FFMPEG, str(tmp_path), parallel=2, mp3_bitrate=320)
    collected = signals(worker)
    task_id = worker.enqueue(audio_entry())
    run_queue(worker, collected, 1)
    out = Path(collected["finished"][0][1])
    assert out.suffix == ".mp3"
    assert out.read_bytes() == b"ID3"
    assert collected["started"][0] == (task_id, "Трек.mp3")
    # The FFmpeg call gets the bitrate of the settings, and the audio stream is the plan.
    assert audio_http["bitrate"] == 320
    assert list(audio_http["audio"]) == ["audio-init.mp4", "audio-00000.m4a", "audio-00001.m4a"]
    assert not task_root(tmp_path, audio_entry()).exists()


def test_the_worker_default_is_the_middle_bitrate(qapp, tmp_path):
    """A worker built by the settings of the program muxes an audio source at 192 kbit/s."""
    worker = QueueWorker(None, FFMPEG, str(tmp_path))
    audio_ctx = worker._context(build_task(audio_entry(), tmp_path))
    assert audio_ctx.mp3_bitrate == DEFAULT_MP3_BITRATE
    # A video source keeps the bitrate of the settings, its command stays ``-c copy``.
    video = QueueWorker(None, FFMPEG, str(tmp_path), mp3_bitrate=320)
    ctx = video._context(build_task(entry(), tmp_path))
    assert ctx.mp3_bitrate == 320
    assert ctx.target_height == DEFAULT_TARGET_HEIGHT


def test_one_task_is_downloaded(qapp, tmp_path, http):
    worker = QueueWorker(None, FFMPEG, str(tmp_path), parallel=2)
    collected = signals(worker)
    task_id = worker.enqueue(entry())
    run_queue(worker, collected, 1)
    out = Path(collected["finished"][0][1])
    assert collected["finished"][0][0] == task_id
    assert out.read_bytes() == b"merged"
    assert out.parent == tmp_path
    # The segments report progress 1..3 of 3.
    assert sorted(done for _, done, _ in collected["progress"]) == [1, 2, 3]
    assert not task_root(tmp_path, entry()).exists()


def test_worker_started_before_a_task_still_runs_it(qapp, tmp_path, http):
    """The thread waits on an empty queue instead of exiting (the old bug)."""
    worker = QueueWorker(None, FFMPEG, str(tmp_path), parallel=1)
    collected = signals(worker)
    worker.start()
    try:
        # The empty queue must not finish the thread: give it time to reach the wait.
        time.sleep(0.3)
        assert worker.isRunning()
        task_id = worker.enqueue(entry())
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not collected["finished"]:
            time.sleep(0.02)
    finally:
        worker.stop()
        worker.wait(5000)
    assert collected["finished"][0][0] == task_id


def test_tasks_run_one_after_another(qapp, tmp_path, http):
    """The queue is strictly sequential (spec 6.2 p.1): the files appear in the queue order."""
    worker = QueueWorker(None, FFMPEG, str(tmp_path), parallel=1)
    collected = signals(worker)
    first = worker.enqueue(entry("s1"))
    second = worker.enqueue(entry("s2"))
    run_queue(worker, collected, 2)
    names = sorted(name for _, name in collected["started"])
    assert names == ["Клип (1).mp4", "Клип.mp4"]
    ids = [tid for tid, _ in collected["finished"]]
    assert ids == [first, second]


def test_cancel_stops_the_current_task(qapp, tmp_path, monkeypatch):
    worker = QueueWorker(None, FFMPEG, str(tmp_path), parallel=1)
    collected = signals(worker)
    task_id = worker.enqueue(entry())
    calls = {"n": 0}

    def fetch_text(url, headers, timeout=20.0):
        return {HLS_URL: MASTER, VARIANT: MEDIA}.get(url)

    def fetch_bytes(url, headers, byte_range=None, timeout=60.0):
        calls["n"] += 1
        if calls["n"] == 1:
            # The user presses "Cancel" while the first segment fails.
            worker.cancel(task_id)
            raise RuntimeError("segment error")
        return SEGMENTS[url]

    def assemble(files, out_path, ffmpeg, work_dir, audio_files=(), mp3_bitrate=None, on_line=None):
        out_path.write_bytes(b"merged")
        return type("R", (), {"out_path": out_path, "log": "ok"})()

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    monkeypatch.setattr(worker_mod, "fetch_bytes", fetch_bytes)
    monkeypatch.setattr("pydownloader.download.runner.assemble", assemble)
    run_queue(worker, collected, 1)
    assert collected["failed"] == [(task_id, "отменено")]
    assert not task_root(tmp_path, entry()).exists()
    assert any("Отменено" in line for line in collected["log"])
    # The cancelled task is not downloaded again: only one segment request was made.
    assert calls["n"] == 1


def test_failure_is_reported(qapp, tmp_path, monkeypatch):
    worker = QueueWorker(None, FFMPEG, str(tmp_path), parallel=1)
    collected = signals(worker)
    task_id = worker.enqueue(entry())

    def fetch_text(url, headers, timeout=20.0):
        return None

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    run_queue(worker, collected, 1)
    assert collected["failed"] == [(task_id, "Не получен манифест: " + VARIANT)]
    assert any("Ошибка задачи" in line for line in collected["log"])


def test_pending_queue_order(qapp, tmp_path, http):
    worker = QueueWorker(None, FFMPEG, str(tmp_path), parallel=1)
    first = worker.enqueue(entry("s1"))
    second = worker.enqueue(entry("s2"))
    assert worker.pending() == [first, second]
    worker.cancel(second)
    assert worker.pending() == [first]


class FakeSniffer:
    """Only ``request_cookies``, ``page_headers`` and ``page_text`` are needed by the worker."""

    def __init__(self) -> None:
        #: HTML the window of the page has (the site answers the page only to the browser).
        self.page_html = ""

    def request_cookies(self, url, timeout=10.0):
        if "cdn.example.com" in url or "phncdn.com" in url:
            return [{"name": "cdn", "value": "c"}]
        return [{"name": "session", "value": "s"}]

    def page_headers(self, url, timeout=10.0):
        return {}

    def is_browser_open(self) -> bool:
        return False

    def page_text(self, url, timeout=10.0) -> str:
        return self.page_html


def test_context_merges_page_and_cdn_cookies(qapp, tmp_path):
    entry_obj = entry()
    entry_obj.headers["Cookie"] = "captured=1"
    worker = QueueWorker(FakeSniffer(), FFMPEG, str(tmp_path))
    ctx = worker._context(build_task(entry_obj, tmp_path))
    cookie = ctx.headers["Cookie"]
    assert "captured=1" in cookie
    assert "session=s" in cookie
    assert "cdn=c" in cookie


def test_recorded_signed_url_is_preferred(qapp, tmp_path):
    entry_obj = entry()
    constructed = "https://cdn.example.com/video/video/seg100.ts?token=abc"
    signed = "https://cdn.example.com/video/video/seg100.ts?h=1&e=2"
    entry_obj.record(signed)
    worker = QueueWorker(None, FFMPEG, str(tmp_path))
    assert worker._recorded_url(entry_obj, constructed) == signed


def test_recorded_playlist_of_another_row_is_not_tried(qapp, tmp_path):
    """A playlist of the page that is not this row's stream is not a fallback.

    phncdn gives every clip its own signature and the same file name
    (``index-v1-a1.m3u8``), so a page-wide lookup answers with the playlist of the
    clip that played first, and the plan of this row reads the segments of that clip.
    """
    entry_obj = entry()
    entry_obj.own["/video/other/index-v1-a1.m3u8"] = (
        "https://cdn.example.com/video/other/index-v1-a1.m3u8?h=1"
    )
    worker = QueueWorker(None, FFMPEG, str(tmp_path))
    found = worker._recorded_in_dir(entry_obj, "https://cdn.example.com/video/master.m3u8")
    assert found is None


class RefreshSniffer(FakeSniffer):
    """The worker also asks whether the browser is up and opens the page again."""

    def __init__(self) -> None:
        super().__init__()
        self.pages: list[str] = []

    def is_browser_open(self) -> bool:
        return True

    def go(self, url: str) -> None:
        self.pages.append(url)


def test_page_is_reopened_when_the_signature_is_spent(qapp, tmp_path, monkeypatch):
    """The queue runs one task at a time, so the URL recorded for the first task is
    spent by the time the second starts (spec 6.1): the page is opened again, the
    player asks for the same file, and the sniffer records the new signature.
    """
    entry_obj = entry()
    constructed = "https://cdn.example.com/video/video/seg100.ts?token=abc"
    fresh = "https://cdn.example.com/video/video/seg100.ts?h=9&e=99"
    sniffer = RefreshSniffer()
    monkeypatch.setattr(worker_mod, "RELOAD_WAIT", 1.0)
    monkeypatch.setattr(worker_mod, "RECORDED_POLL", 1.0)
    monkeypatch.setattr(worker_mod, "RECORDED_POLL_STEP", 0.05)

    def fetch_bytes(url, headers, byte_range=None, timeout=60.0):
        if url == fresh:
            return b"F"
        raise FetchError("403")

    def sleep(seconds: float) -> None:
        entry_obj.record(fresh)

    monkeypatch.setattr(worker_mod, "fetch_bytes", fetch_bytes)
    monkeypatch.setattr(worker_mod.time, "sleep", sleep)
    worker = QueueWorker(sniffer, FFMPEG, str(tmp_path))
    task = build_task(entry_obj, tmp_path)
    assert worker._fetch_bytes(task, entry_obj, constructed, {}, None) == b"F"
    assert sniffer.pages == [entry_obj.page_url]


PH_PAGE = "https://pornhub.com/view_video.php?viewkey=ab12"
#: phncdn keeps every file of a clip in one CDN directory and signs each path.
PH_DIR = "https://ev-h.phncdn.com/hls/c6541/videos/202012/22/378844182/1080P_4000K_378844182.mp4/"
#: The playlist the browser played: its single-use signature is spent for the queue.
PH_SPENT = PH_DIR + "index-v1-a1.m3u8?h=abc&e=1796022937&f=1"
#: The master the page carries for its own load: the signature of that request.
PH_MASTER = PH_DIR + "master.m3u8?validfrom=1&validto=1796023000&hash=xyz"
PH_MEDIA = PH_DIR + "index-v1-a1.m3u8?validfrom=1&validto=1796023000&hash=xyz"
PH_PAGE_HTML = (
    '<script>flashvars64.mediaMaster = "https:\\/\\/ev-h.phncdn.com\\/hls\\/c6541'
    '\\/videos\\/202012\\/22\\/378844182\\/1080P_4000K_378844182.mp4\\/master.m3u8'
    '?validfrom=1&validto=1796023000&hash=xyz";</script>'
)
PH_MASTER_BODY = (
    "#EXTM3U\n"
    "#EXT-X-STREAM-INF:BANDWIDTH=6000000,RESOLUTION=1920x1080\n"
    "index-v1-a1.m3u8?validfrom=1&validto=1796023000&hash=xyz\n"
)
PH_MEDIA_BODY = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n#EXT-X-MEDIA-SEQUENCE:1\n"
    "#EXTINF:10.0,\ninit-v1-a1.mp4?validfrom=1&validto=1796023000&hash=xyz\n"
    "#EXTINF:10.0,\n2a1.mp4?validfrom=1&validto=1796023000&hash=xyz\n"
    "#EXT-X-ENDLIST\n"
)
PH_SEGMENTS = {
    PH_DIR + "init-v1-a1.mp4?validfrom=1&validto=1796023000&hash=xyz": b"I",
    PH_DIR + "2a1.mp4?validfrom=1&validto=1796023000&hash=xyz": b"S",
}


def phncdn_entry(id: str = "s1") -> SourceEntry:
    """A row of phncdn whose playlist URL was played by the browser once."""
    registry = SourceRegistry(min_mp4_size=5 * 1024 * 1024)
    event = ResponseEvent(
        url=PH_SPENT,
        page_url=PH_PAGE,
        page_title="Клип",
        content_type="application/vnd.apple.mpegurl",
        request_headers={"referer": PH_PAGE},
    )
    process_event(
        event,
        registry,
        lambda u, headers: PH_MEDIA_BODY if u == PH_SPENT else None,
        QualityFilter(),
    )
    entry_obj = registry.entries()[0]
    entry_obj.id = id
    return entry_obj


def test_spent_signature_is_replaced_by_the_manifest_of_the_page(qapp, tmp_path, monkeypatch):
    """The page is asked with the HTTP client, not the browser, and its manifest works.

    phncdn answers HTTP 410 for every URL of a clip that the player already loaded,
    so the queue takes the master playlist the HTML of the page carries: it is
    signed for the page request the downloader made itself (spec 6.1).
    """
    entry_obj = phncdn_entry()
    asked: list[str] = []

    def fetch_text(url, headers, timeout=20.0):
        asked.append(url)
        if url == PH_PAGE:
            return PH_PAGE_HTML
        if url == PH_MASTER:
            return PH_MASTER_BODY
        if url == PH_MEDIA:
            return PH_MEDIA_BODY
        raise FetchError("HTTP 410", status=410)

    def fetch_bytes(url, headers, byte_range=None, timeout=60.0):
        if url in PH_SEGMENTS:
            return PH_SEGMENTS[url]
        raise FetchError("HTTP 410", status=410)

    def assemble(files, out_path, ffmpeg, work_dir, audio_files=(), mp3_bitrate=None, on_line=None):
        out_path.write_bytes(b"".join(Path(item).read_bytes() for item in files))
        return type("R", (), {"out_path": out_path, "log": "ok"})()

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    monkeypatch.setattr(worker_mod, "fetch_bytes", fetch_bytes)
    # The browser is not streaming in this test, so waiting for a new recorded URL
    # has nothing to wait for.
    monkeypatch.setattr(worker_mod, "RECORDED_POLL", 0.2)
    monkeypatch.setattr("pydownloader.download.runner.assemble", assemble)

    worker = QueueWorker(None, FFMPEG, str(tmp_path), parallel=1)
    collected = signals(worker)
    worker.enqueue(entry_obj)
    run_queue(worker, collected, 1)
    assert collected["failed"] == []
    assert Path(collected["finished"][0][1]).read_bytes() == b"IS"
    assert entry_obj.page_manifests == [PH_MASTER]
    # The page is asked once per task, not once per segment of the dead plan.
    assert asked.count(PH_PAGE) == 1


def test_the_page_is_asked_with_the_cookies_of_the_browser(qapp, tmp_path, monkeypatch):
    """The page is fetched by the HTTP client with the session of the browser (spec 7.2).

    phncdn signs the manifest for the session that asked for the page, so the page
    request must carry the cookie of the page and of the CDN, not only the headers
    of the captured request.
    """
    entry_obj = phncdn_entry()
    entry_obj.headers["Cookie"] = "captured=1"
    seen: dict[str, str] = {}

    def fetch_text(url, headers, timeout=20.0):
        seen["cookie"] = headers.get("Cookie", "")
        seen["url"] = url
        return PH_PAGE_HTML

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    worker = QueueWorker(FakeSniffer(), FFMPEG, str(tmp_path))
    task = build_task(entry_obj, tmp_path)
    worker._refresh_page(task, entry_obj)
    assert seen["url"] == PH_PAGE
    assert "captured=1" in seen["cookie"]
    assert "session=s" in seen["cookie"]
    assert entry_obj.page_manifests == [PH_MASTER]


#: Headers of the document request of the page, as the browser sent them.
PAGE_NAV = {
    "accept": "text/html",
    "sec-fetch-dest": "document",
    "user-agent": "Mozilla/5.0",
}


def test_the_page_is_asked_with_the_navigation_headers(qapp, tmp_path, monkeypatch):
    """A video page answers HTML to a navigation request, not to the player's headers.

    phncdn and the site answer the CDN request headers (``sec-fetch-dest: empty``,
    ``Accept: */*``) with HTTP 410, so the page is fetched with the headers of the
    document request the browser made for it, plus the cookies of the session
    (spec 6.1, 7.2).
    """
    entry_obj = phncdn_entry()

    class NavSniffer(FakeSniffer):
        def page_headers(self, url, timeout=10.0):
            return dict(PAGE_NAV)

    seen: dict[str, str] = {}

    def fetch_text(url, headers, timeout=20.0):
        seen.update(headers)
        seen["url"] = url
        return PH_PAGE_HTML

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    worker = QueueWorker(NavSniffer(), FFMPEG, str(tmp_path))
    task = build_task(entry_obj, tmp_path)
    worker._refresh_page(task, entry_obj)
    assert seen["url"] == PH_PAGE
    assert seen["sec-fetch-dest"] == "document"
    assert "session=s" in seen["Cookie"]
    assert entry_obj.page_manifests == [PH_MASTER]


def test_the_page_is_opened_once_per_task(qapp, tmp_path, monkeypatch):
    """Every retry of every segment must not reload the page of the browser.

    phncdn signs every path for one load of the page: the player is asked to fetch
    the files again once per task, and the other workers of the task wait for that
    reload, so the console does not fill with tens of page reloads for one video.
    """
    entry_obj = entry()
    sniffer = RefreshSniffer()
    monkeypatch.setattr(worker_mod, "RELOAD_WAIT", 0.2)
    monkeypatch.setattr(worker_mod, "RECORDED_POLL", 0.2)
    monkeypatch.setattr(worker_mod, "RECORDED_POLL_STEP", 0.05)

    def fetch_text(url, headers, timeout=20.0):
        raise FetchError("HTTP 410", status=410)

    def fetch_bytes(url, headers, byte_range=None, timeout=60.0):
        raise FetchError("HTTP 410", status=410)

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    monkeypatch.setattr(worker_mod, "fetch_bytes", fetch_bytes)
    monkeypatch.setattr(worker_mod.time, "sleep", lambda seconds: None)
    worker = QueueWorker(sniffer, FFMPEG, str(tmp_path))
    task = build_task(entry_obj, tmp_path)
    for index in range(4):
        url = f"https://cdn.example.com/video/video/seg{index}.ts?h=1"
        with pytest.raises(FetchError):
            worker._fetch_bytes(task, entry_obj, url, {}, None)
    assert sniffer.pages == [entry_obj.page_url]


def test_a_spent_recorded_url_is_not_offered_again(qapp, tmp_path):
    """A recorded URL the CDN refused with HTTP 4xx is not a signed file any more."""
    entry_obj = entry()
    signed = "https://cdn.example.com/video/video/seg100.ts?h=1&e=2"
    entry_obj.record(signed)
    entry_obj.mark_dead(signed)
    # The URL is recorded for this row, so only the refusal may keep it out of a plan.
    assert entry_obj.recorded_url(signed) is None


def test_the_page_html_is_read_from_the_browser_window(qapp, tmp_path, monkeypatch):
    """The site refuses the HTML of a video page to a plain client (HTTP 410).

    The window of the browser shows the page the player loaded, and its player JSON
    carries the master of the clip with a time window: the addresses of this load
    are the files the queue can fetch, so the DOM of the page is read in the thread
    that owns the browser (spec 6.1).
    """
    entry_obj = phncdn_entry()
    sniffer = FakeSniffer()
    sniffer.page_html = PH_PAGE_HTML

    def fetch_text(url, headers, timeout=20.0):
        raise FetchError("HTTP 410", status=410)

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    worker = QueueWorker(sniffer, FFMPEG, str(tmp_path))
    task = build_task(entry_obj, tmp_path)
    assert worker._refresh_page(task, entry_obj) == [PH_MASTER]
    assert entry_obj.page_manifests == [PH_MASTER]


def test_a_windowed_address_is_not_replaced_by_a_spent_one(qapp):
    """phncdn signs one path two ways, and serves it from many mirror hosts.

    The player consumes the single-use address (``h``/``e``/``f``), the windowed
    address of the page answers to the queue, and ``hv-h`` of a path is the same
    file as ``ev-h`` of it, so the windowed URL is kept in the row.
    """
    entry_obj = phncdn_entry()
    entry_obj.record(PH_MEDIA)
    spent = PH_DIR.replace("ev-h", "hv-h") + "index-v1-a1.m3u8?h=zzz&e=1&f=1"
    entry_obj.record(spent)
    assert entry_obj.recorded_url(spent) == PH_MEDIA


def test_the_plan_is_built_of_the_windowed_addresses(qapp, tmp_path, monkeypatch):
    """The plan is made of the addresses the page carries, not of the spent ones.

    The browser played the clip minutes before the queue reached the row: every
    address the row holds answers HTTP 410, and a plan of those segments fails on
    the first file. The page carries the master with a time window, and the plan
    is built from the playlist that answers, so every item of the plan is fetchable.
    """
    entry_obj = phncdn_entry()

    def fetch_text(url, headers, timeout=20.0):
        if url == PH_PAGE:
            return PH_PAGE_HTML
        if url == PH_MASTER:
            return PH_MASTER_BODY
        if url == PH_MEDIA:
            return PH_MEDIA_BODY
        raise FetchError("HTTP 410", status=410)

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    monkeypatch.setattr(worker_mod, "RECORDED_POLL", 0.2)
    worker = QueueWorker(FakeSniffer(), FFMPEG, str(tmp_path), parallel=1)
    task = build_task(entry_obj, tmp_path)
    ctx = worker._context(task)
    plan = make_plan(entry_obj, ctx)
    urls = [item.url for item in plan]
    assert urls == list(PH_SEGMENTS)
    assert all(is_windowed(url) for url in urls)


#: phncdn keeps every quality of the clip in its own folder and signs each master
#: of the page with a time window: the page of the row carries four of them.
PH_QUALITY_HTML = (
    '<script>flashvars64.mediaMaster = "https:\\/\\/ev-h.phncdn.com\\/hls\\/videos\\/202109\\/14'
    '\\/394692231\\/240P_1000K_394692231.mp4\\/master.m3u8?validfrom=1&validto=99&hash=a";'
    'flashvars64.qualityOptions = ['
    '"https:\\/\\/ev-h.phncdn.com\\/hls\\/videos\\/202109\\/14\\/394692231'
    '\\/720P_4000K_394692231.mp4\\/master.m3u8?validfrom=1&validto=99&hash=b",'
    '"https:\\/\\/ev-h.phncdn.com\\/hls\\/videos\\/202109\\/14\\/394692231'
    '\\/1080P_4000K_394692231.mp4\\/master.m3u8?validfrom=1&validto=99&hash=c",'
    '"https:\\/\\/ev-h.phncdn.com\\/hls\\/videos\\/202109\\/14\\/394692231'
    '\\/480P_2000K_394692231.mp4\\/master.m3u8?validfrom=1&validto=99&hash=d"];</script>'
)
PH_1080_DIR = "https://ev-h.phncdn.com/hls/videos/202109/14/394692231/1080P_4000K_394692231.mp4/"
PH_1080_MASTER = PH_1080_DIR + "master.m3u8?validfrom=1&validto=99&hash=c"
PH_1080_MEDIA = PH_1080_DIR + "index-v1-a1.m3u8?validfrom=1&validto=99&hash=c"


def quality_html_for(height: int) -> str:
    """The page of a phncdn clip with the master of one quality."""
    return PH_QUALITY_HTML.replace("1080P_4000K", f"{height}P_4000K")


def test_the_page_gives_the_highest_quality_first(qapp, tmp_path, monkeypatch):
    """The plan is built of the best quality the page carries, not of the first.

    phncdn writes the masters of every quality in the page, and the folder name
    says the height (``1080P_4000K_394692231.mp4``). The page addresses are asked
    in the order of the height: the first answer wins, so the low quality is taken
    when the address of the high quality is tried last.
    """
    entry_obj = phncdn_entry()
    seen: list[str] = []

    def fetch_text(url, headers, timeout=20.0):
        seen.append(url)
        if url == PH_PAGE:
            return PH_QUALITY_HTML
        # phncdn answers the address signed with a time window; the single-use
        # address the player took from the page is refused with HTTP 410.
        if "validfrom" not in url:
            raise FetchError("HTTP 410", status=410)
        if "master.m3u8" in url:
            return PH_MASTER_BODY
        if "index-v1-a1.m3u8" in url:
            return PH_MEDIA_BODY
        raise FetchError("HTTP 410", status=410)

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    monkeypatch.setattr(worker_mod, "RECORDED_POLL", 0.2)
    worker = QueueWorker(FakeSniffer(), FFMPEG, str(tmp_path), parallel=1)
    task = build_task(entry_obj, tmp_path)
    ctx = worker._context(task)
    plan = make_plan(entry_obj, ctx)
    assert plan
    assert all(item.url.startswith(PH_1080_DIR) for item in plan)
    assert PH_1080_MASTER in seen


def test_the_best_quality_that_answers_is_taken(qapp, tmp_path, monkeypatch):
    """The quality of the plan is the best the page gives, not the smallest.

    phncdn writes four masters in the page, and the player has taken the address
    of 1080p for its own load: that address is refused to the queue, and the plan
    must go down the qualities in order, not start from the smallest one, which is
    what the shortest path in the page suggested.
    """
    entry_obj = phncdn_entry()
    taken = "https://ev-h.phncdn.com/hls/videos/202109/14/394692231/1080P_4000K_394692231.mp4/"

    def fetch_text(url, headers, timeout=20.0):
        if url == PH_PAGE:
            return PH_QUALITY_HTML
        if "validfrom" not in url:
            raise FetchError("HTTP 410", status=410)
        if url.startswith(taken):
            raise FetchError("HTTP 410", status=410)
        if "master.m3u8" in url:
            return PH_MASTER_BODY
        if "index-v1-a1.m3u8" in url:
            return PH_MEDIA_BODY
        raise FetchError("HTTP 410", status=410)

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    monkeypatch.setattr(worker_mod, "RECORDED_POLL", 0.2)
    worker = QueueWorker(FakeSniffer(), FFMPEG, str(tmp_path), parallel=1)
    task = build_task(entry_obj, tmp_path)
    ctx = worker._context(task)
    plan = make_plan(entry_obj, ctx)
    best = "https://ev-h.phncdn.com/hls/videos/202109/14/394692231/720P_4000K_394692231.mp4/"
    assert plan
    assert all(item.url.startswith(best) for item in plan)


def test_the_quality_cap_of_the_settings_is_kept(qapp, tmp_path, monkeypatch):
    """The plan uses the quality cap of the settings, not the highest the site gives.

    phncdn writes the masters of 240p, 480p, 720p and 1080p in the page, and all
    of them answer this client. A user who set 720p as the cap must get the 720p
    stream, and the plan must not take 1080p just because the page lists it.
    """
    entry_obj = phncdn_entry()

    def fetch_text(url, headers, timeout=20.0):
        if url == PH_PAGE:
            return PH_QUALITY_HTML
        if "validfrom" not in url:
            raise FetchError("HTTP 410", status=410)
        if "master.m3u8" in url:
            return PH_MASTER_BODY
        if "index-v1-a1.m3u8" in url:
            return PH_MEDIA_BODY
        raise FetchError("HTTP 410", status=410)

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    monkeypatch.setattr(worker_mod, "RECORDED_POLL", 0.2)
    worker = QueueWorker(FakeSniffer(), FFMPEG, str(tmp_path), parallel=1, target_height=720)
    task = build_task(entry_obj, tmp_path)
    ctx = worker._context(task)
    plan = make_plan(entry_obj, ctx)
    capped = "https://ev-h.phncdn.com/hls/videos/202109/14/394692231/720P_4000K_394692231.mp4/"
    assert plan
    assert all(item.url.startswith(capped) for item in plan)


def test_a_windowed_page_master_is_asked_before_the_spent_browser_playlist(
    qapp, tmp_path, monkeypatch
):
    """The plan comes from the page, not from the segments the browser spent.

    A row of phncdn is added after the player has played the clip: the recorded
    playlist and its 17 segment URLs are signed for the load of the player
    (``h``/``e``/``f``), and every one of them answers HTTP 410 to the queue. The
    page carries the addresses of its own load with a time window, and those answer.
    The task must be planned from the page, not glued from the spent segments.
    """
    entry_obj = phncdn_entry()
    spent_dir = "https://hv-h.phncdn.com/hls/videos/202406/27/454423231/1080P_4000K_454423231.mp4/"
    entry_obj.url = spent_dir + "index-v1-a1.m3u8?h=sig&e=1796030339&f=1"
    entry_obj.normalized = entry_obj.url
    entry_obj.page_manifests = []
    best = PH_1080_DIR

    def fetch_text(url, headers, timeout=20.0):
        if url == PH_PAGE:
            return PH_QUALITY_HTML
        # The address of the player is spent: the queue is refused.
        if url.startswith(spent_dir):
            raise FetchError("HTTP 410", status=410)
        if "validfrom" not in url:
            raise FetchError("HTTP 410", status=410)
        if "master.m3u8" in url:
            return PH_MASTER_BODY
        if "index-v1-a1.m3u8" in url:
            return PH_MEDIA_BODY
        raise FetchError("HTTP 410", status=410)

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    monkeypatch.setattr(worker_mod, "RECORDED_POLL", 0.2)
    worker = QueueWorker(FakeSniffer(), FFMPEG, str(tmp_path), parallel=1)
    task = build_task(entry_obj, tmp_path)
    ctx = worker._context(task)
    plan = make_plan(entry_obj, ctx)
    assert plan
    assert all(item.url.startswith(best) for item in plan)


def test_the_page_plan_beats_the_playlist_the_browser_answered(qapp, tmp_path, monkeypatch):
    """A playlist the player fetched is not the source of the queue.

    The browser playlist answers (HTTP 200): its body lists the segments of the
    load the player made, and every one of those addresses is spent. A queue that
    plans from that playlist fails on the first segment (HTTP 410), as the log of
    the installed copy shows. The page carries the addresses of its own load with
    a time window, and the plan is built of those.
    """
    entry_obj = phncdn_entry()
    browser = PH_SPENT
    best = PH_DIR
    seen: list[str] = []

    def fetch_text(url, headers, timeout=20.0):
        seen.append(url)
        if url == PH_PAGE:
            return PH_PAGE_HTML
        if url == browser:
            return PH_MEDIA_BODY
        if "validfrom" in url:
            if url.endswith("master.m3u8"):
                return PH_MASTER_BODY
            return PH_MEDIA_BODY
        raise FetchError("HTTP 410", status=410)

    def fetch_bytes(url, headers, byte_range=None):
        if "validfrom" in url:
            return b"x"
        raise FetchError("HTTP 410", status=410)

    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    monkeypatch.setattr(worker_mod, "fetch_bytes", fetch_bytes)
    monkeypatch.setattr(worker_mod, "RECORDED_POLL", 0.2)
    worker = QueueWorker(FakeSniffer(), FFMPEG, str(tmp_path), parallel=1)
    task = build_task(entry_obj, tmp_path)
    ctx = worker._context(task)
    assert ctx.refresh is not None
    ctx.refresh()
    plan = make_plan(entry_obj, ctx)
    assert plan
    assert seen[0] == PH_PAGE
    assert all(item.url.startswith(best) for item in plan)
    assert browser not in seen[1:]


def test_a_phncdn_task_is_downloaded_from_the_page_of_the_browser(qapp, tmp_path, monkeypatch):
    """One task of phncdn runs to the end: the page gives the best quality, the
    segments come from the addresses the browser played.

    The row is added after the player has streamed the clip. Every recorded
    address of the row is signed for that load (``h``/``e``/``f``), and the queue
    is refused on all of them. The window of the browser carries the masters of
    four qualities with a time window; the plan is the 1080p master, and the
    segment names it lists are downloaded through the signed addresses the player
    asked for the same files (spec 6.1, 6.2 p.5).
    """
    entry_obj = phncdn_entry()
    names = ["init-v1-a1.mp4", "seg-1-v1-a1.m4s", "seg-2-v1-a1.m4s"]
    signed = {name: PH_1080_DIR + name + "?h=sig&e=1796030400&f=1" for name in names}
    for name in names:
        entry_obj.record(signed[name])
    # the master of the page points at the media playlist signed with its own window
    master_body = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=6000000,RESOLUTION=1920x1080\n"
        "index-v1-a1.m3u8?validfrom=1&validto=99&hash=c\n"
    )
    media_body = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n#EXT-X-MEDIA-SEQUENCE:1\n"
        "#EXT-X-MAP:URI=\"init-v1-a1.mp4\"\n"
        "#EXTINF:10.0,\nseg-1-v1-a1.m4s\n#EXTINF:10.0,\nseg-2-v1-a1.m4s\n#EXT-X-ENDLIST\n"
    )
    seen: list[str] = []

    def fetch_text(url, headers, timeout=20.0):
        seen.append(url)
        if url == PH_PAGE:
            return PH_QUALITY_HTML
        if url == PH_1080_MASTER:
            return master_body
        if url == PH_1080_MEDIA:
            return media_body
        raise FetchError("HTTP 410", status=410)

    def fetch_bytes(url, headers, byte_range=None, timeout=60.0):
        if url in signed.values():
            return b"x"
        raise FetchError("HTTP 410", status=410)

    sniffer = FakeSniffer()
    sniffer.page_html = PH_QUALITY_HTML
    monkeypatch.setattr(worker_mod, "fetch_text", fetch_text)
    monkeypatch.setattr(worker_mod, "fetch_bytes", fetch_bytes)
    monkeypatch.setattr(worker_mod, "RECORDED_POLL", 0.2)

    def assemble(files, out_path, ffmpeg, work_dir, audio_files=(), mp3_bitrate=None, on_line=None):
        out_path.write_bytes(b"merged")
        return type("R", (), {"out_path": out_path, "log": "ok"})()

    monkeypatch.setattr("pydownloader.download.runner.assemble", assemble)

    worker = QueueWorker(sniffer, FFMPEG, str(tmp_path), parallel=1)
    task = build_task(entry_obj, tmp_path)
    ctx = worker._context(task)
    path = run_task(task, ctx)
    assert path.exists()
    assert not task.tmp_dir.exists()
    assert PH_1080_MASTER in seen
    assert seen[0] == PH_PAGE
