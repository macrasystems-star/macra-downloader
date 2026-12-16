#!/usr/bin/env python3
"""Downloads must come out right or not at all: servers that misbehave, interruptions, and the window's
queue, removal and restart. Everything runs against a local test server.

    QT_QPA_PLATFORM=offscreen python3 test_reliability.py
"""
import hashlib
import http.server
import os
import re
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import download_manager as dm  # noqa: E402

A, B = os.urandom(1_200_000), os.urandom(1_200_000)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_HEAD(self):
        self.send_error(405)

    def do_GET(self):
        s = self.server
        s.requests += 1
        if s.status:
            self.send_error(s.status)
            return
        body = s.files.get(self.path, s.body)
        want = re.match(r'bytes=(\d+)-(\d+)', self.headers.get('Range') or '')
        tag = '"%s"' % hashlib.md5(body).hexdigest()
        ranged = want and (s.mode == 'ok' or (s.mode == 'liar' and want[2] == '0'))
        if self.headers.get('If-Range') not in (None, tag):
            ranged = False
        data = body[int(want[1]):int(want[2]) + 1] if ranged else body
        self.send_response(206 if ranged else 200)
        if ranged:
            self.send_header('Content-Range', f'bytes {want[1]}-{int(want[1]) + len(data) - 1}/{len(body)}')
        if s.mode != 'nosize':
            self.send_header('Content-Length', str(len(data)))
        self.send_header('ETag', tag)
        for k, v in s.extra.items():
            self.send_header(k, v)
        self.end_headers()
        if len(data) > 1 and s.drops > 0:
            s.drops -= 1
            self.wfile.write(data[:5000])
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        try:
            for i in range(0, len(data), 30000):
                self.wfile.write(data[i:i + 30000])
                if s.delay:
                    time.sleep(s.delay)
        except OSError:
            pass


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self):
        super().__init__(('127.0.0.1', 0), Handler)
        self.body, self.mode, self.drops, self.delay, self.status = A, 'ok', 0, 0, 0
        self.files, self.extra, self.requests = {}, {}, 0
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, *_):
        pass

    def url(self, path='/f.bin'):
        return f'http://127.0.0.1:{self.server_port}{path}'


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.srv = Server()
        self.out = self.dir / 'f.bin'

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()


class EngineTests(Base):
    def get(self, stop_after=None, **kw):
        got = [0]

        def count(n):
            got[0] += n
        self.counted = got
        kw.setdefault('connections', 4)
        return dm.download_file(self.srv.url(), self.out, show_progress=False, progress_callback=count,
                                cancel_check=(lambda: got[0] > stop_after) if stop_after else None, **kw)

    def pause(self, after=300_000):
        self.srv.delay = 0.01
        with self.assertRaises(dm.DownloadAborted):
            self.get(stop_after=after)
        self.srv.delay = 0
        self.assertFalse(self.out.exists())     # an unfinished file never has the final name

    def check(self, want):
        self.assertEqual(self.out.read_bytes(), want)
        self.assertEqual([p.name for p in self.dir.iterdir()], ['f.bin'])

    def test_pause_and_resume_continues(self):
        self.pause()
        self.get()
        self.check(A)
        self.assertLess(self.counted[0], len(A))            # only the rest was fetched

    def test_resume_with_other_connection_count(self):
        self.pause()
        self.get(connections=9)
        self.check(A)

    def test_file_changed_on_server(self):
        self.pause()
        self.srv.body = B
        self.get()
        self.check(B)

    def test_file_changed_without_etag_support_in_old_pieces(self):
        self.pause()
        dm.meta_file(self.out).unlink()                     # as version 1.5 left it
        self.get()
        self.check(A)

    def test_no_ranges_and_no_size(self):
        for mode in ('noranges', 'nosize'):
            with self.subTest(mode):
                self.srv.mode = mode
                self.pause()
                self.get()
                self.check(A)
                self.out.unlink()

    def test_server_that_only_claims_ranges(self):
        self.srv.mode = 'liar'
        self.get()
        self.check(A)
        self.assertEqual(self.counted[0], len(A))

    def test_dropped_connections_are_retried(self):
        self.srv.drops = 5
        self.get()
        self.check(A)

    def test_gives_up_when_server_is_gone(self):
        self.pause()
        self.srv.status = 503
        with mock.patch.object(dm, 'MAX_FAILURES', 2), self.assertRaises(dm.NetworkError):
            self.get()
        self.srv.status = 0
        self.get()
        self.check(A)

    def test_missing_file_fails_at_once(self):
        self.srv.status = 404
        with self.assertRaisesRegex(RuntimeError, 'not found'):
            self.get()
        self.assertEqual(self.srv.requests, 1)

    def test_crash_while_joining(self):
        for crash_at in ('before', 'after'):        # before or after a joined piece is written down
            with self.subTest(crash_at):
                real = dm._save_meta

                def crash(output, meta):
                    if meta['joined'] == 3:
                        if crash_at == 'after':
                            real(output, meta)
                        raise KeyboardInterrupt
                    real(output, meta)
                with mock.patch.object(dm, '_save_meta', crash), self.assertRaises(KeyboardInterrupt):
                    self.get()
                self.assertFalse(self.out.exists())
                self.get()
                self.check(A)
                self.assertEqual(self.counted[0], 0)        # nothing was fetched twice
                self.out.unlink()

    def test_two_downloads_to_one_name_take_turns(self):
        self.srv.delay = 0.005
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.get(overwrite=False))) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(p.name for p in results), ['f (1).bin', 'f.bin'])
        for p in results:
            self.assertEqual(p.read_bytes(), A)

    def test_signed_in_download_is_not_replaced_by_a_login_page(self):
        self.pause()
        self.srv.body = b'<html>please sign in</html>'
        with self.assertRaisesRegex(RuntimeError, 'sign in'):
            self.get(expect_same=True)
        self.srv.body = A
        self.get(expect_same=True)
        self.check(A)

    def test_empty_file(self):
        self.srv.body = b''
        self.get()
        self.check(b'')

    def test_not_enough_space(self):
        with mock.patch('shutil.disk_usage', return_value=mock.Mock(free=1000)), \
                self.assertRaisesRegex(RuntimeError, 'free space'):
            self.get()

    def test_speed_limit(self):
        t = time.monotonic()
        self.get(limiter=dm.RateLimiter(1_000_000))
        self.assertGreater(time.monotonic() - t, 0.8)
        self.check(A)

    def test_names_from_the_server(self):
        for header, name in (('attachment; filename="my report.pdf"', 'my report.pdf'),
                             ("attachment; filename=x.pdf; filename*=UTF-8''caf%C3%A9.pdf", 'café.pdf'),
                             ('attachment; filename="../../etc/passwd"', 'passwd'),
                             ('attachment; filename="C:\\\\x\\\\a.exe"', 'a.exe'), ('inline', '')):
            self.assertEqual(dm._disposition_name(header), name)

    def test_partial_files_matches_only_our_own(self):
        for n in ('f.bin.part0', 'f.bin.part12', 'f.bin.part.json', 'f.bin.part0.zip', 'f.bin.partial', 'f.bin.txt'):
            (self.dir / n).write_text('x')
        self.assertEqual(sorted(p.name for p in dm.partial_files(self.out)),
                         ['f.bin.part.json', 'f.bin.part0', 'f.bin.part12'])


class WindowTests(Base):
    def setUp(self):
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtWidgets import QApplication
        import download_store
        import update_check
        existing = QCoreApplication.instance()
        if existing is not None and not isinstance(existing, QApplication):
            self.skipTest('needs its own process: run test_reliability.py by itself')
        super().setUp()
        self.app = existing or QApplication([])
        self.save = self.dir / 'save'
        self.save.mkdir()
        for p in (mock.patch.object(download_store, 'DB_PATH', self.dir / 'downloads.db'),
                  mock.patch.object(update_check, 'SETTINGS_FILE', self.dir / 'settings.json'),
                  mock.patch.dict(os.environ, {'MACRA_DOWNLOADER_HANDOFF': str(self.dir / 'handoff.json')}),
                  mock.patch.object(sys, 'argv', ['x'])):
            p.start()
            self.addCleanup(p.stop)
        update_check.save_settings({'check_updates': False, 'folder': str(self.save)})
        self.win = self.window()

    def window(self):
        import download_manager_gui as gui
        self.gui = gui
        return gui.DownloadWindow()

    def tearDown(self):
        self.win._quit()
        super().tearDown()

    def wait(self, condition, seconds=20):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            self.app.processEvents()
            if condition():
                return
            time.sleep(0.01)
        self.fail('timed out: ' + str([(i.name, i.status, i.error) for i in self.win._items]))

    def statuses(self):
        return [i.status for i in self.win._items]

    def yes(self):
        box = self.gui.QMessageBox
        return mock.patch.object(box, 'question', return_value=box.Yes)

    def test_queue_runs_a_few_at_a_time(self):
        self.srv.delay = 0.01
        self.win.active_spin.setValue(2)
        most = [0]
        for i in range(5):
            self.win._add_download(url=self.srv.url(f'/{i}.bin'))

        def done():
            most[0] = max(most[0], self.statuses().count('Downloading'))
            return self.statuses() == ['Complete'] * 5
        self.wait(done)
        self.assertEqual(most[0], 2)

    def test_same_name_from_two_sites(self):
        self.srv.files = {'/x/setup.exe': A, '/y/setup.exe': B}
        self.win._add_download(url=self.srv.url('/x/setup.exe'))
        self.win._add_download(url=self.srv.url('/y/setup.exe'))
        self.wait(lambda: self.statuses() == ['Complete'] * 2)
        self.assertEqual([i.file_path.read_bytes() for i in self.win._items], [A, B])

    def test_same_link_twice_is_one_download(self):
        self.srv.delay = 0.02
        first = self.win._add_download(url=self.srv.url())
        self.assertIs(self.win._add_download(url=self.srv.url()), first)
        self.assertEqual(len(self.win._items), 1)

    def test_remove_only_deletes_its_own_files(self):
        mine = [self.save / n for n in ('report.docx', 'report.pdf', 'report.part0.zip')]
        for p in mine:
            p.write_text('mine')
        self.srv.delay = 0.05
        item = self.win._add_download(url=self.srv.url('/report'))
        self.wait(lambda: item.downloaded > 0)
        with self.yes():
            self.win._remove_download(item)
        self.wait(lambda: sorted(self.save.iterdir()) == sorted(mine))

    def test_remove_finished_keeps_the_file(self):
        item = self.win._add_download(url=self.srv.url())
        self.wait(lambda: item.status == 'Complete')
        self.win._remove_download(item)
        self.assertEqual((self.save / 'f.bin').read_bytes(), A)
        self.assertEqual(self.win.store.all(), [])

    def test_clear_finished_keeps_the_rest_and_stays_cleared(self):
        self.srv.files = {'/b.bin': B}
        a = self.win._add_download(url=self.srv.url())
        self.wait(lambda: a.status == 'Complete')
        self.srv.delay = 0.05
        b = self.win._add_download(url=self.srv.url('/b.bin'))
        self.wait(lambda: b.downloaded > 0)
        self.win._pause_item(b)
        self.wait(lambda: b.status == 'Paused')
        self.win._clear_finished()
        self.assertEqual([i.name for i in self.win._items], ['b.bin'])
        self.assertEqual([r['filename'] for r in self.win.store.all()], ['b.bin'])

    def test_close_and_reopen_continues_and_remembers(self):
        self.srv.delay = 0.02
        self.win.conn_spin.setValue(5)
        self.win.quality_box.setCurrentIndex(2)
        item = self.win._add_download(url=self.srv.url())
        self.wait(lambda: item.downloaded > 200_000)
        self.win._quit()
        self.srv.delay = 0
        self.win = self.window()
        self.assertEqual((self.win.conn_spin.value(), self.win.quality_box.currentData()), (5, '720'))
        self.wait(lambda: self.statuses() == ['Complete'])
        self.assertEqual((self.save / 'f.bin').read_bytes(), A)

    def test_quick_pause_and_resume(self):
        self.srv.delay = 0.01
        item = self.win._add_download(url=self.srv.url())
        for _ in range(4):
            before = item.downloaded
            self.wait(lambda: item.downloaded > before)
            self.win._pause_item(item)
            self.wait(lambda: item.status == 'Paused')
            self.win._resume_item(item)
        self.wait(lambda: item.status == 'Complete')
        self.assertEqual((self.save / 'f.bin').read_bytes(), A)

    def test_connection_loss_is_retried_later(self):
        with mock.patch.object(dm, 'MAX_FAILURES', 1), mock.patch.object(self.gui, 'RETRY_AFTER', (1, 1, 1)):
            self.srv.status = 503
            item = self.win._add_download(url=self.srv.url())
            self.wait(lambda: item.retries == 1)
            self.assertEqual(item.status, 'Queued')
            self.srv.status = 0
            self.wait(lambda: item.status == 'Complete')

    def test_server_name_is_used(self):
        self.srv.extra = {'Content-Disposition': 'attachment; filename="invoice 7.pdf"'}
        item = self.win._add_download(url=self.srv.url('/download?id=7'))
        self.wait(lambda: item.status == 'Complete')
        self.assertEqual(item.file_path, self.save / 'invoice 7.pdf')
        self.assertEqual(self.win.store.all()[0]['filename'], 'invoice 7.pdf')

    def test_copied_links_are_only_offered(self):
        clip = self.app.clipboard()
        for text, offered in (('https://news.example.com/article', False), ('https://example.com/a%20b.zip?x=1', True),
                              ('https://youtu.be/abc', True), ('magnet:?xt=urn:btih:' + 'a' * 40, True),
                              ('hello world', False)):
            self.win.banner.hide()
            clip.setText(text)
            self.win._poll_clipboard()
            self.assertEqual(not self.win.banner.isHidden(), offered, text)
        self.assertEqual(self.win._items, [])

    def test_several_links_at_once(self):
        self.win.url_edit.setText(f'{self.srv.url("/1.bin")} {self.srv.url("/2.bin")}')
        self.win._add_from_box()
        self.wait(lambda: self.statuses() == ['Complete'] * 2)
        self.win.url_edit.setText('not a link')
        self.win._add_from_box()
        self.assertEqual(len(self.win._items), 2)

    def test_handlers_run_in_the_ui_thread(self):
        seen = set()
        real = self.win._on_progress
        self.win._on_progress = lambda *a: (seen.add(threading.current_thread()), real(*a))
        item = self.win._add_download(url=self.srv.url())
        self.wait(lambda: item.status == 'Complete')
        self.assertEqual(seen, {threading.main_thread()})


class OldDatabase(unittest.TestCase):
    def test_version_1_5_database_is_upgraded(self):
        from download_store import SCHEMA, DownloadStore
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'old.db'
            db = sqlite3.connect(path)
            db.execute(SCHEMA)
            db.execute("INSERT INTO downloads VALUES (1,'https://x/a.zip','/tmp','a.zip',32,10,5,'Paused',1,1)")
            db.commit()
            db.close()
            store = DownloadStore(path)
            row = store.get(1)
            self.assertEqual((row['filename'], row['quality'], row['signed_in']), ('a.zip', None, 0))
            store.update(1, filename='b.zip', quality='720')
            self.assertEqual(store.get(1)['filename'], 'b.zip')
            store.close()


if __name__ == '__main__':
    unittest.main()
