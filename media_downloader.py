#!/usr/bin/env python3
"""Media-site download engine (YouTube and friends) built on yt-dlp.

The main range-based downloader in download_manager.py only works for URLs
that point at a single, linearly-seekable file. Video sites like YouTube do
not expose the movie that way: they serve adaptive DASH segments (separate
video + audio tracks), need format selection and usually audio/video merging.

This module delegates those URLs to **yt-dlp** (bundled with the app), which
handles hundreds of sites. It keeps the app's own interface: a callback is
fed downloaded byte counts (so the existing progress gauge / speed / ETA keep
working), a callback reports the total size when yt-dlp learns it, and the
final output path is returned.

ffmpeg is used by yt-dlp to merge the best video + best audio into one MP4. If
ffmpeg is not on PATH, the download falls back to the best *single* file
format that needs no merging, so the app still works (many videos resolve to a
plain MP4/WebM either way).

yt-dlp is imported lazily so the rest of the app keeps working (and the
offline unit tests keep passing) even if it is missing.
"""

import os
import re
import shutil
import threading
from urllib.parse import parse_qs, urlparse

#: Known media hosts (YouTube and other popular yt-dlp sites). A matching URL
#: is routed through yt-dlp instead of the raw range downloader.
MEDIA_HOSTS = (
    'youtube.com', 'youtu.be', 'youtube-nocookie.com',
    'vimeo.com', 'dailymotion.com', 'twitch.tv', 'kick.com',
    'soundcloud.com', 'bandcamp.com', 'tiktok.com', 'twitter.com',
    'x.com', 'instagram.com', 'facebook.com', 'reddit.com',
)
#: Hosts that are aggressively bot/popup-blocked; only treat as media if they
#: are explicitly recognised, otherwise keep raw-download fallback.
_STRICT = ('twitter.com', 'x.com', 'instagram.com', 'facebook.com')

_TITLE_SAFE = re.compile(r'[\\/:*?"<>|]+')


def is_ytdlp_url(url):
    """Return True if *url* looks like a media page for yt-dlp to handle."""
    try:
        host = (urlparse(url).netloc or '').lower()
    except Exception:
        return False
    host = host.split(':', 1)[0]
    if not host:
        return False
    if any(h in host for h in _STRICT):
        return host in _STRICT
    return any(h in host for h in MEDIA_HOSTS)


def _sanitize(name, fallback='video'):
    name = _TITLE_SAFE.sub(' ', name or '').strip()
    return name[:180] or fallback


def _base_opts():
    opts = {
        'quiet': True,
        'no_warnings': True,
        'noplaylist': True,
        'noprogress': True,
        'retries': 3,
    }
    # YouTube needs a JavaScript runtime; yt-dlp only enables deno by default, so also offer Node.js (22+)
    # and QuickJS (`qjs`) when installed. yt-dlp skips any it does not support.
    runtimes = {name: {} for name, exe in (('node', 'node'), ('quickjs', 'qjs')) if shutil.which(exe)}
    if runtimes:
        opts['js_runtimes'] = runtimes
    return opts


#: Choices for video pages: key -> label.
QUALITIES = {'best': 'Best quality', '1080': '1080p', '720': '720p', '480': '480p', '360': '360p',
             'audio': 'Audio only'}


_titles = set()                 # dest/title of the downloads running now
_titles_lock = threading.Lock()


def _ffmpeg_available():
    return shutil.which('ffmpeg') is not None


def format_for(quality, ffmpeg):
    """yt-dlp's format selection for one of QUALITIES. Falls back to what the site has."""
    if quality == 'audio':
        return 'bestaudio/best'
    cap = f'[height<={quality}]' if quality in ('1080', '720', '480', '360') else ''
    single = f'best{cap}/best' if cap else 'best'
    return f'bestvideo{cap}+bestaudio/{single}' if ffmpeg else single


def _youtube_dl():
    try:
        from yt_dlp import YoutubeDL
    except ImportError:
        raise RuntimeError('yt-dlp is not installed; cannot download media links.')
    return YoutubeDL


def is_playlist_url(url):
    """'only' for a playlist page, 'part' for a video opened from a playlist, else ''."""
    try:
        p = urlparse(url)
        has_list = bool(parse_qs(p.query).get('list'))
    except ValueError:
        return ''
    host = (p.hostname or '').lower()
    if not has_list or not (host == 'youtu.be' or host == 'youtube.com' or host.endswith('.youtube.com')):
        return ''
    return 'only' if p.path.rstrip('/') == '/playlist' else 'part'


def list_playlist(url):
    """(title, [(video address, video title)]) of a playlist, without opening each video."""
    p = urlparse(url)
    page = f'https://www.youtube.com/playlist?list={parse_qs(p.query)["list"][0]}'
    opts = dict(_base_opts())
    opts.update({'extract_flat': 'in_playlist', 'noplaylist': False, 'skip_download': True})
    with _youtube_dl()(opts) as ydl:
        info = ydl.extract_info(page, download=False) or {}
    videos = []
    for e in info.get('entries') or []:
        address = (e or {}).get('url') or ''
        if address.startswith(('https://', 'http://')):
            videos.append((address, e.get('title') or ''))
    return info.get('title') or 'Playlist', videos


def download_media(url, dest, preferred_name=None, progress_callback=None, total_callback=None,
                   cancel_check=None, quality='best', limiter=None, created_callback=None,
                   title_callback=None):
    """Download a media page into *dest* and return the finished file's path.

      progress_callback(n)    n more bytes (video and audio are fetched one after the other)
      total_callback(n)       the size of everything together, as soon as it is known
      cancel_check()          return True to stop; what was fetched is kept for a later run
      created_callback(path)  a temporary file this download writes
      title_callback(title)   the page's title
    """
    YoutubeDL = _youtube_dl()
    dest = os.fspath(dest)
    os.makedirs(dest, exist_ok=True)
    ffmpeg = _ffmpeg_available()
    opts = dict(_base_opts())
    opts['format'] = format_for(quality, ffmpeg)
    if quality == 'audio' and ffmpeg:
        opts['postprocessors'] = [{'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3', 'preferredquality': '0'}]
    elif ffmpeg:
        opts['merge_output_format'] = 'mp4'

    seen = {}                   # file -> bytes already reported
    totals = {}                 # file -> its size
    state = {'expected': 0}
    mine = None                 # the title this download has claimed

    def stopped():
        return bool(cancel_check and cancel_check())

    def hook(d):
        name = d.get('filename') or ''
        for path in (d.get('tmpfilename'), name):
            if path and path not in totals and created_callback:
                created_callback(path)
        total = d.get('total_bytes') or d.get('total_bytes_estimate')
        if total:
            totals[name] = int(total)
            if total_callback:
                total_callback(max(state['expected'], sum(totals.values())))
        else:
            totals.setdefault(name, 0)
        new = int(d.get('downloaded_bytes') or 0) - seen.get(name, 0)
        first = name not in seen            # may include what an earlier run already fetched
        if new:
            seen[name] = seen.get(name, 0) + new
            if progress_callback:
                progress_callback(new)
            if limiter is not None and new > 0 and not first and d.get('status') == 'downloading':
                limiter.take(new, cancel_check)
        if stopped():
            raise DownloadAborted('paused by user')

    opts['progress_hooks'] = [hook]
    try:
        with YoutubeDL(dict(opts, skip_download=True, progress_hooks=[])) as ydl:
            info = ydl.extract_info(url, download=False) or {}
        if info.get('entries'):
            info = next((e for e in info['entries'] if e), {})
        if stopped():
            raise DownloadAborted('paused by user')
        stem = _sanitize(preferred_name or info.get('title'))
        if title_callback:
            title_callback(stem)
        state['expected'] = sum(int(f.get('filesize') or f.get('filesize_approx') or 0)
                                for f in info.get('requested_formats') or [info])
        if state['expected'] and total_callback:
            total_callback(state['expected'])
        with _titles_lock:
            taken = os.path.join(dest, stem) in _titles or any(
                os.path.exists(os.path.join(dest, stem + ext)) for ext in ('.mp4', '.mp3', '.m4a', '.webm', '.mkv'))
            if not taken:
                mine = os.path.join(dest, stem)
                _titles.add(mine)
        if taken:
            # Another video with this title, or the same one in another quality: keep both.
            stem = _sanitize(f"{stem[:140]} [{info.get('id') or 'copy'} {quality}]")
        opts['outtmpl'] = os.path.join(dest, stem.replace('%', '%%') + '.%(ext)s')
        with YoutubeDL(opts) as ydl:
            result = ydl.extract_info(info.get('webpage_url') or url, download=True) or {}
    except Exception as exc:  # noqa: BLE001
        if stopped():
            raise DownloadAborted('paused by user') from None
        # A clear error helps a lot here (blocked page, age gate, geo, etc.)
        raise RuntimeError(f'Media download failed: {str(exc).strip() or exc!r}') from exc
    finally:
        with _titles_lock:
            _titles.discard(mine)

    if result.get('entries'):
        result = next((e for e in result['entries'] if e), {})
    finish = next((d['filepath'] for d in result.get('requested_downloads') or [] if d.get('filepath')), None)
    if not finish or not os.path.exists(finish):
        raise RuntimeError('Media download finished but output file not found')
    return os.path.abspath(finish)


class DownloadAborted(Exception):
    """Raised inside yt-dlp's progress hook to stop it."""
