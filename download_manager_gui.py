#!/usr/bin/env python3
"""Macra Downloader -- desktop download manager app (PySide6/Qt).

The window: a link box, the list of downloads as cards (a bar that shows each connection's piece, speed,
time left, buttons), a queue that runs a few downloads at a time, a speed limit and a speed graph.
Downloads run in background threads: download_manager.py (files), media_downloader.py (video pages),
torrent_downloader.py (torrents). Every download is recorded in a SQLite database (download_store.py), and
interrupted ones continue at the next start. The look (colours, icons, drawn widgets) is in ui_widgets.py.

Run directly (requires a display):
    python3 download_manager_gui.py

This module is also the entry point packaged into the single-file
executable built with PyInstaller.
"""

import sys

if __name__ == '__main__' and len(sys.argv) > 1:
    # Started by a browser as its helper (Chrome passes the extension's origin,
    # Firefox the manifest path), or by Macra Browser with a request on stdin.
    # Handled before Qt is loaded so it starts fast.
    if sys.argv[1].startswith('chrome-extension://') or sys.argv[1].endswith('.json'):
        import native_host
        sys.exit(native_host.main())
    if sys.argv[1] == '--handoff':
        import browser_handoff
        sys.exit(browser_handoff.main())

import json
import os
import re
import shutil
import threading
import time
from collections import deque
from pathlib import Path

from PySide6.QtCore import (
    QFile, QObject, QProcess, QProcessEnvironment, QTimer, Signal, Qt, QUrl,
)
from PySide6.QtGui import QAction, QActionGroup, QCursor, QDesktopServices, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QFileDialog, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox, QPushButton, QScrollArea,
    QSystemTrayIcon, QVBoxLayout, QWidget,
)

from download_manager import (
    DownloadAborted, NetworkError, RateLimiter, download_file, partial_files, remove_partial,
)
import ui_widgets as ui
import browser_handoff
import browser_setup
import update_check
import media_downloader
import torrent_downloader
from download_store import DownloadStore, RESUMABLE

#: Public product identity (single place to rename the app).
APP_NAME = 'Macra Downloader'
APP_VERSION = '1.6.0'
APP_PUBLISHER = 'Macra Systems'
APP_HOMEPAGE = 'https://macrasystems.com/downloader/'
#: Where users get the browser extension (README section until it is in the browsers' stores).
EXTENSION_PAGE = 'https://github.com/macrasystems-star/macra-downloader#browser-integration'

#: What settings.json starts with. Cookies and links are never written there.
DEFAULTS = {'folder': '', 'connections': 32, 'quality': 'best', 'clipboard': True, 'max_active': 3,
            'limit_kb': 0, 'theme': 'macra', 'keep_running': True, 'notify': True, 'window': [980, 700]}
SPEED_LIMITS = (('No limit', 0), ('128 kB/s', 128), ('256 kB/s', 256), ('512 kB/s', 512), ('1 MB/s', 1024),
                ('2 MB/s', 2048), ('5 MB/s', 5120), ('10 MB/s', 10240))
#: Seconds to wait before each automatic retry when the connection stays away (about 4 hours in all).
RETRY_AFTER = (15, 30, 60, 120, 300, 600) + (900,) * 14

#: Characters Windows forbids in file names (also unsafe on most filesystems).
_UNSAFE_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
#: Device names Windows reserves regardless of extension.
_RESERVED_NAMES = {'CON', 'PRN', 'AUX', 'NUL',
                   *(f'COM{i}' for i in range(1, 10)),
                   *(f'LPT{i}' for i in range(1, 10))}


def _safe_filename(name, fallback='downloaded_file'):
    """Decode %-escapes and strip characters that are illegal in file names."""
    from urllib.parse import unquote
    name = _UNSAFE_NAME.sub('_', unquote(name or '')).strip().rstrip('. ')
    if not name:
        return fallback
    if os.path.splitext(name)[0].upper() in _RESERVED_NAMES:
        name = '_' + name
    return name[:200]


def _is_torrent_input(url: str) -> bool:
    """True for magnets / hashes / .torrent paths handled by libtorrent."""
    try:
        return torrent_downloader.is_torrent_source(url)
    except Exception:
        return False



# --------------------------------------------------------------------------
# Speed/ETA smoothing
# ---------------------------------------------------------------------------
#: How many seconds of history the speed average is computed over. A wider
#: window makes the speed (and therefore the ETA) feel calmer / more gradual.
SPEED_WINDOW = 2.5
#: Don't record a new sample more often than this (downsampling).
MIN_SAMPLE_GAP = 0.15
#: Exponential-moving-average weight applied to a fresh speed reading. Higher
#: values make the displayed speed follow the real speed more quickly.
SPEED_ALPHA = 0.55
#: Seconds between progress reports to the window (many connections would flood it).
REPORT_EVERY = 0.1


# --------------------------------------------------------------------------
# Worker that runs a download in a background thread and reports progress to
# the UI thread via queued Qt signals.
# ---------------------------------------------------------------------------
class DownloadWorker(QObject):
    # NOTE: this must stay `object`, not `int`. Qt maps a bare `int` signal
    # signature to a 32-bit C `int`, so any cumulative byte count above
    # 2**31 - 1 (2 GiB) silently wraps around to a negative number on its way
    # to the UI thread. Because the slot keeps `max(downloaded, value)`, the
    # displayed counter then freezes forever at 2147475456 bytes (the last
    # whole 8 KiB chunk below the limit) even though the download keeps
    # running fine. Windows 11 ISOs are ~8.4 GB, so this hit immediately.
    # `object` carries the Python int through untouched (64-bit safe).
    progress = Signal(object)    # cumulative bytes downloaded so far
    speed = Signal(float)        # instantaneous bytes/second
    finished_ok = Signal(str, str)  # (output path, filename)
    failed = Signal(str, str)    # (reason, filename)
    paused = Signal()            # worker was paused/canceled by the user
    named = Signal(str)          # the real name, once the site tells it
    created = Signal(str)        # an unfinished file or folder the video/torrent engine made

    def __init__(self, url, dest, filename, connections, headers=None, cookies=None):
        super().__init__()
        self.url = url
        self.headers = headers or {}     # from a browser hand-off (Referer, User-Agent)
        self.cookies = cookies or []
        self.dest = Path(dest)
        self.filename = filename
        self.connections = connections
        self._lock = threading.Lock()
        self._running = True
        self._paused = False     # pause flag: aborts network loops cooperatively
        self._current = 0
        self._speed_smooth = 0.0
        self._samples = deque()   # (monotonic_time, cumulative_bytes) history
        self._abs_baseline_set = False  # first _set_current() call seen?
        self.total = None
        self._reported = 0.0      # when progress was last sent to the window
        self.transfer = None      # download_manager.Transfer: the pieces, for the bar
        self.transient = False    # it failed because of the connection: worth another try later
        # set by the window before run():
        self.limiter = None
        self.quality = 'best'
        self.fixed_name = False
        self.expect_same = False

    def stop(self):
        with self._lock:
            self._running = False

    def pause(self):
        """Request a cooperative pause (DownloadAborted -> Paused status)."""
        with self._lock:
            self._paused = True
            self._running = False

    def _cancel_check(self):
        with self._lock:
            return not self._running or self._paused

    def _was_paused(self):
        with self._lock:
            return self._paused

    def run(self):
        try:
            if _is_torrent_input(self.url):
                final = self._run_torrent()
            elif media_downloader.is_ytdlp_url(self.url):
                final = self._run_media()
            else:
                final = self._run_file()
        except Exception as exc:  # noqa: BLE001
            if self._cancel_check() or isinstance(exc, (DownloadAborted, media_downloader.DownloadAborted)):
                self._emit_paused_or_canceled()
            else:
                self.transient = isinstance(exc, NetworkError)
                self.failed.emit(str(exc) or repr(exc), self.filename)
            return
        self.finished_ok.emit(str(final), os.path.basename(str(final)))

    def _run_file(self):
        rename = None if self.fixed_name else _safe_filename

        def started(remote, transfer):
            self.transfer = transfer
            self.total = remote.size
            self._set_current(sum(transfer.done))       # including what an earlier run fetched
            if rename and remote.name:
                self.named.emit(rename(remote.name))

        return download_file(self.url, self.dest / self.filename, connections=self.connections,
                             show_progress=False, progress_callback=self._progress,
                             cancel_check=self._cancel_check, headers=self.headers, cookies=self.cookies,
                             limiter=self.limiter, start_callback=started, overwrite=False, rename=rename,
                             expect_same=self.expect_same)

    def _emit_paused_or_canceled(self):
        """Distinguish Pause (resume later) from Cancel on worker teardown."""
        if self._was_paused():
            self.paused.emit()
        else:
            self.failed.emit('canceled by user', self.filename)

    def _set_total(self, n):
        with self._lock:
            self.total = int(n)

    def _set_current(self, n):
        """Replace (not add to) the downloaded-bytes counter.

        Used by engines (torrent) that report an authoritative absolute
        byte count rather than a per-chunk delta -- notably on resume,
        where the previous session's persisted count must be corrected to
        whatever the engine itself now reports as verified on disk,
        instead of having new deltas pile on top of a stale/duplicated
        baseline.

        The very first call after a (re)start may jump by a large amount
        (a resume's already-verified bytes, reported all at once); that
        jump must not register as a burst of "speed", so the sample
        window is re-baselined only for that first call. Every call after
        that behaves like normal windowed speed smoothing.
        """
        now = time.monotonic()
        with self._lock:
            first = not self._abs_baseline_set
            self._abs_baseline_set = True
            backward = int(n) < self._current
            self._current = int(n)
            if first or backward:
                self._samples.clear()
            if (not self._samples
                    or now - self._samples[-1][0] >= MIN_SAMPLE_GAP):
                self._samples.append((now, self._current))
            cutoff = now - SPEED_WINDOW
            while self._samples and self._samples[0][0] < cutoff:
                self._samples.popleft()
            spd = self._speed_smooth
            if len(self._samples) >= 2:
                t0, b0 = self._samples[0]
                t1, b1 = self._samples[-1]
                dt = t1 - t0
                if dt > 0:
                    windowed = (b1 - b0) / dt
                    self._speed_smooth = (
                        self._speed_smooth * (1.0 - SPEED_ALPHA)
                        + windowed * SPEED_ALPHA)
                    spd = self._speed_smooth
            if first:
                spd = 0.0
        self.progress.emit(self._current)
        self.speed.emit(spd)

    def _run_torrent(self):
        def created(name, path):
            self.named.emit(name)
            if path:
                self.created.emit(path)

        return torrent_downloader.download_torrent(
            self.url, str(self.dest), progress_callback=self._set_current, total_callback=self._set_total,
            cancel_check=self._cancel_check, rate=self.limiter.rate if self.limiter else 0,
            created_callback=created)

    def _run_media(self):
        self._current = 0               # yt-dlp reports what is already there as well
        return media_downloader.download_media(
            self.url, self.dest, progress_callback=self._progress, total_callback=self._set_total,
            cancel_check=self._cancel_check, quality=self.quality, limiter=self.limiter,
            created_callback=self.created.emit, title_callback=self.named.emit)

    def _progress(self, n):
        now = time.monotonic()
        with self._lock:
            self._current = max(0, self._current + n)
            if n < 0:                       # started again: not a speed of minus something
                self._samples.clear()
            # Downsample: only record a sample every MIN_SAMPLE_GAP seconds.
            if (not self._samples
                    or now - self._samples[-1][0] >= MIN_SAMPLE_GAP):
                self._samples.append((now, self._current))
            # Keep only the last SPEED_WINDOW seconds of history.
            cutoff = now - SPEED_WINDOW
            while self._samples and self._samples[0][0] < cutoff:
                self._samples.popleft()
            # Average speed across the whole window (start -> end of history).
            spd = self._speed_smooth
            if len(self._samples) >= 2:
                t0, b0 = self._samples[0]
                t1, b1 = self._samples[-1]
                dt = t1 - t0
                if dt > 0:
                    windowed = (b1 - b0) / dt
                    # EMA smooths out short bursts / dips on the display.
                    self._speed_smooth = (
                        self._speed_smooth * (1.0 - SPEED_ALPHA)
                        + windowed * SPEED_ALPHA)
                    spd = self._speed_smooth
            if now - self._reported < REPORT_EVERY and n >= 0:
                return
            self._reported = now
        self.progress.emit(self._current)
        self.speed.emit(spd)


class DownloadItem:
    """One download and the card that shows it."""

    def __init__(self, name, url, dest, connections):
        self.name = name                # shown; the finished file's name once complete
        self.part_name = name           # the unfinished pieces are stored under this name
        self.fixed_name = False         # chosen by the user or browser: the server may not change it
        self.url = url
        self.dest = Path(dest)
        self.connections = connections
        self.quality = 'best'           # video pages only
        self.total = None
        self.downloaded = 0
        self.speed = 0.0
        self.status = 'Queued'
        self.error = ''                 # why it failed
        self.retries = 0                # automatic tries after the connection was lost
        self.retry_at = 0.0             # time.monotonic() of the next one
        self.worker = None
        self.thread = None              # background thread running worker.run()
        self.db_id = None               # row id in the persistent download store
        self.file_path = None           # the finished file (or a torrent's folder)
        self.files = []                 # unfinished files made by the video / torrent engines
        self.headers = {}               # browser hand-off: Referer / User-Agent
        self.cookies = []               # browser hand-off: kept in memory only, never in the database
        self.signed_in = False          # it was started with a site's cookies (they are gone after a restart)
        self.update_sha256 = None       # an app update download: its expected checksum
        self.card = None
        self._last_db_save = 0.0        # throttle for DB progress persistence

    @property
    def is_torrent(self):
        return _is_torrent_input(self.url)

    @property
    def is_media(self):
        return not self.is_torrent and media_downloader.is_ytdlp_url(self.url)

    @property
    def unfinished(self):
        return self.status not in ('Complete', 'Missing')


class _Bridge(QObject):
    """Carries results from background threads to the UI thread (queued signals)."""
    handoff = Signal(object)           # a cleaned browser_handoff request
    update_found = Signal(object, bool)  # (update_check.fetch_latest() result, manual check)
    update_none = Signal(str)          # no update / error text (manual checks only)
    playlist = Signal(str, object, str)  # (title, [(address, title)], quality)
    playlist_failed = Signal(str)


# ---------------------------------------------------------------------------
# Main window of the download manager.
# ---------------------------------------------------------------------------
class DownloadWindow(QMainWindow):

    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(720, 520)
        self.settings = {**DEFAULTS, **update_check.load_settings()}
        size = self.settings['window']
        try:
            self.resize(int(size[0]), int(size[1]))
        except (TypeError, ValueError, IndexError):
            self.resize(*DEFAULTS['window'])
        self._items = []                # oldest first, which is also the queue's order
        self._filter = 'all'
        self._quitting = False
        self._default_dest = str(Path.home() / 'Downloads')
        self._last_clip = ''
        self.limiter = RateLimiter(self._limit_rate())
        self.store = DownloadStore()
        self._bridge = _Bridge()
        self._build_ui()
        self._apply_style()
        self._build_tray()
        self._restore_sessions()
        self._install_clipboard_monitor()
        # Browsers (extension helper, Macra Browser, a second launch) hand downloads to this window.
        self._bridge.handoff.connect(self._on_handoff)
        self._bridge.update_found.connect(self._on_update_found)
        self._bridge.update_none.connect(self._on_update_none)
        self._bridge.playlist.connect(self._on_playlist)
        self._bridge.playlist_failed.connect(lambda text: self._say(text, 10000))
        self._handoff = browser_handoff.HandoffServer(self._bridge.handoff.emit)
        try:
            self._handoff.start()
        except OSError as exc:
            self._handoff = None
            print(f'{APP_NAME}: browser hand-off unavailable: {exc}', file=sys.stderr)
        self._update_info = None
        QTimer.singleShot(8000, lambda: self._check_updates(manual=False))
        # URLs / magnets / .torrent files given on the command line (.desktop file, browser hook).
        for arg in sys.argv[1:]:
            arg = arg.strip().strip('"').strip("'")
            if _looks_like_url(arg):
                self._add_download(url=arg)
        # One tick a second: speeds, time left, the graph, and starting what is due.
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self._tick()

    def _say(self, text, ms=5000):
        self.statusBar().showMessage(text, ms)

    def _save_setting(self, key, value):
        self.settings[key] = value
        stored = update_check.load_settings()   # the update check keeps its own entries in this file
        stored[key] = value
        update_check.save_settings(stored)

    # ----- UI construction ------------------------------------------------
    def _build_ui(self):
        self._build_menus()
        central = QWidget()
        central.setObjectName('root')
        self.setCentralWidget(central)
        self.setAcceptDrops(True)
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 12, 14, 8)
        root.setSpacing(10)

        # ---- header: name, total speed, graph ----
        head = QHBoxLayout()
        head.setSpacing(20)
        left = QVBoxLayout()
        left.setSpacing(2)
        brand = QLabel('MACRA DOWNLOADER')
        brand.setObjectName('brand')
        self.speed_total = QLabel('0 B/s')
        self.speed_total.setObjectName('speed')
        self.speed_total.setMinimumWidth(190)
        self.summary = QLabel('')
        self.summary.setObjectName('muted')
        for w in (brand, self.speed_total, self.summary):
            left.addWidget(w)
        head.addLayout(left)
        self.graph = ui.SpeedGraph()
        head.addWidget(self.graph, 1)
        root.addLayout(head)

        # ---- add a download ----
        panel = QFrame()
        panel.setObjectName('panel')
        form = QVBoxLayout(panel)
        form.setContentsMargins(12, 12, 12, 12)
        form.setSpacing(10)
        line = QHBoxLayout()
        self.url_edit = QLineEdit()
        self.url_edit.setObjectName('url')
        self.url_edit.setPlaceholderText('Paste links, a magnet link or a video page')
        self.url_edit.setAccessibleName('Link to download')
        self.url_edit.returnPressed.connect(self._add_from_box)
        line.addWidget(self.url_edit, 1)
        self._add_btn = QPushButton(' Add download')
        self._add_btn.setObjectName('primary')
        self._add_btn.setCursor(Qt.PointingHandCursor)
        self._add_btn.clicked.connect(self._add_from_box)
        line.addWidget(self._add_btn)
        form.addLayout(line)

        options = QGridLayout()
        options.setHorizontalSpacing(8)
        options.setVerticalSpacing(8)
        self.dest_edit = QLineEdit(str(self.settings['folder'] or self._default_dest))
        self.dest_edit.setAccessibleName('Folder downloads are saved to')
        self.dest_edit.editingFinished.connect(
            lambda: self._save_setting('folder', self.dest_edit.text().strip()))
        self.folder_btn = QPushButton(' Change...')
        self.folder_btn.setToolTip('Choose the folder downloads are saved to')
        self.folder_btn.clicked.connect(self._browse)
        self.torrent_btn = QPushButton(' Open torrent...')
        self.torrent_btn.setToolTip('Pick a .torrent file on this computer')
        self.torrent_btn.clicked.connect(self._open_torrent)
        self.quality_box = ui.ComboBox()
        for key, label in media_downloader.QUALITIES.items():
            self.quality_box.addItem(label, key)
        self.quality_box.setCurrentIndex(max(0, self.quality_box.findData(self.settings['quality'])))
        self.quality_box.currentIndexChanged.connect(
            lambda _i: self._save_setting('quality', self.quality_box.currentData()))
        self.quality_box.setToolTip('For video pages such as YouTube. Lower quality uses less data.')
        self.conn_spin = ui.SpinBox()
        self.conn_spin.setRange(1, 32)
        self.conn_spin.setValue(_as_int(self.settings['connections'], 32))
        self.conn_spin.valueChanged.connect(lambda v: self._save_setting('connections', v))
        self.conn_spin.setToolTip('Connections per file. Lower it if a site refuses downloads.')
        self.clip_check = ui.CheckBox('Offer copied links')
        self.clip_check.setToolTip('When you copy a file, video or magnet link, ask whether to download it')
        self.clip_check.setChecked(bool(self.settings['clipboard']))
        self.clip_check.toggled.connect(lambda on: self._save_setting('clipboard', bool(on)))
        options.addWidget(QLabel('Save to'), 0, 0)
        options.addWidget(self.dest_edit, 0, 1, 1, 4)
        options.addWidget(self.folder_btn, 0, 5)
        options.addWidget(self.torrent_btn, 0, 6)
        options.addWidget(QLabel('Video'), 1, 0)
        options.addWidget(self.quality_box, 1, 1)
        options.addWidget(QLabel('Connections'), 1, 2)
        options.addWidget(self.conn_spin, 1, 3)
        options.addWidget(self.clip_check, 1, 5, 1, 2)
        options.setColumnStretch(4, 1)
        form.addLayout(options)
        root.addWidget(panel)

        # ---- a copied link: ask before downloading ----
        self.banner = QFrame()
        self.banner.setObjectName('banner')
        row = QHBoxLayout(self.banner)
        row.setContentsMargins(12, 8, 8, 8)
        self.banner_text = ui.ElidedLabel()
        yes, no = QPushButton('Download'), QPushButton('Ignore')
        yes.clicked.connect(self._accept_clip)
        no.clicked.connect(self.banner.hide)
        row.addWidget(QLabel('Copied link:'))
        row.addWidget(self.banner_text, 1)
        row.addWidget(yes)
        row.addWidget(no)
        self.banner.hide()
        self._clip_url = ''
        root.addWidget(self.banner)

        # ---- list header: filters and actions for all ----
        bar = QHBoxLayout()
        bar.setSpacing(4)
        group = QButtonGroup(self)
        self.tabs = {}
        for key in ('all', 'active', 'finished'):
            b = QPushButton()
            b.setObjectName('tab')
            b.setCheckable(True)
            b.setChecked(key == 'all')
            b.clicked.connect(lambda _=False, k=key: self._set_filter(k))
            group.addButton(b)
            self.tabs[key] = b
            bar.addWidget(b)
        bar.addStretch(1)
        self.pause_all_btn = QPushButton(' Pause all')
        self.pause_all_btn.clicked.connect(self._pause_all)
        self.resume_all_btn = QPushButton(' Resume all')
        self.resume_all_btn.clicked.connect(self._resume_all)
        self.clear_btn = QPushButton(' Clear finished')
        self.clear_btn.setToolTip('Take finished downloads off the list. The files stay.')
        self.clear_btn.clicked.connect(self._clear_finished)
        for b in (self.pause_all_btn, self.resume_all_btn, self.clear_btn):
            bar.addWidget(b)
        root.addLayout(bar)

        # ---- the list ----
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        holder = QWidget()
        holder.setObjectName('list')
        self.cards = QVBoxLayout(holder)
        self.cards.setContentsMargins(0, 0, 0, 0)
        self.cards.setSpacing(8)
        self.empty = QLabel()
        self.empty.setObjectName('muted')
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        self.empty.setMinimumHeight(140)
        self.cards.addWidget(self.empty)
        self.cards.addStretch(1)
        self.scroll.setWidget(holder)
        root.addWidget(self.scroll, 1)

        # ---- status bar: messages, queue size, speed limit, update button ----
        self.update_btn = QPushButton()
        self.update_btn.setCursor(Qt.PointingHandCursor)
        self.update_btn.clicked.connect(self._offer_update)
        self.update_btn.hide()
        self.active_spin = ui.SpinBox()
        self.active_spin.setRange(1, 10)
        self.active_spin.setValue(_as_int(self.settings['max_active'], 3))
        self.active_spin.setToolTip('How many downloads run at once. The rest wait in the queue.')
        self.active_spin.valueChanged.connect(lambda v: (self._save_setting('max_active', v), self._pump()))
        self.limit_box = ui.ComboBox()
        for label, kb in SPEED_LIMITS:
            self.limit_box.addItem(label, kb)
        if self.limit_box.findData(self.settings['limit_kb']) < 0 and _as_int(self.settings['limit_kb'], 0) > 0:
            self.limit_box.addItem(_fmt_rate(_as_int(self.settings['limit_kb'], 0) * 1024), self.settings['limit_kb'])
        self.limit_box.setCurrentIndex(max(0, self.limit_box.findData(self.settings['limit_kb'])))
        self.limit_box.currentIndexChanged.connect(self._limit_changed)
        self.limit_box.setToolTip('Speed limit for all downloads together')
        for w in (self.update_btn, QLabel('At once'), self.active_spin, QLabel('Speed limit'), self.limit_box):
            self.statusBar().addPermanentWidget(w)

    def _build_menus(self):
        def act(menu, text, fn, shortcut=None, checked=None):
            a = QAction(text, self)
            if shortcut:
                a.setShortcut(shortcut)
            if checked is None:
                a.triggered.connect(lambda _=False: fn())
            else:
                a.setCheckable(True)
                a.setChecked(checked)
                a.toggled.connect(fn)
            menu.addAction(a)
            return a

        m = self.menuBar().addMenu('&File')
        act(m, '&Add Download', self._focus_box, 'Ctrl+D')
        act(m, '&Open Torrent...', self._open_torrent, 'Ctrl+O')
        m.addSeparator()
        act(m, '&Pause All', self._pause_all)
        act(m, '&Resume All', self._resume_all)
        act(m, 'C&lear Finished', self._clear_finished)
        m.addSeparator()
        act(m, 'E&xit', self._quit, QKeySequence.StandardKey.Quit)

        m = self.menuBar().addMenu('&View')
        themes = QActionGroup(self)
        for key, label in (('macra', '&Macra Dark'), ('light', '&Light'), ('desktop', 'Match the &Desktop')):
            if key == 'desktop' and not sys.platform.startswith('linux'):
                continue
            a = act(m, label, lambda on, k=key: on and self._set_theme(k), checked=self.settings['theme'] == key)
            themes.addAction(a)
        m.addSeparator()
        act(m, '&Keep Downloading When the Window Is Closed',
            lambda on: self._save_setting('keep_running', bool(on)), checked=bool(self.settings['keep_running']))
        act(m, '&Notify When a Download Finishes',
            lambda on: self._save_setting('notify', bool(on)), checked=bool(self.settings['notify']))

        m = self.menuBar().addMenu('&Help')
        act(m, '&Browser Integration...', self._browser_integration)
        act(m, 'Check for &Updates...', lambda: self._check_updates(manual=True))
        self.auto_update_act = act(m, 'Check for Updates &Automatically', self._toggle_auto_update,
                                   checked=self.settings.get('check_updates', True) is not False)
        m.addSeparator()
        act(m, '&About', self._about)

    def _build_tray(self):
        """An icon by the clock, where the desktop has a place for it."""
        self.tray = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self.tray = QSystemTrayIcon(QApplication.windowIcon(), self)
        self.tray.setToolTip(APP_NAME)
        menu = QMenu(self)
        menu.addAction('Show', self._bring_forward)
        menu.addAction('Pause All', self._pause_all)
        menu.addAction('Resume All', self._resume_all)
        menu.addSeparator()
        menu.addAction('Exit', self._quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda why: self._bring_forward() if why == QSystemTrayIcon.ActivationReason.Trigger else None)
        self.tray.messageClicked.connect(self._bring_forward)
        self.tray.show()

    def _bring_forward(self):
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def _set_theme(self, key):
        self._save_setting('theme', key)
        self._apply_style()
        for item in self._items:
            self._refresh(item)

    def _apply_style(self):
        theme = self.settings['theme']
        colours = _theme_colours() if theme == 'desktop' else None
        s = self._scheme = (ui.desktop_scheme(colours) if colours else
                            dict(ui.LIGHT) if theme == 'light' else dict(ui.MACRA))
        app = QApplication.instance()
        app.setStyle('fusion')
        app.setPalette(ui.palette(s))
        app.setStyleSheet(ui.QSS.format(**s))
        self._add_btn.setIcon(ui.icon('plus', s['accent_fg']))
        for b, name in ((self.folder_btn, 'folder-open'), (self.torrent_btn, 'magnet'), (self.pause_all_btn, 'pause'),
                        (self.resume_all_btn, 'play'), (self.clear_btn, 'broom')):
            b.setIcon(ui.icon(name, s['fg'], 16, s['border']))
        self.graph.color, self.graph.grid = s['accent'], s['border']
        self.graph.update()

    # ----- adding downloads ------------------------------------------------
    def _focus_box(self):
        self._bring_forward()
        self.url_edit.setFocus()
        self.url_edit.selectAll()

    def _browse(self):
        start = self.dest_edit.text() or self._default_dest
        chosen = QFileDialog.getExistingDirectory(self, 'Select Download Folder', start)
        if chosen:
            self.dest_edit.setText(chosen)
            self._save_setting('folder', chosen)

    def _open_torrent(self):
        """Pick a .torrent file from this computer and start downloading it straight away."""
        start = getattr(self, '_last_torrent_dir', None) or str(Path.home() / 'Downloads')
        if not os.path.isdir(start):
            start = str(Path.home())
        path, _ = QFileDialog.getOpenFileName(
            self, 'Open Torrent File', start, 'Torrent files (*.torrent);;All files (*)')
        if not path:
            return
        self._last_torrent_dir = os.path.dirname(path)
        if not _is_torrent_input(path):
            self._say('That is not a .torrent file.')
            return
        self._add_download(url=path)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() or event.mimeData().hasText():
            event.acceptProposedAction()

    def dropEvent(self, event):
        data = event.mimeData()
        links = [u.toLocalFile() or u.toString() for u in data.urls()] or data.text().split()
        good = [u for u in links if _looks_like_url(u)]
        if good:
            event.acceptProposedAction()
            self._add_many(good)
        else:
            self._say('There is no link in what you dropped.')

    def _add_from_box(self):
        """The link box: one link, several, a magnet link, or the path of a .torrent file."""
        text = self.url_edit.text().strip()
        if not text:
            self._say('Paste a link first.')
            return
        links = [text] if _is_torrent_input(text) else text.split()
        links = [u if _looks_like_url(u) else _with_scheme(u) for u in links]
        if not all(links):
            self._say('That does not look like a link. Links start with https://, http:// or magnet:')
            return
        self.url_edit.clear()
        self._add_many(links)

    def _add_many(self, links):
        links = list(dict.fromkeys(links))
        if len(links) == 1:
            kind = media_downloader.is_playlist_url(links[0])
            if kind == 'part':
                box = QMessageBox(self)
                box.setWindowTitle('Playlist')
                box.setText('This video is part of a playlist. What do you want to download?')
                one = box.addButton('Only this video', QMessageBox.AcceptRole)
                whole = box.addButton('Whole playlist', QMessageBox.ActionRole)
                box.addButton(QMessageBox.Cancel)
                box.exec()
                if box.clickedButton() is whole:
                    kind = 'only'
                elif box.clickedButton() is not one:
                    return
            if kind == 'only':
                self._read_playlist(links[0])
                return
        added = [item for item in (self._add_download(url=u) for u in links) if item is not None]
        if len(links) > 1:
            self._say(f'Added {len(added)} of {len(links)} links.')

    def _read_playlist(self, url):
        self._say('Reading the playlist...', 60000)
        quality = self.quality_box.currentData()

        def work():
            try:
                title, videos = media_downloader.list_playlist(url)
                self._bridge.playlist.emit(title, videos, quality)
            except Exception as exc:  # noqa: BLE001
                self._bridge.playlist_failed.emit(f'Could not read the playlist: {exc}')
        threading.Thread(target=work, daemon=True).start()

    def _on_playlist(self, title, videos, quality):
        self.statusBar().clearMessage()
        if not videos:
            self._say('That playlist is empty or private.')
            return
        folder = Path(self._dest()) / _safe_filename(title, 'Playlist')
        label = media_downloader.QUALITIES.get(quality, quality)
        if QMessageBox.question(self, 'Playlist', f'Download all {len(videos)} videos from "{title}"?\n\n'
                                f'{label}, saved in {folder}') != QMessageBox.Yes:
            return
        for address, name in videos:
            self._add_download(url=address, dest=folder, quality=quality, show_name=name)
        self._say(f'Added {len(videos)} videos.')

    def _dest(self):
        return os.path.expanduser(self.dest_edit.text().strip()) or self._default_dest

    def _add_download(self, *_signal_args, url, headers=None, cookies=None, filename=None,
                      dest=None, quality=None, show_name=None):
        """Put *url* in the queue (with what a browser sent along). Returns the new DownloadItem, or None."""
        if url.startswith('file://'):
            from urllib.parse import unquote
            from urllib.request import url2pathname
            url = url2pathname(unquote(url[7:]))
        dest_path = Path(dest or self._dest())
        # A browser may send the name it chose (Content-Disposition, "Save as"), even a full path.
        stem = None
        if filename and not _is_torrent_input(url):
            chosen = Path(filename)
            if chosen.is_absolute() and chosen.parent.is_dir():
                dest_path = chosen.parent
            stem = _safe_filename(chosen.name)
        quality = quality or self.quality_box.currentData() or 'best'
        for other in self._items:
            if (other.url == url and other.unfinished and other.dest == dest_path
                    and (not other.is_media or other.quality == quality)):
                if cookies:                     # started again from the browser: use the fresh sign-in
                    other.headers, other.cookies, other.signed_in = dict(headers or {}), list(cookies), True
                if other.status != 'Downloading':
                    self._resume_item(other)
                self._say(f'{other.name} is already in the list.')
                return other
        try:
            dest_path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._say(f'Cannot create the folder: {exc}')
            return None
        item = DownloadItem(self._unique_name(url, dest_path, stem), url, dest_path, self.conn_spin.value())
        item.fixed_name = stem is not None
        item.quality = quality
        item.headers = dict(headers or {})
        item.cookies = list(cookies or [])
        item.signed_in = bool(item.cookies)
        if show_name:
            item.name = show_name
        try:
            item.db_id = self.store.insert(url, dest_path, item.name, item.connections, status='Queued')
            self.store.update(item.db_id, quality=quality, signed_in=int(item.signed_in),
                              fixed_name=int(item.fixed_name), part_name=item.part_name)
        except Exception:  # noqa: BLE001
            item.db_id = None  # non-fatal: in-memory mode if DB fails
        self._items.append(item)
        self._make_card(item)
        self._refresh(item)
        self._pump()
        self._update_summary()
        return item

    def _unique_name(self, url, dest, stem=None):
        """A name nothing else uses: no file, no unfinished pieces, no other download in the list."""
        if _is_torrent_input(url):
            return torrent_downloader.magnet_name(url)  # the torrent itself decides its real name
        stem = stem or _safe_filename(os.path.basename(url.split('?', 1)[0].rstrip('/')))
        taken = {i.part_name for i in self._items if i.unfinished and i.dest == Path(dest)}
        root, ext = os.path.splitext(stem)
        i, name = 1, stem
        while name in taken or (Path(dest) / name).exists() or partial_files(Path(dest) / name):
            name = f'{root} ({i}){ext}'
            i += 1
        return name

    # ----- copied links ----------------------------------------------------
    def _install_clipboard_monitor(self):
        clipboard = QApplication.clipboard()
        self._last_clip = (clipboard.text() or '').strip()      # copied before the app opened: not for us
        clipboard.dataChanged.connect(self._poll_clipboard)
        # A slow poll covers clipboard managers that do not announce changes.
        self._clip_timer = QTimer(self)
        self._clip_timer.setInterval(1500)
        self._clip_timer.timeout.connect(self._poll_clipboard)
        self._clip_timer.start()

    def _poll_clipboard(self):
        if not self.clip_check.isChecked():
            return
        text = (QApplication.clipboard().text() or '').strip()
        if not text or text == self._last_clip:
            return
        self._last_clip = text
        if not _is_file_link(text) or any(i.url == text for i in self._items) or self.url_edit.text().strip() == text:
            return
        self._clip_url = text
        self.banner_text.setText(text)
        self.banner.show()

    def _accept_clip(self):
        self.banner.hide()
        if self._clip_url:
            self._add_many([self._clip_url])

    # ----- the queue ---------------------------------------------------------
    def _pump(self):
        """Start waiting downloads, oldest first, while there is room."""
        if self._quitting:
            return
        room = self.active_spin.value() - sum(1 for i in self._items if i.status == 'Downloading')
        now = time.monotonic()
        for item in self._items:
            if room <= 0:
                break
            if item.status == 'Queued' and item.retry_at <= now:
                self._launch_worker(item)
                room -= 1

    def _launch_worker(self, item):
        worker = DownloadWorker(item.url, item.dest, item.part_name, item.connections, item.headers, item.cookies)
        worker.limiter = self.limiter
        worker.quality = item.quality
        worker.fixed_name = item.fixed_name
        worker.expect_same = item.signed_in and not item.cookies
        worker._current = int(item.downloaded or 0)
        item.worker = worker
        item.speed = 0.0
        item.error = ''
        self._set_status(item, 'Downloading')

        def from_worker(handler):
            # A paused or removed download's old worker may still report: ignore it.
            return lambda *args: handler(item, *args) if item.worker is worker else None
        worker.progress.connect(from_worker(self._on_progress))
        worker.speed.connect(from_worker(self._on_speed))
        worker.finished_ok.connect(from_worker(self._on_finished))
        worker.failed.connect(from_worker(self._on_failed))
        worker.paused.connect(from_worker(self._on_paused))
        worker.named.connect(from_worker(self._on_named))
        worker.created.connect(from_worker(self._on_created))
        item.thread = threading.Thread(target=worker.run, daemon=True)
        item.thread.start()

    def _store(self, item, **fields):
        if item.db_id is not None:
            try:
                self.store.update(item.db_id, **fields)
            except Exception:  # noqa: BLE001 - the list keeps working without the database
                pass

    def _set_status(self, item, status):
        item.status = status
        self._store(item, status=status, downloaded=int(item.downloaded or 0), total=item.total)
        self._refresh(item)

    # ----- reports from the workers -----------------------------------------
    def _on_progress(self, item, total_bytes):
        item.downloaded = total_bytes
        item.total = item.worker.total or item.total
        # Persist now and then, so the list is about right even after a crash.
        now = time.monotonic()
        if now - item._last_db_save >= 2.0:
            item._last_db_save = now
            self._store(item, downloaded=item.downloaded, total=item.total)
        self._refresh(item)

    def _on_speed(self, item, spd):
        item.speed = spd
        if spd > 0:
            item.retries = 0

    def _on_named(self, item, name):
        item.name = name
        self._store(item, filename=name)
        self._refresh(item)

    def _on_created(self, item, path):
        if path not in item.files:
            item.files.append(path)
            self._store(item, files=json.dumps(item.files))

    def _on_finished(self, item, path, _name):
        item.file_path = Path(path)
        item.name = item.file_path.name
        item.dest = item.file_path.parent
        item.files = []
        item.speed = 0.0
        item.downloaded = item.total = _path_size(item.file_path) or item.worker.total or item.downloaded
        item.worker = None
        self._store(item, filename=item.name, dest=str(item.dest), files=None)
        self._set_status(item, 'Complete')
        self._say(f'Finished: {item.name}')
        self._pump()
        self._update_summary()
        if item.update_sha256:
            self._run_update_installer(item)
            return
        if _open_in_package_installer(item.file_path):
            self._say(f'Finished: {item.name}. Opening the installer...', 8000)
        elif self.tray is not None and self.settings['notify'] and not self.isActiveWindow():
            self.tray.showMessage('Download finished', item.name, QSystemTrayIcon.MessageIcon.Information, 6000)

    def _on_failed(self, item, reason, _name):
        transient = item.worker.transient
        item.worker = None
        item.speed = 0.0
        item.error = reason
        if transient and item.retries < len(RETRY_AFTER):
            item.retry_at = time.monotonic() + RETRY_AFTER[item.retries]
            item.retries += 1
            self._set_status(item, 'Queued')
        else:
            self._set_status(item, 'Failed')
            self._say(f'Failed: {item.name}. {reason}', 10000)
            if self.tray is not None and self.settings['notify'] and not self.isActiveWindow():
                self.tray.showMessage('Download failed', f'{item.name}\n{reason}',
                                      QSystemTrayIcon.MessageIcon.Warning, 8000)
        self._pump()
        self._update_summary()

    def _on_paused(self, item):
        item.worker = None
        item.speed = 0.0
        self._set_status(item, 'Paused')
        self._pump()
        self._update_summary()

    # ----- pause, resume, remove ----------------------------------------------
    def _pause_item(self, item):
        if item.worker is not None and item.status == 'Downloading':
            item.worker.pause()
            self._say(f'Pausing {item.name}...', 3000)
        elif item.status == 'Queued':
            self._set_status(item, 'Paused')

    def _resume_item(self, item):
        if item.status in ('Downloading', 'Complete'):
            return
        if item.status == 'Missing':            # the finished file is gone: fetch it again from the start
            item.downloaded, item.file_path = 0, None
            item.part_name = self._unique_name(item.url, item.dest, item.part_name)
            self._store(item, part_name=item.part_name)
        item.retries, item.retry_at, item.error = 0, 0.0, ''
        self._set_status(item, 'Queued')
        self._pump()

    def _pause_all(self):
        for item in self._items:
            if item.status == 'Queued':         # first, so that none of them takes a freed place
                self._set_status(item, 'Paused')
        for item in self._items:
            self._pause_item(item)
        self._update_summary()

    def _resume_all(self):
        for item in list(self._items):
            if item.status in ('Paused', 'Failed', 'Canceled'):
                self._resume_item(item)
        self._update_summary()

    def _remove_download(self, item):
        """Take a download off the list. A finished file stays; unfinished pieces are deleted."""
        if item.unfinished and (item.downloaded or item.files):
            if QMessageBox.question(
                    self, 'Remove Download', f'Stop and remove "{item.name}"?\n\nThe unfinished part will be deleted.',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
        if item not in self._items:             # it ended while the question was open
            return
        worker, item.worker = item.worker, None
        if worker is not None:
            worker.stop()
        if item.unfinished:
            output = None if (item.is_torrent or item.is_media) else item.dest / item.part_name
            threading.Thread(target=self._cleanup_download_files,
                             args=(item.thread, output, list(item.files)), daemon=True).start()
        self._drop(item)
        self._pump()

    @staticmethod
    def _cleanup_download_files(thread, output, files):
        """Delete what an unfinished download left behind, and nothing else: the engine's own pieces of
        *output*, and *files* that the video or torrent engine said it created."""
        if thread is not None:
            thread.join(timeout=90)             # it must have let go of its files first
        if output is not None:
            remove_partial(output)
        for name in files:
            for path in (Path(name), Path(f'{name}.ytdl')):
                try:
                    if path.is_dir() and not path.is_symlink():
                        shutil.rmtree(path, ignore_errors=True)
                    else:
                        path.unlink()
                except OSError:
                    pass

    def _delete_file(self, item):
        """Move the finished file to the trash and take it off the list."""
        path = item.file_path
        if path is None or not path.exists():
            self._say('The file is no longer there.')
            return
        if QMessageBox.question(self, 'Delete File', f'Move "{path.name}" to the trash?\n\n{path}',
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        done = QFile.moveToTrash(str(path))
        if not (done[0] if isinstance(done, tuple) else done):
            if QMessageBox.question(
                    self, 'Delete File', f'"{path.name}" cannot be moved to the trash. Delete it for good?',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            try:
                shutil.rmtree(path) if path.is_dir() else path.unlink()
            except OSError as exc:
                self._say(f'Cannot delete: {exc}')
                return
        self._drop(item)
        self._say(f'Deleted: {item.name}')

    def _drop(self, item):
        """Forget a download: its card and its database record."""
        if item.db_id is not None:
            try:
                self.store.delete(item.db_id)
            except Exception:  # noqa: BLE001
                pass
        self._items.remove(item)
        self.cards.removeWidget(item.card)
        item.card.deleteLater()
        self._update_summary()

    def _clear_finished(self):
        for item in [i for i in self._items if not i.unfinished]:
            self._drop(item)

    # ----- restoring the list -----------------------------------------------------
    def _restore_sessions(self):
        """Reload the list. What was interrupted (or failed) goes back in the queue; what the user paused
        stays paused; finished files that are gone are marked Missing."""
        try:
            records = self.store.all()
        except Exception:  # noqa: BLE001
            return
        for rec in records:
            item = DownloadItem(rec['filename'], rec['url'], rec['dest'], rec['connections'] or 32)
            item.db_id = rec['id']
            item.part_name = rec['part_name'] or rec['filename']
            item.quality = rec['quality'] or 'best'
            item.signed_in, item.fixed_name = bool(rec['signed_in']), bool(rec['fixed_name'])
            item.total, item.downloaded = rec['total'], rec['downloaded'] or 0
            try:
                item.files = [f for f in json.loads(rec['files'] or '[]') if isinstance(f, str)]
            except ValueError:
                item.files = []
            status = rec['status'] or 'Queued'
            if status in RESUMABLE:
                item.status = 'Queued'
            elif status in ('Paused', 'Canceled'):
                item.status = 'Paused'
            else:
                item.file_path = item.dest / rec['filename']
                item.status = 'Complete' if item.file_path.exists() else 'Missing'
            self._items.append(item)
            self._make_card(item)
            self._refresh(item)

    # ----- showing it ---------------------------------------------------------------
    def _make_card(self, item):
        item.card = ui.DownloadCard(lambda key: self._card_action(item, key))
        self.cards.insertWidget(0, item.card)   # newest on top

    def _card_action(self, item, key):
        has_file = item.file_path is not None and item.file_path.exists()
        if key == 'toggle':
            self._pause_item(item) if item.status == 'Downloading' else self._resume_item(item)
        elif key == 'open':
            if has_file:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(item.file_path)))
        elif key == 'folder':
            _show_in_folder(item.file_path if has_file else None, item.dest, self)
        elif key == 'remove':
            self._remove_download(item)
        elif key == 'more':
            self._card_menu(item, has_file)

    def _card_menu(self, item, has_file):
        menu = QMenu(self)
        if item.status == 'Downloading' or (item.status == 'Queued' and not item.retries):
            menu.addAction('Pause', lambda: self._pause_item(item))
        elif item.status != 'Complete':
            menu.addAction('Try Again Now' if item.status in ('Failed', 'Missing', 'Queued') else 'Resume',
                           lambda: self._resume_item(item))
        if has_file:
            menu.addAction('Open', lambda: self._card_action(item, 'open'))
        menu.addAction('Show in Folder' if has_file else 'Open Folder', lambda: self._card_action(item, 'folder'))
        menu.addAction('Copy Link', lambda: self._copy_link(item))
        if item.error:
            menu.addAction('What Went Wrong...', lambda: QMessageBox.information(self, item.name, item.error))
        menu.addSeparator()
        if has_file:
            menu.addAction('Delete File...', lambda: self._delete_file(item))
        menu.addAction('Remove from List', lambda: self._remove_download(item))
        menu.exec(QCursor.pos())

    def _copy_link(self, item):
        self._last_clip = item.url              # our own copy: do not offer it
        QApplication.clipboard().setText(item.url)

    def _refresh(self, item):
        card, s = item.card, self._scheme
        if card is None:
            return
        status, total, done = item.status, item.total, item.downloaded
        running = status == 'Downloading'
        colour = {'Complete': s['ok'], 'Failed': s['bad'], 'Paused': s['warn'], 'Downloading': s['accent']}.get(
            status, s['muted'])
        card.name.setText(item.name)
        card.name.setToolTip(item.url)
        card.set_kind(ui.kind_icon(item.name, item.is_torrent, item.is_media), colour)

        fraction = min(1.0, done / total) if total else 0.0
        if status == 'Complete':
            fraction = 1.0
        pieces = [fraction]
        transfer = item.worker.transfer if item.worker is not None else None
        if transfer is not None and len(transfer.sizes) > 1:
            pieces = [d / size if size else 1.0 for d, size in zip(transfer.done, transfer.sizes)]
        card.bar.set_state(pieces, running and not total, colour, s['track'])
        card.percent.setText(f'{int(fraction * 100)}%' if total or status == 'Complete' else '')

        amount = _fmt_size(done) if not total or status == 'Complete' else f'{_fmt_size(done)} of {_fmt_size(total)}'
        if running:
            parts = [amount, _fmt_rate(item.speed)]
            left = _eta_seconds(item)
            if left is not None:
                parts.append(f'{_fmt_eta(left)} left')
            if not done and not total:
                parts = ['Looking for peers...' if item.is_torrent else 'Connecting...']
        elif status == 'Queued' and item.retry_at > time.monotonic():
            parts = [f'Trying again in {_fmt_eta(item.retry_at - time.monotonic())}', item.error]
        elif status == 'Failed':
            parts = ['Failed', item.error or 'Press the button to try again']
        elif status == 'Missing':
            parts = ['The file was moved or deleted']
        elif status == 'Queued':
            parts = ['Waiting in the queue'] + ([amount] if done else [])
        else:
            parts = [status, amount if done else '']
        if item.is_media and item.unfinished:
            parts.append(media_downloader.QUALITIES.get(item.quality, item.quality))
        card.info.setText('   |   '.join(p for p in parts if p))
        card.info.setToolTip(item.error)

        again = status in ('Failed', 'Missing')
        card.set_button('toggle', 'pause' if running else 'rotate-right' if again else 'play',
                        'Pause' if running else 'Try again' if again else 'Start now' if status == 'Queued' else 'Resume',
                        s, visible=status != 'Complete')
        card.set_button('open', 'arrow-down', 'Open the file', s, visible=False)
        card.set_button('folder', 'folder-open', 'Show in folder', s)
        card.set_button('more', 'ellipsis-vertical', 'More', s)
        card.set_button('remove', 'xmark', 'Remove from list', s)
        card.setVisible(self._shown(item))

    def _shown(self, item):
        return self._filter == 'all' or item.unfinished == (self._filter == 'active')

    def _set_filter(self, key):
        self._filter = key
        for item in self._items:
            item.card.setVisible(self._shown(item))
        self._update_summary()

    def _update_summary(self):
        active = [i for i in self._items if i.status == 'Downloading']
        unfinished = sum(1 for i in self._items if i.unfinished)
        queued = sum(1 for i in self._items if i.status == 'Queued')
        self.speed_total.setText(_fmt_rate(sum(i.speed for i in active)))
        self.summary.setText(f'{len(active)} running, {queued} waiting' if active or queued else 'Idle')
        counts = {'all': len(self._items), 'active': unfinished, 'finished': len(self._items) - unfinished}
        for key, label in (('all', 'All'), ('active', 'Unfinished'), ('finished', 'Finished')):
            self.tabs[key].setText(f'{label}  {counts[key]}')
        self.empty.setVisible(counts[self._filter] == 0)
        self.empty.setText('No downloads yet.\nPaste a link above, or drop one anywhere in this window.'
                           if not self._items else 'Nothing here.')
        self.clear_btn.setEnabled(counts['finished'] > 0)
        self.pause_all_btn.setEnabled(bool(active or queued))
        self.resume_all_btn.setEnabled(any(i.status in ('Paused', 'Failed') for i in self._items))
        if self.tray is not None:
            self.tray.setToolTip(f'{APP_NAME}: {self.speed_total.text()}, {self.summary.text()}' if active else APP_NAME)

    def _tick(self):
        self._pump()
        for item in self._items:
            if item.status == 'Downloading' or (item.status == 'Queued' and item.retry_at):
                self._refresh(item)
        self._update_summary()
        self.graph.add(sum(i.speed for i in self._items if i.status == 'Downloading'))

    # ----- speed limit ------------------------------------------------------------------
    def _limit_rate(self):
        return _as_int(self.settings['limit_kb'], 0) * 1024

    def _limit_changed(self, _index):
        self._save_setting('limit_kb', self.limit_box.currentData())
        self.limiter.set_rate(self._limit_rate())
        torrent_downloader.set_rate_limit(self._limit_rate())

    def _about(self):
        site = (f'<p><a href="{APP_HOMEPAGE}">{APP_HOMEPAGE}</a></p>'
                if APP_HOMEPAGE else '')
        QMessageBox.about(self, f'About {APP_NAME}', (
            f'<h3>{APP_NAME} {APP_VERSION}</h3>'
            f'<p>A free, open-source download manager for HTTP(S), '
            f'online video and BitTorrent.</p>'
            f'<p>&copy; 2026 {APP_PUBLISHER}. Released under the MIT License.</p>'
            f'{site}'
            '<p><b>Use responsibly.</b> Only download content you own, that is '
            'freely licensed, or that you otherwise have permission to '
            'download. You are responsible for complying with copyright law '
            'and the terms of service of the websites you use. This software '
            'does not bypass DRM or other copy protection.</p>'
            '<p>Built with Qt / PySide6 (LGPLv3), yt-dlp (Unlicense), '
            'libtorrent (BSD), requests (Apache 2.0) and tqdm (MIT/MPL-2.0). '
            'See THIRD_PARTY_NOTICES for details.</p>'
            '<p><b>Privacy:</b> the app collects no personal data and sends '
            'nothing to Macra Systems. Once a day it asks GitHub whether a newer '
            'version exists (Help menu: turn off). See PRIVACY.md for details.</p>'))


    # ----- browser hand-off ------------------------------------------------
    def _on_handoff(self, req):
        if req.get('action') == 'download':
            headers = {}
            if req.get('referrer'):
                headers['Referer'] = req['referrer']
            if req.get('user_agent'):
                headers['User-Agent'] = req['user_agent']
            item = self._add_download(url=req['url'], headers=headers,
                                      cookies=req.get('cookies'), filename=req.get('filename'))
            if item is not None:
                self.statusBar().showMessage(f'From your browser: {item.name}', 5000)
        self._bring_forward()

    def _browser_integration(self):
        if sys.platform.startswith('linux') and browser_setup.system_registered():
            note = 'The browser helper is set up for everyone on this computer.'
        else:
            try:
                done = browser_setup.register_user()
                note = ('The browser helper is set up for: ' + ', '.join(done) + '.') if done \
                    else 'No supported browser was found for this user.'
            except OSError as exc:
                note = f'Could not set up the browser helper: {exc}'
        box = QMessageBox(self)
        box.setWindowTitle('Browser Integration')
        box.setIcon(QMessageBox.Information)
        box.setText(
            f'<p>{note}</p>'
            '<p>To send your downloads here, add the <b>Macra Downloader</b> extension to your '
            'browser (Chrome, Edge, Brave, Chromium or Firefox). Downloads you start in the '
            "browser then open here, with the site's login, and the browser's own copy is "
            "cancelled. Click the extension's button to turn this off.</p>"
            '<p>Downloads from private/incognito windows stay in the browser.</p>')
        get = box.addButton('Get the Extension', QMessageBox.ActionRole)
        box.addButton(QMessageBox.Close)
        box.exec()
        if box.clickedButton() is get:
            QDesktopServices.openUrl(QUrl(EXTENSION_PAGE))

    # ----- update check ----------------------------------------------------
    def _toggle_auto_update(self, on):
        settings = update_check.load_settings()
        settings['check_updates'] = bool(on)
        update_check.save_settings(settings)

    def _check_updates(self, manual):
        settings = update_check.load_settings()
        if not manual and not update_check.due(settings):
            return
        settings['last_update_check'] = time.time()
        update_check.save_settings(settings)

        def work():
            try:
                info = update_check.fetch_latest(APP_VERSION)
            except Exception as exc:  # noqa: BLE001 - offline, rate limit, ...
                if manual:
                    self._bridge.update_none.emit(f'Could not check for updates: {exc}')
                return
            skipped = update_check.load_settings().get('skipped_version')
            if update_check.is_newer(info['version'], APP_VERSION) and (manual or info['version'] != skipped):
                self._bridge.update_found.emit(info, manual)
            elif manual:
                self._bridge.update_none.emit(f'{APP_NAME} {APP_VERSION} is the newest version.')
        threading.Thread(target=work, daemon=True).start()

    def _on_update_none(self, text):
        QMessageBox.information(self, 'Check for Updates', text)

    def _on_update_found(self, info, manual):
        self._update_info = info
        self.update_btn.setText(f'Update available: {info["version"]}')
        self.update_btn.show()
        self.statusBar().showMessage(f'{APP_NAME} {info["version"]} is available.', 8000)
        if manual:
            self._offer_update()

    def _offer_update(self):
        info = self._update_info
        if not info:
            return
        windows_installer = bool(sys.platform == 'win32' and getattr(sys, 'frozen', False)
                                 and info['assets'].get(update_check.WINDOWS_ASSET)
                                 and info['assets'].get(update_check.SUMS_ASSET))
        box = QMessageBox(self)
        box.setWindowTitle('Update Available')
        box.setIcon(QMessageBox.Information)
        text = f'<p><b>{APP_NAME} {info["version"]}</b> is available. You have {APP_VERSION}.</p>'
        if str(Path(__file__).resolve()).startswith('/usr/lib/macraos/'):
            text += '<p>This copy came with MacraOS, which installs its updates through MacraOS Updates.</p>'
        box.setText(text)
        install = box.addButton('Download and Install', QMessageBox.AcceptRole) if windows_installer else None
        page = box.addButton("What's New" if windows_installer else 'Open Download Page',
                             QMessageBox.ActionRole)
        skip = box.addButton('Skip This Version', QMessageBox.DestructiveRole)
        box.addButton('Later', QMessageBox.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked is page:
            QDesktopServices.openUrl(QUrl(info['page']))
        elif clicked is skip:
            settings = update_check.load_settings()
            settings['skipped_version'] = info['version']
            update_check.save_settings(settings)
            self.update_btn.hide()
        elif install is not None and clicked is install:
            self._download_update(info)

    def _download_update(self, info):
        """Windows: fetch the installer with this app, check it against SHA256SUMS.txt, then run it."""
        try:
            import requests
            sums = requests.get(info['assets'][update_check.SUMS_ASSET], timeout=30)
            sums.raise_for_status()
            expected = update_check.expected_sha256(sums.text, update_check.WINDOWS_ASSET)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, 'Update', f'Could not download the update: {exc}')
            return
        if not expected:
            QMessageBox.warning(self, 'Update', 'The release has no checksum for the installer.')
            return
        item = self._add_download(url=info['assets'][update_check.WINDOWS_ASSET],
                                  filename=f'MacraDownloader-Setup-{info["version"]}.exe')
        if item is not None:
            item.update_sha256 = expected
            self.update_btn.hide()

    def _run_update_installer(self, item):
        path = item.file_path
        try:
            ok = update_check.sha256_file(path) == item.update_sha256
        except OSError:
            ok = False
        if not ok:
            try:
                path.unlink()
            except OSError:
                pass
            QMessageBox.warning(self, 'Update', 'The downloaded installer is damaged or not genuine, '
                                'so it was deleted. Please try again later.')
            return
        try:
            os.startfile(str(path))          # Windows only; the installer closes this app itself
        except (AttributeError, OSError) as exc:
            QMessageBox.warning(self, 'Update', f'Could not start the installer: {exc}')

    # ----- closing --------------------------------------------------------------------------
    def _quit(self):
        self._quitting = True
        self.close()

    def closeEvent(self, event):
        busy = any(i.status in ('Downloading', 'Queued') for i in self._items)
        if not self._quitting and busy and self.tray is not None and self.settings['keep_running']:
            event.ignore()
            self.hide()
            self.tray.showMessage(APP_NAME, 'Still downloading. Click the icon to open the window, '
                                  'or right-click it to exit.', QSystemTrayIcon.MessageIcon.Information, 6000)
            return
        # Whatever is running goes back in the queue and continues at the next start.
        self._quitting = True
        self._timer.stop()
        self._clip_timer.stop()
        self._save_setting('window', [self.width(), self.height()])
        threads = []
        for item in self._items:
            if item.worker is not None:
                item.worker.stop()
                threads.append(item.thread)
            self._store(item, status=item.status, downloaded=int(item.downloaded or 0), total=item.total)
        until = time.monotonic() + 1.5          # let them close their files properly
        for thread in threads:
            thread.join(max(0.0, until - time.monotonic()))
        if self._handoff is not None:
            self._handoff.stop()
        if self.tray is not None:
            self.tray.hide()
        try:
            self.store.close()
        except Exception:  # noqa: BLE001
            pass
        event.accept()
        QTimer.singleShot(0, QApplication.quit)


def _show_in_folder(path, folder, parent=None):
    """Open `folder` in the file manager with `path` highlighted; only open it when `path` is None or
    the file manager cannot highlight a file."""
    import subprocess
    import sys

    def open_folder():
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    if path is None:
        open_folder()
        return
    path = Path(path).absolute()
    if sys.platform.startswith('win'):
        try:
            # One string: Explorer wants /select,"C:\\path" and not a quoted whole argument.
            subprocess.Popen(f'explorer /select,"{path}"')
        except OSError:
            open_folder()
        return
    if sys.platform == 'darwin':
        program, args = 'open', ['-R', str(path)]
    else:
        # The freedesktop file manager interface (Thunar, Nautilus, Dolphin, Nemo...). as_uri()
        # percent-encodes quotes, so the URI cannot break out of the GVariant text.
        program = 'gdbus'
        args = ['call', '--session', '--timeout', '10',
                '--dest', 'org.freedesktop.FileManager1',
                '--object-path', '/org/freedesktop/FileManager1',
                '--method', 'org.freedesktop.FileManager1.ShowItems', f"['{path.as_uri()}']", '']
    proc = QProcess(parent)
    if getattr(sys, 'frozen', False):
        # A PyInstaller build must not hand its own libraries to a system program.
        env = QProcessEnvironment.systemEnvironment()
        original = env.value('LD_LIBRARY_PATH_ORIG')
        env.remove('LD_LIBRARY_PATH')
        if original:
            env.insert('LD_LIBRARY_PATH', original)
        proc.setProcessEnvironment(env)

    def finished(code, _status):
        if code != 0:
            open_folder()
        proc.deleteLater()

    def error(err):
        if err == QProcess.ProcessError.FailedToStart:  # finished is not sent in this case
            open_folder()
            proc.deleteLater()

    proc.finished.connect(finished)
    proc.errorOccurred.connect(error)
    proc.start(program, args)


def _open_in_package_installer(path):
    """On MacraOS, open a downloaded .deb package in MacraOS Software, which shows what it is and
    installs it only when the user presses Install and enters their password. Returns True if opened."""
    import subprocess
    import sys
    if not (sys.platform.startswith('linux') and str(path).lower().endswith('.deb')):
        return False
    installer = shutil.which('macraos-software')
    if not installer or not os.path.isfile(path):
        return False
    try:
        subprocess.Popen([installer, str(path)], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return False
    return True


# "Match the Desktop": colours of the current GTK theme, read by a small helper process (GTK and Qt are not
# mixed in one process).
_GTK_COLOURS = r'''
import json, gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk
ctx = Gtk.Window().get_style_context()
out = {}
for name in ("theme_bg_color", "theme_fg_color", "theme_base_color", "theme_text_color",
             "theme_selected_bg_color", "theme_selected_fg_color", "borders"):
    ok, c = ctx.lookup_color(name)
    if ok:
        out[name] = "#%02x%02x%02x" % (round(c.red * 255), round(c.green * 255), round(c.blue * 255))
print(json.dumps(out))
'''


def _theme_colours():
    """The desktop's GTK theme colours, or None (no GTK, no display, a timeout or any error)."""
    import json
    import subprocess
    import sys
    # GTK theming is a Linux desktop concept. On Windows/macOS, running
    # `python3` would open the Microsoft Store stub or flash a console window.
    if not sys.platform.startswith('linux'):
        return None
    try:
        r = subprocess.run(['python3', '-c', _GTK_COLOURS], capture_output=True, text=True, timeout=5)
        c = json.loads(r.stdout)
        return c if 'theme_bg_color' in c and 'theme_fg_color' in c else None
    except Exception:
        return None


def _fmt_size(n):
    n = max(0, int(n))
    for unit in ('B', 'kB', 'MB', 'GB', 'TB'):
        if n < 1024:
            return f'{n:.0f} {unit}' if unit == 'B' else f'{n:.1f} {unit}'
        n /= 1024.0
    return f'{n:.1f} PB'


def _fmt_rate(n):
    n = max(0, float(n))
    for unit in ('B/s', 'kB/s', 'MB/s', 'GB/s'):
        if n < 1024:
            return f'{n:.0f} {unit}' if unit == 'B/s' else f'{n:.1f} {unit}'
        n /= 1024.0
    return f'{n:.1f} TB/s'


def _eta_seconds(item):
    """Remaining seconds for an active download, or None if incalculable."""
    total = item.total
    done = item.downloaded
    if not total or item.speed <= 0:
        return None
    remaining = total - done
    if remaining <= 0:
        return 0
    return remaining / item.speed


def _fmt_eta(seconds):
    """Human-friendly '1h 23m' / '5m 32s' / '12s' style ETA string."""
    if seconds is None:
        return '--'
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f'{seconds}s'
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f'{minutes}m {secs:02d}s'
    hours, mins = divmod(minutes, 60)
    if hours < 24:
        return f'{hours}h {mins:02d}m'
    days, hrs = divmod(hours, 24)
    return f'{days}d {hrs:02d}h'


def _looks_like_url(text: str) -> bool:
    """True if *text* is something the app can download (clipboard sniff)."""
    if not text or not isinstance(text, str):
        return False
    t = text.strip().strip('"').strip("'")
    if not t or len(t) > 2048 or '\n' in t or ' ' in t:
        return False
    low = t.lower()
    if low.startswith(('magnet:', 'http://', 'https://', 'ftp://', 'ftps://')):
        return True
    if low.endswith('.torrent'):
        return True
    if low.startswith('file://') and '.torrent' in low:
        return True
    try:
        if torrent_downloader.is_torrent_source(t):
            return True
    except Exception:
        pass
    # Local .torrent path without scheme.
    try:
        from pathlib import Path as _P
        if _P(t).suffix.lower() == '.torrent':
            return True
    except Exception:
        pass
    return False


#: Endings that mean "a file", for links copied to the clipboard.
_FILE_LINK = re.compile(
    r'\.(zip|rar|7z|tar|gz|tgz|xz|bz2|zst|iso|img|deb|rpm|apk|exe|msi|dmg|appimage|bin|jar|cab|'
    r'mp4|mkv|webm|avi|mov|m4v|mp3|m4a|flac|wav|ogg|opus|aac|pdf|epub|docx?|xlsx?|pptx?|od[tsp]|csv|torrent)$', re.I)


def _is_file_link(text):
    """Is this copied text worth offering? Files, video pages and torrents; not every web address."""
    if not _looks_like_url(text):
        return False
    if _is_torrent_input(text):
        return True
    from urllib.parse import unquote, urlparse
    try:
        p = urlparse(text)
    except ValueError:
        return False
    if p.scheme.lower() not in ('http', 'https') or not p.netloc:
        return False
    if media_downloader.is_ytdlp_url(text):
        return len(p.path) > 1                  # a video, not the site's front page
    return bool(_FILE_LINK.search(unquote(p.path)))


def _with_scheme(text):
    """'example.com/file.zip' -> 'https://example.com/file.zip'; '' if it is no address at all."""
    return f'https://{text}' if re.match(r'^[\w-]+(\.[\w-]+)+(:\d+)?/\S', text) else ''


def _as_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _path_size(path):
    """Bytes in a file, or 0 (a torrent's folder keeps the size the engine reported)."""
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def _forward_to_running(argv):
    """If a Macra Downloader window is already open, give it this launch's links
    (or just bring it forward) and return True."""
    urls = [a.strip().strip('"').strip("'") for a in argv[1:]]
    urls = [u for u in urls if _looks_like_url(u)]
    if not urls:
        return browser_handoff.send({'action': 'show'})[0]
    for i, url in enumerate(urls):
        if url.lower().endswith('.torrent') and not url.lower().startswith(('http://', 'https://')):
            url = os.path.abspath(url)
        if not browser_handoff.send({'action': 'download', 'url': url})[0]:
            return i > 0        # nothing running: start normally (it takes argv[1] itself)
    return True


def main():
    if _forward_to_running(sys.argv):
        return
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)        # the window may hide while downloads go on; it quits itself
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setOrganizationName(APP_PUBLISHER)
    # Window/taskbar icon: next to the source, or inside the PyInstaller bundle.
    try:
        from PySide6.QtGui import QIcon
        base = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
        icon = base / 'assets' / 'icon-256.png'
        if icon.exists():
            app.setWindowIcon(QIcon(str(icon)))
    except Exception:
        pass
    if sys.platform == 'win32':
        # Own taskbar group/icon instead of the generic python one.
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                'MacraSystems.MacraDownloader')
        except Exception:
            pass
    win = DownloadWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == '__main__':
    main()
