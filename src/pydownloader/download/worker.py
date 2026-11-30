"""The download worker: one sequential queue of tasks (spec 6.2 p.1, 4.4).

Only one video is downloaded at a time; the segments inside a task are
downloaded in parallel by the engine. The worker is a ``QThread``: it emits
Qt signals for the console and the progress of a card, and it never touches a
widget directly.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QWidget

from pydownloader.browser.sniffer import SnifferThread, browser_cookies, page_text_for
from pydownloader.config.settings import DEFAULT_MP3_BITRATE, DEFAULT_TARGET_HEIGHT
from pydownloader.download.engine import CancelledError, DownloadError, Task
from pydownloader.download.http import (
    FetchError,
    capture_headers,
    fetch_bytes,
    fetch_text,
    merge_cookies,
)
from pydownloader.download.runner import (
    RunContext,
    build_task,
    output_path,
    output_suffix,
    page_manifest_order,
    run_task,
)
from pydownloader.ffmpeg.locate import Ffmpeg, FfmpegNotFoundError
from pydownloader.i18n import tr
from pydownloader.manifest.page import page_manifest_urls
from pydownloader.manifest.registry import SourceEntry
from pydownloader.util.urls import dir_prefix, last_segment, name_pattern, path_extension

#: How long a segment waits for the sniffer to record its signed URL, in seconds.
RECORDED_POLL = 10.0
RECORDED_POLL_STEP = 0.25
#: How long the queue waits for the player to stream the files of a reopened page:
#: the page of a video site loads for seconds, and the player asks its first
#: segment after the page is ready, so the signature of the reload is recorded late.
RELOAD_WAIT = 20.0
#: How long the window is given to bring the document of the reopened page in: the
#: player JSON that carries the manifest addresses is read after the page is in it.
DOM_LOAD = 1.5

logger = logging.getLogger("pydownloader.worker")


class QueueWorker(QThread):
    """Runs the queue of download tasks, one task at a time."""

    log = Signal(str)
    progress = Signal(str, int, int)  # task id, segments done, segments total
    task_started = Signal(str, str)  # task id, file name
    task_finished = Signal(str, str)  # task id, path of the finished file
    task_failed = Signal(str, str)  # task id, message

    def __init__(
        self,
        sniffer: SnifferThread | None,
        ffmpeg: Ffmpeg,
        download_dir: str,
        parallel: int = 6,
        target_height: int = DEFAULT_TARGET_HEIGHT,
        mp3_bitrate: int = DEFAULT_MP3_BITRATE,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.sniffer = sniffer
        self.ffmpeg = ffmpeg
        self.download_dir = download_dir
        self.parallel = parallel
        self.target_height = target_height
        #: MP3 bitrate of an audio source, the setting of the program (spec 5.2 p.4).
        self.mp3_bitrate = mp3_bitrate
        self._queue: list[Task] = []
        self._cancelled: set[str] = set()
        self._lock = threading.Lock()
        #: Wakes the worker when a task is queued or the window is closing.
        self._cond = threading.Condition(self._lock)
        self._stop = False
        self._current: Task | None = None

    def set_sniffer(self, sniffer: SnifferThread | None) -> None:
        """Give the worker the browser thread that is opened later.

        The queue is created when the window opens and the browser is started
        only when the person presses the button, so the worker cannot get the
        thread in its constructor. The cookies of the page and of the CDN, and
        the page reopened for a fresh signature, all come from this thread.
        """
        self.sniffer = sniffer

    def enqueue(self, entry: SourceEntry) -> str:
        """Add a source to the queue, returning the id of the task."""
        task = build_task(entry, self._root())
        with self._cond:
            self._queue.append(task)
            self._cond.notify()
        logger.debug(tr("dl_task_queued", id=task.id, url=entry.url))
        return task.id

    def cancel(self, task_id: str) -> None:
        """Cancel a task: the current one stops and its temp files are deleted."""
        with self._cond:
            self._cancelled.add(task_id)
            self._queue = [task for task in self._queue if task.id != task_id]
            self._cond.notify_all()
        logger.debug(tr("dl_cancel_task", id=task_id))

    def stop(self) -> None:
        """Ask the worker to finish (the window is closing)."""
        with self._cond:
            self._stop = True
            self._cond.notify_all()

    def pending(self) -> list[str]:
        """Ids of the queued tasks, in the order of the queue."""
        with self._lock:
            return [task.id for task in self._queue]

    def _root(self) -> Path:
        return Path(self.download_dir)

    def run(self) -> None:
        logger.debug(tr("dl_queue_started"))
        while True:
            with self._cond:
                # The thread outlives the queue: it waits here until the user
                # presses «Скачать» (the old loop returned on an empty queue and
                # the thread died before the first task was added).
                while not self._stop and not self._queue:
                    self._cond.wait()
                if self._stop:
                    logger.debug(tr("dl_queue_stopped"))
                    return
                task = self._queue.pop(0)
                self._current = task
            self._run_one(task)

    def _run_one(self, task: Task) -> None:
        # The destination name is decided when the task starts, so a file created by
        # an earlier task in the queue does not get overwritten. The suffix follows
        # the source: an audio source is saved as ``.mp3`` (spec 5.2 p.4).
        task.out_path = output_path(self._root(), task.entry, output_suffix(task.entry))
        ctx = self._context(task)
        logger.info(
            tr(
                "dl_task_start",
                id=task.id,
                title=task.entry.title or task.entry.url,
                kind=task.entry.kind,
                name=task.out_path.name,
            )
        )
        self.task_started.emit(task.id, task.out_path.name)
        try:
            path = run_task(task, ctx)
            logger.info(tr("dl_task_ready", id=task.id, path=path))
            self.task_finished.emit(task.id, str(path))
        except CancelledError:
            logger.info(tr("dl_task_cancelled_log", id=task.id))
            self.log.emit(tr("dl_cancelled_title", title=task.entry.title or task.entry.url))
            self.task_failed.emit(task.id, tr("dl_cancelled"))
        except (DownloadError, FetchError, FfmpegNotFoundError) as exc:
            logger.error(tr("dl_task_failed", id=task.id, error=exc))
            title = task.entry.title or task.entry.url
            self.log.emit(tr("dl_task_error", title=title, error=exc))
            self.task_failed.emit(task.id, str(exc))
        except Exception as exc:  # an unexpected failure must reach the console
            logger.exception(tr("dl_task_crashed", id=task.id))
            title = task.entry.title or task.entry.url
            self.log.emit(tr("dl_task_error", title=title, error=exc))
            self.task_failed.emit(task.id, str(exc))

    def _mark_refused(self, entry: SourceEntry, exc: FetchError, url: str) -> None:
        """Forget a URL the CDN answered with 4xx (spec 6.1).

        phncdn signs every path of one load of the page: the answer HTTP 410 means
        the signature is spent, and asking the same URL again is useless. A network
        error is not a refusal, so the URL stays a candidate.
        """
        status = getattr(exc, "status", None)
        if status is not None and status >= 400:
            entry.mark_dead(url)

    def _page_headers(self, entry: SourceEntry) -> dict[str, str]:
        """Headers for the page of the video: the headers of a browser navigation.

        A video site answers the HTML of a page only to a navigation request
        (``Accept: text/html``, ``sec-fetch-dest: document``), and answers the
        headers of the player's media request with HTTP 410. So the headers of the
        document request the browser made for this page are read from the sniffer,
        and the cookies of the page host are added to them (spec 6.1, 7.2).
        """
        headers = dict(entry.headers)
        if self.sniffer is not None and entry.page_url:
            captured = self.sniffer.page_headers(entry.page_url)
            if captured:
                headers = capture_headers(captured, entry.page_url)
        cookies = browser_cookies(self.sniffer, (entry.page_url, entry.url))
        if cookies:
            headers = merge_cookies(headers, cookies)
        return headers

    def _session_headers(self, entry: SourceEntry) -> dict:
        """Headers of the session of the row: captured headers plus browser cookies.

        The page of the video and the CDN answer by cookie: the cookie of the page
        carries the session, the cookie of the CDN carries the stream signature.
        Both are merged into the headers of the request the page made, so the page
        fetched by the HTTP client gives the manifest URLs signed for this session
        (spec 7.2).
        """
        headers = dict(entry.headers)
        cookies = browser_cookies(self.sniffer, (entry.page_url, entry.url))
        if cookies:
            headers = merge_cookies(headers, cookies)
        return headers

    def _context(self, task: Task) -> RunContext:
        entry = task.entry
        # The page cookie carries the session, the CDN cookie the stream signature.
        # Both are merged into the captured request cookies instead of replacing them.
        headers = self._session_headers(entry)
        return RunContext(
            headers=headers,
            fetch_text=lambda url, h: self._fetch_text(task, entry, url, h),
            fetch_bytes=lambda url, h, rng: self._fetch_bytes(task, entry, url, h, rng),
            ffmpeg=self.ffmpeg,
            should_stop=lambda: self._should_stop(task),
            log=self.log.emit,
            progress=lambda done, total: self.progress.emit(task.id, done, total),
            parallel=self.parallel,
            target_height=self.target_height,
            mp3_bitrate=self.mp3_bitrate,
            refresh=lambda: self._refresh_page(task, entry),
        )

    def _should_stop(self, task: Task) -> bool:
        return self._stop or task.id in self._cancelled

    def _fetch_text(self, task: Task, entry: SourceEntry, url: str, headers: dict) -> str | None:
        recorded = self._recorded_url(entry, url)
        if recorded is not None and recorded != url:
            logger.debug(tr("dl_manifest_recorded_url", url=recorded))
            try:
                text = fetch_text(recorded, headers)
                entry.effective[url] = recorded
                return text
            except FetchError as exc:
                self._mark_refused(entry, exc, recorded)
                logger.debug(tr("dl_recorded_url_failed", error=exc, url=recorded))
        try:
            text = fetch_text(url, headers)
            entry.effective[url] = url
            return text
        except FetchError as exc:
            self._mark_refused(entry, exc, url)
            logger.debug(tr("dl_manifest_fetch_failed", url=url, error=exc))
            # The browser may have fetched another playlist of the same stream
            # (a nested master next to the media playlist). phncdn signs every
            # path, so a constructed URL is rejected while the recorded one works.
            alt = self._recorded_in_dir(entry, url)
            if alt is not None and alt != url:
                logger.debug(tr("dl_try_recorded_playlist", url=alt))
                try:
                    text = fetch_text(alt, headers)
                    entry.effective[url] = alt
                    return text
                except FetchError as second:
                    self._mark_refused(entry, second, alt)
                    logger.debug(tr("dl_recorded_playlist_failed", error=second, url=alt))
            # The signature of the recorded URL is spent: the queue downloads one
            # video at a time, so the URL captured minutes ago is rejected. The page
            # of the video is asked first, with the same headers and cookies the
            # browser used: the HTML of the player carries the manifest URLs signed
            # for this load of the page, and those URLs answer (spec 6.1).
            self._refresh_page(task, entry)
            for page_url in page_manifest_order(task.page_manifests, self.target_height):
                if page_url == url:
                    continue
                try:
                    text = fetch_text(page_url, headers)
                    entry.effective[url] = page_url
                    entry.record(page_url)
                    logger.debug(tr("dl_page_manifest_accepted", url=page_url))
                    return text
                except FetchError as second:
                    self._mark_refused(entry, second, page_url)
                    logger.debug(tr("dl_page_manifest_failed", url=page_url, error=second))
            # Nothing of the page worked: the browser is asked to open the page,
            # the player fetches the files again, and the sniffer records the
            # new signed URLs of this stream.
            fresh = self._refresh_and_wait(task, entry, url)
            if fresh is not None:
                logger.debug(tr("dl_manifest_recorded_url", url=fresh))
                try:
                    text = fetch_text(fresh, headers)
                    entry.effective[url] = fresh
                    return text
                except FetchError as third:
                    self._mark_refused(entry, third, fresh)
                    logger.debug(tr("dl_recorded_url_failed", error=third, url=fresh))
            self.log.emit(str(exc))
            return None

    def _recorded_in_dir(self, entry: SourceEntry, url: str) -> str | None:
        """Recorded playlist of the same directory, when the exact path is unknown.

        The files of this row only, on a copy of the map: the sniffer records new
        URLs while the task runs, and the shared page map holds the playlist of
        every clip the browser has played, with the same file name for all of them
        (``index-v1-a1.m3u8``), so a page-wide match plays one video inside another.
        A file of another name shape is not a candidate either: the master playlist
        of the row is not the media playlist that was asked for.
        """
        directory = dir_prefix(url)
        ext = path_extension(url)
        name = last_segment(url)
        pattern = name_pattern(url)
        with entry.lock:
            dead = set(entry.dead)
        candidates = [
            recorded
            for _, recorded in entry.own_snapshot()
            if path_extension(recorded) == ext
            and dir_prefix(recorded) == directory
            and recorded not in dead
        ]
        exact = [recorded for recorded in candidates if last_segment(recorded) == name]
        if exact:
            return exact[0]
        same_shape = [recorded for recorded in candidates if name_pattern(recorded) == pattern]
        return same_shape[0] if len(same_shape) == 1 else None

    def _fetch_bytes(
        self, task: Task, entry: SourceEntry, url: str, headers: dict, byte_range
    ) -> bytes:
        """Download one item, preferring the exact signed URL seen in browser traffic.

        A CDN that signs every path individually rejects a URL constructed from
        the playlist. When the signed URL is not recorded yet, the sniffer is
        polled for a few seconds; the engine retries the item after that.
        """
        recorded = entry.recorded_url(url)
        if recorded is not None and recorded != url:
            try:
                return fetch_bytes(recorded, headers, byte_range)
            except FetchError as exc:
                self._mark_refused(entry, exc, recorded)
                logger.debug(tr("dl_recorded_segment_failed", error=exc, url=recorded))
        try:
            return fetch_bytes(url, headers, byte_range)
        except FetchError as exc:
            self._mark_refused(entry, exc, url)
            # A segment URL signed for one load of the page is spent. The page is
            # asked by the HTTP client once per task, and the page is reopened in
            # the browser once per task: the player asks the files again, and the
            # recorded map of this row gives the addresses of this load (spec 6.1).
            self._refresh_page(task, entry)
            fresh = self._refresh_and_wait(task, entry, url)
            if fresh is not None:
                try:
                    return fetch_bytes(fresh, headers, byte_range)
                except FetchError as second:
                    self._mark_refused(entry, second, fresh)
                    logger.debug(tr("dl_recorded_segment_failed", error=second, url=fresh))
            raise exc

    def _refresh_page(self, task: Task, entry: SourceEntry, force: bool = False) -> list[str]:
        """Ask the page of the source for the manifest URLs it carries (spec 6.1).

        A CDN signs each path for one load of the page, so the URL the browser
        played is refused to the queue minutes later. The page is asked by the same
        HTTP client the queue uses, once per task, and the signed addresses written
        in the player JSON become the manifest URLs of this task.

        phncdn keeps the manifest address with a time window
        (``validfrom``/``validto``) in the page, and a video site refuses the HTML
        of a page to a plain client, so the DOM of the browser window is read when
        the HTTP client is refused. The addresses of this load of the page are the
        files that answer the queue. ``force`` asks the page again after the page
        has been reopened, so the new load gives its own addresses.
        """
        if task.page_fetched and not force:
            return task.page_manifests
        task.page_fetched = True
        if not entry.page_url:
            logger.debug(tr("dl_page_no_url", url=entry.url))
            return task.page_manifests
        text = ""
        try:
            text = fetch_text(entry.page_url, self._page_headers(entry))
        except FetchError as exc:
            logger.debug(tr("dl_page_fetch_failed", page=entry.page_url, error=exc))
        if not text:
            text = page_text_for(self.sniffer, entry.page_url)
        if not text:
            logger.debug(tr("dl_page_no_html", page=entry.page_url))
            return task.page_manifests
        found = page_manifest_urls(text, entry.page_url)
        if not found:
            logger.debug(tr("dl_page_no_manifest", page=entry.page_url))
            return task.page_manifests
        for url in found:
            entry.record(url)
        task.page_manifests = found
        entry.page_manifests = found
        logger.info(tr("dl_page_manifests", page=entry.page_url, count=len(found)))
        return found

    def _refresh_and_wait(self, task: Task, entry: SourceEntry, url: str) -> str | None:
        """Open the page of the source once and wait for its new signed URL.

        phncdn signs every path with a short expiry, so the URL recorded when the
        page played is spent by the time the queue reaches this task. The sniffer
        reopens the page: the player requests the same files, and the recorded URLs
        of this row are filled again. The row is asked for ``url``, so only the
        files of this source are taken (spec 6.1).

        The page is opened once per task. Every parallel worker that fails on a
        spent signature waits for that one reload: asking the page for each of the
        four retries of each of the 41 segments reloads the browser page more than
        a hundred times for one video, and the player never gets to the segments
        of the end of the clip.
        """
        if self.sniffer is None or not entry.page_url:
            logger.debug(tr("dl_refresh_no_browser", page=entry.page_url or entry.url))
            return None
        if not self.sniffer.is_browser_open():
            logger.debug(tr("dl_refresh_no_browser", page=entry.page_url))
            return None
        with self._lock:
            first = not task.page_reloaded
            task.page_reloaded = True
        if not first:
            # Another worker of this task has already reopened the page: wait for
            # its new signature, and take the URL the sniffer recorded.
            task.page_reload_done.wait(RELOAD_WAIT)
            return entry.recorded_url(url)
        # The spent URL must not be offered again by the recorded map, so the
        # poll returns the address of the new load and not the dead one.
        entry.mark_dead(url)
        self.sniffer.go(entry.page_url)
        logger.info(tr("dl_page_refresh", page=entry.page_url, url=url))
        # The page of the new load carries its own manifest addresses: the DOM of
        # the window is read, and the windowed URLs of the player JSON become the
        # recorded files of this row (spec 6.1). The document is not in the window
        # at the moment of the reload, so it is read again after the page has had
        # time to load.
        self._refresh_page(task, entry, force=True)
        time.sleep(DOM_LOAD)
        self._refresh_page(task, entry, force=True)
        found = None
        deadline = time.monotonic() + RELOAD_WAIT
        while time.monotonic() < deadline:
            if self._stop:
                break
            time.sleep(RECORDED_POLL_STEP)
            found = entry.recorded_url(url)
            if found is not None:
                break
        task.page_reload_done.set()
        return found

    def _recorded_url(self, entry: SourceEntry, url: str) -> str | None:
        found = entry.recorded_url(url)
        if found is not None:
            return found
        if not entry.own:
            return None
        # Only wait when the browser is streaming from the same directory: a
        # variant it never requested (another quality, an audio track) has its own
        # directory, and waiting there would only delay the fallback.
        ext = path_extension(url)
        directory = dir_prefix(url)
        if not any(
            path_extension(value) == ext and dir_prefix(value) == directory
            for _, value in entry.own_snapshot()
        ):
            return None
        logger.debug(tr("dl_waiting_recorded_url", seconds=RECORDED_POLL, url=url))
        deadline = time.monotonic() + RECORDED_POLL
        while time.monotonic() < deadline:
            time.sleep(RECORDED_POLL_STEP)
            found = entry.recorded_url(url)
            if found is not None:
                return found
        return None


__all__ = ["QueueWorker", "Task"]
