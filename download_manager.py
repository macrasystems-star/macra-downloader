#!/usr/bin/env python3
"""Multi-connection file downloader (the engine behind Macra Downloader).

    python3 download_manager.py URL [-o OUTPUT] [-n CONNECTIONS]

A file is fetched in up to 32 pieces (HTTP ranges). The rules that keep the result correct:
- Pieces are only joined when every byte of the file has arrived; until then nothing appears under the
  final name.
- What has been fetched is described in ``<name>.part.json`` (size, ETag, Last-Modified, piece borders). A
  later run continues only if the server still has the same file; otherwise it starts again.
- A server that answers a piece request with the whole file is noticed, and the file is then fetched
  over one connection from the start.
- Dropped connections and busy servers are retried for as long as the download is getting anywhere.
"""

import argparse
import json
import math
import mimetypes
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests
from tqdm import tqdm

CHUNK_SIZE = 64 * 1024
COPY_SIZE = 1024 * 1024
#: Seconds to wait for a connection / for the next bytes.
TIMEOUT = (15, 45)
#: Failures in a row, with nothing received by any piece in between, before giving up.
MAX_FAILURES = 7
#: Longest pause between two attempts.
MAX_BACKOFF = 20
#: Answers that mean "not now" rather than "no" (403: some servers use it for "too many connections").
BUSY = {403, 408, 425, 429, 500, 502, 503, 504, 509}


class DownloadAborted(Exception):
    """Paused or canceled via *cancel_check*. What has been fetched stays on disk for a later run."""


class NetworkError(RuntimeError):
    """The connection or the server failed for now: worth trying again later."""


class _RangeIgnored(Exception):
    """The server sent something other than the piece that was asked for."""


class RateLimiter:
    """A speed limit shared by every connection of every download. rate: bytes per second, 0 = no limit."""

    def __init__(self, rate=0):
        self._lock = threading.Lock()
        self._rate = 0
        self._next = 0.0
        self.set_rate(rate)

    @property
    def rate(self):
        return self._rate

    def set_rate(self, rate):
        with self._lock:
            self._rate = max(0, int(rate or 0))
            self._next = 0.0                    # forget the waiting time of the previous limit

    def take(self, n, cancel_check=None):
        """Wait until *n* more bytes fit in the limit."""
        with self._lock:
            rate = self._rate
            if not rate:
                return
            now = time.monotonic()
            start = max(self._next, now)
            self._next = start + n / rate
        while time.monotonic() < start and self._rate == rate:
            if cancel_check is not None and cancel_check():
                return
            time.sleep(min(0.2, max(0.001, start - time.monotonic())))


# ----- what the server has ---------------------------------------------------------------------------
class Remote:
    """What the server says about the file."""

    def __init__(self, size=None, ranges=False, etag='', modified='', name='', ctype=''):
        self.size = size
        self.ranges = ranges
        self.etag = etag
        self.modified = modified
        self.name = name                        # the file name the server suggests ('' if none)
        self.ctype = ctype

    def validator(self):
        """For If-Range: only a strong ETag or a date can be used there."""
        if self.etag and not self.etag.startswith('W/'):
            return self.etag
        return '' if self.etag else self.modified

    def same_as(self, meta):
        """Is this still the file described by *meta* (from a .part.json)?"""
        if meta.get('size') != self.size:
            return False
        for key, value in (('etag', self.etag), ('modified', self.modified)):
            if meta.get(key) and value:
                return meta[key] == value
        return True


def _disposition_name(header):
    """The file name in a Content-Disposition header, without any folder."""
    if not header:
        return ''
    m = re.search(r"filename\*\s*=\s*([\w-]+)'[^']*'([^;]+)", header, re.I)
    if m:
        try:
            name = unquote(m.group(2).strip().strip('"'), encoding=m.group(1), errors='replace')
        except LookupError:
            name = unquote(m.group(2).strip().strip('"'))
    else:
        m = re.search(r'filename\s*=\s*("((?:[^"\\]|\\.)*)"|[^;]+)', header, re.I)
        if not m:
            return ''
        name = re.sub(r'\\(.)', r'\1', m.group(2)) if m.group(2) is not None else m.group(1).strip()
        try:
            name = name.encode('latin-1').decode('utf-8')       # headers arrive as latin-1
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return name.replace('\\', '/').rsplit('/', 1)[-1].strip()


def _suggested_name(url, resp):
    name = _disposition_name(resp.headers.get('Content-Disposition'))
    if name:
        return name
    asked = unquote(urlparse(url).path).rsplit('/', 1)[-1]
    if os.path.splitext(asked)[1]:
        return ''                               # the address already names a file
    final = unquote(urlparse(resp.url).path).rsplit('/', 1)[-1]
    if os.path.splitext(final)[1]:
        return final
    ctype = resp.headers.get('Content-Type', '').split(';')[0].strip().lower()
    ext = mimetypes.guess_extension(ctype) if ctype and ctype != 'application/octet-stream' else None
    return (final or asked or 'download') + ext if ext else ''


def probe(url, session) -> Remote:
    """Ask for the first byte: shows the size, whether pieces work, and the file's identity. (Not a HEAD
    request: some servers refuse those.)"""
    with session.get(url, headers={'Range': 'bytes=0-0'}, stream=True, timeout=TIMEOUT) as r:
        if r.status_code == 416:                # an empty file has no first byte
            return Remote(size=0, name=_suggested_name(url, r))
        r.raise_for_status()
        info = Remote(etag=r.headers.get('ETag', ''), modified=r.headers.get('Last-Modified', ''),
                      name=_suggested_name(url, r), ctype=r.headers.get('Content-Type', ''))
        if r.headers.get('Content-Encoding', 'identity').lower() not in ('', 'identity'):
            return info                         # compressed on the way: its sizes are not the file's
        if r.status_code == 206:
            m = re.match(r'bytes\s+0-0/(\d+)', r.headers.get('Content-Range', ''))
            if m:
                info.size, info.ranges = int(m.group(1)), True
        elif r.headers.get('Content-Length', '').isdigit():
            info.size = int(r.headers['Content-Length'])
        return info


def get_file_size(url: str, session: requests.Session) -> int:
    """The size of the remote file in bytes, or None if the server does not say."""
    return probe(url, session).size


def make_session(headers=None, cookies=None) -> requests.Session:
    """A requests session carrying a browser's headers and cookies.

    *headers*: e.g. {'Referer': ..., 'User-Agent': ...}.
    *cookies*: [{'name', 'value', 'domain', 'path', 'secure'}] as browsers
    report them. They go into the cookie jar with their domain, so requests
    only sends each cookie to its own site (not to a server a redirect leads to).
    """
    session = requests.Session()
    session.headers['Accept-Encoding'] = 'identity'     # the file itself, not a compressed copy
    adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=32)
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    for key, value in (headers or {}).items():
        if value:
            session.headers[key] = value
    for c in cookies or []:
        try:
            session.cookies.set_cookie(requests.cookies.create_cookie(
                c['name'], c['value'], domain=c['domain'],
                path=c.get('path') or '/', secure=bool(c.get('secure'))))
        except (KeyError, TypeError, ValueError):
            pass
    return session


# ----- files on disk ----------------------------------------------------------------------------------
def part_file(output, index):
    return Path(f'{output}.part{index}')


def meta_file(output):
    return Path(f'{output}.part.json')


def partial_files(output):
    """Every file this engine may have left for *output*, and nothing else."""
    output = Path(output)
    pattern = re.compile(re.escape(output.name) + r'\.part(\d+|\.json|\.json\.tmp)')
    try:
        return [p for p in output.parent.iterdir() if pattern.fullmatch(p.name)]
    except OSError:
        return []


def remove_partial(output):
    for p in partial_files(output):
        try:
            p.unlink()
        except OSError:
            pass


def free_name(path):
    """*path*, or "name (1).ext" ... when something already has that name."""
    path = Path(path)
    i, candidate = 1, path
    while candidate.exists():
        candidate = path.with_name(f'{path.stem} ({i}){path.suffix}')
        i += 1
    return candidate


def _load_meta(output):
    try:
        data = json.loads(meta_file(output).read_text(encoding='utf-8'))
        sizes = data['sizes']
        if isinstance(sizes, list) and sizes and all(isinstance(s, int) and s >= 0 for s in sizes):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _save_meta(output, meta):
    tmp = Path(f'{meta_file(output)}.tmp')
    tmp.write_text(json.dumps(meta), encoding='utf-8')
    os.replace(tmp, meta_file(output))


def _size_of(path):
    try:
        return path.stat().st_size
    except OSError:
        return 0


def combine_parts(part_files, output_path: Path, joined=1, on_joined=None):
    """Append every piece to the first one, then give it the final name. A piece is deleted as soon as it
    is in, so this needs little extra disk space. *on_joined(n)* is told after piece n is safely in."""
    part_files = [Path(p) for p in part_files]
    with open(part_files[0], 'ab') as out:
        for i in range(joined, len(part_files)):
            with open(part_files[i], 'rb') as part:
                while True:
                    data = part.read(COPY_SIZE)
                    if not data:
                        break
                    out.write(data)
            out.flush()
            os.fsync(out.fileno())
            if on_joined is not None:
                on_joined(i + 1)
            part_files[i].unlink()
    os.replace(part_files[0], output_path)


_busy_outputs = {}
_busy_lock = threading.Lock()


class _Claim:
    """Only one download at a time may write the pieces of one output file (for example when a download
    is resumed before the paused one has let go)."""

    def __init__(self, output, cancel_check):
        self.key = os.path.abspath(output)
        self.cancel_check = cancel_check

    def __enter__(self):
        while True:
            with _busy_lock:
                if self.key not in _busy_outputs:
                    _busy_outputs[self.key] = True
                    return self
            if self.cancel_check is not None and self.cancel_check():
                raise DownloadAborted('paused by user')
            time.sleep(0.1)

    def __exit__(self, *_):
        with _busy_lock:
            _busy_outputs.pop(self.key, None)


# ----- fetching ----------------------------------------------------------------------------------------
class Transfer:
    """One running download. ``done`` and ``sizes`` (bytes per piece) are for showing progress."""

    def __init__(self, url, output, session, progress_callback, cancel_check, limiter):
        self.url = url
        self.output = output
        self.session = session
        self.progress_callback = progress_callback
        self.cancel_check = cancel_check or (lambda: False)
        self.limiter = limiter
        self.sizes = []
        self.done = []
        self.received = 0                       # by all pieces, in this run
        self.stopped = False                    # another piece failed for good
        self.lock = threading.Lock()

    def check(self):
        if self.cancel_check() or self.stopped:
            raise DownloadAborted('paused by user')

    def add(self, index, n):
        with self.lock:
            self.done[index] += n
            if n > 0:
                self.received += n
            if self.progress_callback:
                self.progress_callback(n)

    def keep_trying(self, attempt, limit=None):
        """Run *attempt* until it succeeds. Gives up after MAX_FAILURES in a row without any progress, or
        after *limit* failures in all (for attempts that start from the beginning each time)."""
        failures, seen, tries = 0, -1, 0
        while True:
            self.check()
            try:
                return attempt()
            except (DownloadAborted, _RangeIgnored, OSError) as exc:
                # requests' errors are OSErrors too; a full disk and the like are not worth repeating
                if not isinstance(exc, requests.RequestException):
                    raise
                code = exc.response.status_code if exc.response is not None else None
                if code is not None and (code not in BUSY or (code == 403 and not self.received)):
                    raise RuntimeError(_explain(code)) from exc
                if isinstance(exc, (requests.exceptions.InvalidURL, requests.exceptions.InvalidSchema,
                                    requests.exceptions.MissingSchema, requests.exceptions.TooManyRedirects)):
                    raise RuntimeError(str(exc)) from exc
                if isinstance(exc, requests.exceptions.SSLError) and 'CERTIFICATE' in str(exc).upper():
                    raise RuntimeError("The site's security certificate is not valid, so the download was "
                                       'stopped.') from exc
                tries += 1
                failures = 1 if self.received != seen else failures + 1
                seen = self.received
                if failures >= MAX_FAILURES or (limit and tries >= limit):
                    raise NetworkError(_explain(code) if code else
                                       'The connection was lost and could not be restored.') from exc
                until = time.monotonic() + min(MAX_BACKOFF, 2 ** min(tries - 1, 6))
                while time.monotonic() < until:
                    self.check()
                    time.sleep(0.1)

    def fetch_part(self, index, start, validator):
        """Piece *index*, which begins at byte *start* of the file. Continues a half-fetched piece."""
        path, want = part_file(self.output, index), self.sizes[index]

        def attempt():
            have = _size_of(path)
            if have >= want:
                return
            headers = {'Range': f'bytes={start + have}-{start + want - 1}'}
            if validator:
                headers['If-Range'] = validator
            with self.session.get(self.url, headers=headers, stream=True, timeout=TIMEOUT) as r:
                if r.status_code == 416:
                    raise _RangeIgnored()
                r.raise_for_status()
                sent = re.match(r'bytes\s+(\d+)-\d+/(\d+|\*)', r.headers.get('Content-Range', ''))
                if (r.status_code != 206 or not sent or int(sent.group(1)) != start + have
                        or sent.group(2) not in ('*', str(sum(self.sizes)))):
                    raise _RangeIgnored()
                with open(path, 'ab') as f:
                    for chunk in r.iter_content(CHUNK_SIZE):
                        self.check()
                        chunk = chunk[:want - have]
                        if not chunk:
                            break
                        if self.limiter is not None:
                            self.limiter.take(len(chunk), self.cancel_check)
                        f.write(chunk)
                        have += len(chunk)
                        self.add(index, len(chunk))
            if have < want:
                raise requests.exceptions.ConnectionError('the connection closed early')

        self.keep_trying(attempt)

    def fetch_whole(self, size):
        """The file over one connection, from the start (the server cannot send pieces)."""
        path = part_file(self.output, 0)

        def attempt():
            self.add(0, -self.done[0])
            with self.session.get(self.url, stream=True, timeout=TIMEOUT) as r:
                r.raise_for_status()
                with open(path, 'wb') as f:
                    for chunk in r.iter_content(CHUNK_SIZE):
                        self.check()
                        if self.limiter is not None:
                            self.limiter.take(len(chunk), self.cancel_check)
                        f.write(chunk)
                        self.add(0, len(chunk))
            if size is not None and self.done[0] != size:
                raise requests.exceptions.ConnectionError('the file arrived with a different size')

        self.keep_trying(attempt, limit=6)

    def stop(self):
        self.stopped = True


def _explain(code):
    return {401: 'The site needs you to sign in first. Start the download from your browser.',
            403: 'The server refused this download (403). It may need a sign-in, or the link has expired.',
            404: 'The file was not found on the server (404).',
            410: 'The file is no longer on the server (410).',
            429: 'The server says there were too many requests (429).'}.get(
                code, f'The server answered with error {code}.')


def _split(size, connections):
    piece = math.ceil(size / max(1, connections))
    return [min(piece, size - start) for start in range(0, size, piece)]


def _resumable(output, remote, connections, expect_same):
    """Piece sizes to continue with, or None to start again. Returns (sizes, meta)."""
    meta = _load_meta(output)
    if meta is not None:
        joined = meta['joined'] = max(1, min(len(meta['sizes']), int(meta.get('joined') or 1)))
        whole = joined == 1 or _size_of(part_file(output, 0)) >= sum(meta['sizes'][:joined])
        if remote.ranges and sum(meta['sizes']) == remote.size and remote.same_as(meta) and whole:
            return meta['sizes'], meta
    elif remote.ranges and any(p.suffix != '.json' for p in partial_files(output)):
        # Pieces from version 1.5 or older have no description: only their sizes can be checked.
        sizes = _split(remote.size, connections)
        known = {part_file(output, i).name: s for i, s in enumerate(sizes)}
        if all(p.name in known and _size_of(p) <= known[p.name] for p in partial_files(output)):
            return sizes, None
    if expect_same and partial_files(output):
        raise RuntimeError('The site no longer gives the same file. It probably needs you to sign in: '
                           'start the download again from your browser.')
    return None, None


def _check_space(output, needed):
    import shutil
    try:
        free = shutil.disk_usage(Path(output).parent).free
    except OSError:
        return
    if needed > free:
        raise RuntimeError(f'Not enough free space: this needs {needed / 1e9:.1f} GB more and '
                           f'{free / 1e9:.1f} GB is free.')


def download_file(url: str, output_path, connections: int = 32, show_progress: bool = True,
                  progress_callback=None, cancel_check=None, headers=None, cookies=None,
                  limiter=None, start_callback=None, overwrite=True, rename=None,
                  expect_same=False) -> Path:
    """Download *url* to *output_path* with up to *connections* connections; returns the finished file's Path.

    Raises DownloadAborted when *cancel_check()* turns true (call again to continue), NetworkError when
    the connection or server gave up for now, and RuntimeError for anything else.

    progress_callback(n)      n more bytes (negative when the file had to be started again). Any thread.
    start_callback(remote, transfer)  once the size is known; transfer.done holds what is already there.
    headers, cookies          see make_session() (downloads handed over by a browser).
    limiter                   a RateLimiter.
    overwrite=False           never replace a file: use "name (1).ext" instead.
    rename(name)              turns the server's suggested name into a safe one; the finished file gets it.
    expect_same               continuing without the original sign-in: fail instead of starting again.
    """
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    connections = max(1, min(32, int(connections)))
    bar = tqdm(unit='B', unit_scale=True, desc='Downloading', dynamic_ncols=True, disable=not show_progress)

    def progressed(n):
        bar.update(n)
        if progress_callback:
            progress_callback(n)

    try:
        with _Claim(output, cancel_check), make_session(headers, cookies) as session:
            transfer = Transfer(url, output, session, progressed, cancel_check, limiter)
            remote = transfer.keep_trying(lambda: probe(url, session))
            bar.total = remote.size
            if expect_same and not partial_files(output) and remote.ctype.lower().startswith('text/html'):
                raise RuntimeError('The site sent a web page instead of the file. It probably needs you to '
                                   'sign in: start the download again from your browser.')
            _fetch(transfer, remote, connections, start_callback, expect_same)
            final = output
            if rename is not None and remote.name:
                final = output.with_name(rename(remote.name))
            if not overwrite:
                final = free_name(final)
            _finish(transfer, final)
            return final
    except OSError as exc:
        raise RuntimeError(f'Could not save the file: {exc.strerror or exc}') from exc
    finally:
        bar.close()


def _fetch(transfer, remote, connections, start_callback, expect_same):
    """Bring every piece of the file to disk."""
    output = transfer.output
    sizes, meta = _resumable(output, remote, connections, expect_same)
    if sizes is None:
        remove_partial(output)
        if not remote.ranges or not remote.size:
            transfer.sizes, transfer.done = [remote.size or 0], [0]
            if start_callback:
                start_callback(remote, transfer)
            if remote.size == 0:
                part_file(output, 0).touch()
                return
            _check_space(output, remote.size or 0)
            transfer.fetch_whole(remote.size)
            return
        sizes = _split(remote.size, connections)

    transfer.sizes = sizes
    if meta is None:
        meta = {'url': transfer.url, 'size': remote.size, 'etag': remote.etag,
                'modified': remote.modified, 'sizes': sizes, 'joined': 1}
        _save_meta(output, meta)
    transfer.meta = meta
    joined = meta['joined']
    if _size_of(part_file(output, 0)) > sum(sizes[:joined]):
        # Stopped while joining: the first file holds *joined* pieces plus a bit of the next one.
        os.truncate(part_file(output, 0), sum(sizes[:joined]))
    transfer.done = [s if i < joined and joined > 1 else min(s, _size_of(part_file(output, i)))
                     for i, s in enumerate(sizes)]
    if start_callback:
        start_callback(remote, transfer)
    left = [i for i, s in enumerate(sizes) if transfer.done[i] < s]
    _check_space(output, sum(sizes[i] - transfer.done[i] for i in left) + (max(sizes) if len(sizes) > 1 else 0))
    if not left:
        return
    starts = [sum(sizes[:i]) for i in range(len(sizes))]
    problem = None
    with ThreadPoolExecutor(max_workers=min(connections, len(left))) as pool:
        jobs = [pool.submit(transfer.fetch_part, i, starts[i], remote.validator()) for i in left]
        for job in as_completed(jobs):
            exc = job.exception()
            if exc is not None and (problem is None or isinstance(problem, DownloadAborted)):
                problem = exc                   # the first real one; the others only follow from stop()
                transfer.stop()
    if isinstance(problem, _RangeIgnored):
        # The file changed meanwhile, or the server only claimed to support pieces: one connection it is.
        if expect_same:
            raise RuntimeError('The site no longer gives the same file. Start the download again from your browser.')
        remove_partial(output)
        transfer.stopped = False
        transfer.add(0, -sum(transfer.done))
        fresh = transfer.keep_trying(lambda: probe(transfer.url, transfer.session))
        transfer.sizes, transfer.done, transfer.meta = [fresh.size or 0], [0], None
        if start_callback:
            start_callback(fresh, transfer)
        transfer.fetch_whole(fresh.size)
    elif problem is not None:
        raise problem


def _finish(transfer, final):
    output, sizes = transfer.output, transfer.sizes
    meta = getattr(transfer, 'meta', None)

    def on_joined(n):
        meta['joined'] = n
        _save_meta(output, meta)

    if transfer.cancel_check():
        raise DownloadAborted('paused by user')
    combine_parts([part_file(output, i) for i in range(len(sizes))], final,
                  joined=int(meta.get('joined') or 1) if meta else 1, on_joined=on_joined if meta else None)
    remove_partial(output)


def main():
    parser = argparse.ArgumentParser(description='Multi-threaded file download manager')
    parser.add_argument('url', help='URL / magnet / .torrent path of the file to download')
    parser.add_argument('-o', '--output', help='Output file name (default: derived from URL)', default=None)
    parser.add_argument('-n', '--connections', type=int,
                        help='Number of parallel connections (pieces)', default=32)
    parser.add_argument('-l', '--limit', type=int, metavar='KB', default=0, help='Speed limit in kB per second')
    parser.add_argument('--no-progress', action='store_true', help='Disable the progress bar')
    args = parser.parse_args()

    url = args.url
    # Torrent / magnet passthrough on the CLI (needs libtorrent installed).
    try:
        from torrent_downloader import is_torrent_source, download_torrent
        if is_torrent_source(url):
            output_name = args.output or None
            dest_dir = str(Path(output_name).parent) if output_name else '.'
            final = download_torrent(url, dest_dir or '.')
            print(f'Download completed: {final}')
            return
    except RuntimeError as e:
        sys.stderr.write(f'Error: {e}\n')
        sys.exit(1)
    except ImportError:
        pass
    output_path = Path(args.output or os.path.basename(urlparse(url).path) or 'downloaded_file')

    try:
        output_path = download_file(url, output_path, connections=args.connections,
                                    show_progress=not args.no_progress,
                                    limiter=RateLimiter(args.limit * 1024))
    except RuntimeError as e:
        sys.stderr.write(f'Error: {e}\n')
        sys.exit(1)
    except KeyboardInterrupt:
        sys.stderr.write('\nStopped. Run the same command to continue.\n')
        sys.exit(130)

    print(f'Download completed: {output_path}')


if __name__ == '__main__':
    main()
