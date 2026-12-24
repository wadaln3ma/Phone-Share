"""Download names, move (delete after a complete download), rename and delete."""

import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import phone_share as ps  # noqa: E402

FORM = {"Content-Type": "application/x-www-form-urlencoded"}


class ManageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.httpd = ps.Server(("127.0.0.1", 0), ps.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.root = tempfile.mkdtemp(dir=self.tmp)
        ps.CFG.root, ps.CFG.pin, ps.CFG.token = self.root, "1111", "tok"
        ps.CFG.shares, ps.CFG.exclude = {}, []
        ps.CFG.hidden = ps.CFG.read_only = False
        ps.CFG.edit = True

    def tearDown(self):
        ps.CFG.edit, ps.CFG.read_only = True, False

    def write(self, rel, data=b"x" * 1000):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def exists(self, rel, settle=False):
        """settle=True: give the server a moment to finish deleting after the last byte went out."""
        path = os.path.join(self.root, rel)
        for _ in range(40 if settle else 1):
            if not os.path.lexists(path):
                return False
            time.sleep(0.05)
        return True

    def req(self, method, path, body=None, headers=None):
        h = dict(headers or {})
        h["Cookie"] = "share_tok=tok"
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def post(self, path, pairs):
        r, body = self.req("POST", path, urllib.parse.urlencode(pairs), FORM)
        return r, body

    def api(self, path, pairs):
        r, body = self.post(path, pairs)
        return r.status, json.loads(body)

    # ------------------------------------------------------------ download names
    def test_raw_download_with_chosen_name_keeps_extension(self):
        self.write("Docs/report.pdf")
        r, _ = self.req("GET", "/raw/Docs/report.pdf?dl=1&name=" + urllib.parse.quote("Q4 تقرير"))
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("Content-Disposition"),
                         "attachment; filename*=UTF-8''" + urllib.parse.quote("Q4 تقرير.pdf"))
        r, _ = self.req("GET", "/raw/Docs/report.pdf?dl=1&name=../../etc%2Fpasswd")
        self.assertNotIn("/", urllib.parse.unquote(r.getheader("Content-Disposition").split("''")[1]))

    def test_zip_with_chosen_name(self):
        self.write("A/1.txt")
        self.write("B/2.txt")
        r, _ = self.post("/zip", [("p", "A"), ("p", "B"), ("name", "Trip photos")])
        self.assertEqual(r.status, 200)
        self.assertIn(urllib.parse.quote("Trip photos.zip"), r.getheader("Content-Disposition"))
        r, _ = self.post("/zip", [("p", "A"), ("p", "B")])
        self.assertIn("2-files.zip", r.getheader("Content-Disposition"))     # default unchanged

    def test_download_survives_sendfile_failing_midway(self):
        import errno
        import socket
        data = os.urandom(3 * 1024 * 1024 + 123)
        self.write("big.mkv", data)
        real = socket.socket.sendfile

        def flaky(sock, f, offset=0, count=None):     # like 32-bit systems past 2/4 GB
            if offset >= 1024 * 1024:
                raise OSError(errno.EOVERFLOW, "Value too large")
            return real(sock, f, offset, min(count, 1024 * 1024 - offset))
        socket.socket.sendfile = flaky
        try:
            r, body = self.req("GET", "/raw/big.mkv?dl=1")
        finally:
            socket.socket.sendfile = real
        self.assertEqual((r.status, body), (200, data))

    def test_download_without_sendfile(self):
        data = os.urandom(2 * 1024 * 1024 + 7)
        self.write("v.mp4", data)
        old, ps.USE_SENDFILE = ps.USE_SENDFILE, False
        try:
            r, body = self.req("GET", "/raw/v.mp4?dl=1", headers={"Range": "bytes=100-"})
        finally:
            ps.USE_SENDFILE = old
        self.assertEqual((r.status, body), (206, data[100:]))

    # ------------------------------------------------------------ resumable ZIP
    def zip_url(self, *paths, move=False):
        q = [("p", x) for x in paths] + ([("move", "1")] if move else [])
        return "/zip?" + urllib.parse.urlencode(q)

    def make_season(self):
        for i in range(1, 5):
            self.write(f"Season 1/E0{i}.mkv", os.urandom(700_000 + i * 1000))
        self.write("Season 1/notes.txt", "مرحبا".encode())

    def test_zip_resume_matches_full_download(self):
        self.make_season()
        r, full = self.req("GET", self.zip_url("Season 1"))
        etag = r.getheader("ETag")
        self.assertEqual(r.getheader("Accept-Ranges"), "bytes")
        self.assertEqual(len(full), int(r.getheader("Content-Length")))
        names = zipfile.ZipFile(io.BytesIO(full)).namelist()
        self.assertEqual(len(names), 5)
        self.assertIsNone(zipfile.ZipFile(io.BytesIO(full)).testzip())      # CRCs valid
        for cut in (10, 700_123, 1_400_100, len(full) - 300, len(full) - 1):
            for clear in (False, True):                     # True = server restarted, CRCs forgotten
                if clear:
                    ps.CRC_CACHE.clear()
                r, tail = self.req("GET", self.zip_url("Season 1"),
                                   headers={"Range": f"bytes={cut}-", "If-Range": etag})
                self.assertEqual(r.status, 206)
                self.assertEqual(r.getheader("Content-Range"), f"bytes {cut}-{len(full) - 1}/{len(full)}")
                self.assertEqual(full[:cut] + tail, full, (cut, clear))
        r, mid = self.req("GET", self.zip_url("Season 1"), headers={"Range": "bytes=1000-1999"})
        self.assertEqual(mid, full[1000:2000])

    def test_zip_resume_after_change_sends_whole_zip(self):
        self.make_season()
        r, full = self.req("GET", self.zip_url("Season 1"))
        etag = r.getheader("ETag")
        self.write("Season 1/E05.mkv", b"new episode")
        r, body = self.req("GET", self.zip_url("Season 1"), headers={"Range": "bytes=500-", "If-Range": etag})
        self.assertEqual(r.status, 200)
        self.assertEqual(len(zipfile.ZipFile(io.BytesIO(body)).namelist()), 6)
        r, _ = self.req("GET", self.zip_url("Season 1"), headers={"Range": f"bytes={10**12}-"})
        self.assertEqual(r.status, 416)

    def test_zip_move_waits_for_every_piece(self):
        self.make_season()
        url = self.zip_url("Season 1", move=True)
        r, _ = self.req("HEAD", url)
        total = int(r.getheader("Content-Length"))
        r, a = self.req("GET", url, headers={"Range": f"bytes=0-{total // 2}"})
        self.assertTrue(self.exists("Season 1/E01.mkv"))      # half delivered: nothing deleted
        r, b = self.req("GET", url, headers={"Range": f"bytes={total // 2 + 1}-"})
        self.assertIsNone(zipfile.ZipFile(io.BytesIO(a + b)).testzip())
        self.assertFalse(self.exists("Season 1", settle=True))

    def test_big_zip_layout_past_4gb(self):
        z = ps.ZipStream([("/x/a", "a.mkv", 3 * 2**30, 0, 0o100644), ("/x/b", "b.mkv", 2 * 2**30, 0, 0o100644)])
        self.assertEqual(z.layout[1][0], z.LOCAL_FIXED + 5 + 3 * 2**30 + z.DESC)
        self.assertGreater(z.cd_off, 2**32)

    # ------------------------------------------------------------ move
    def test_move_single_file_deletes_after_full_download(self):
        self.write("Download/movie.mp4", os.urandom(5000))
        r, body = self.req("GET", "/raw/Download/movie.mp4?dl=1&move=1")
        self.assertEqual((r.status, len(body)), (200, 5000))
        self.assertFalse(self.exists("Download/movie.mp4", settle=True))

    def test_move_resumed_in_ranges(self):
        data = os.urandom(6000)
        self.write("big.bin", data)
        r, a = self.req("GET", "/raw/big.bin?dl=1&move=1", headers={"Range": "bytes=0-2999"})
        self.assertEqual(r.status, 206)
        self.assertTrue(self.exists("big.bin"))                      # only half sent so far
        r, b = self.req("GET", "/raw/big.bin?dl=1&move=1", headers={"Range": "bytes=3000-"})
        self.assertEqual(a + b, data)
        self.assertFalse(self.exists("big.bin", settle=True))

    def test_plain_download_and_head_never_delete(self):
        self.write("keep.txt")
        self.req("GET", "/raw/keep.txt?dl=1")
        self.req("HEAD", "/raw/keep.txt?dl=1&move=1")
        self.req("GET", "/raw/keep.txt?move=1")                     # not a download
        self.assertTrue(self.exists("keep.txt"))

    def test_move_skipped_when_file_changed_midway(self):
        p = self.write("changing.txt", b"a" * 2000)
        self.req("GET", "/raw/changing.txt?dl=1&move=1", headers={"Range": "bytes=0-999"})
        with open(p, "ab") as f:
            f.write(b"more")
        self.req("GET", "/raw/changing.txt?dl=1&move=1", headers={"Range": "bytes=1000-"})
        self.assertTrue(self.exists("changing.txt"))

    def test_move_zip_deletes_files_and_empty_folders_only(self):
        self.write("Trip/day1/a.jpg")
        self.write("Trip/day2/b.jpg")
        self.write("Trip/.nomedia", b"")                              # hidden: not in the ZIP, kept
        self.write("Other/c.txt")
        r, body = self.post("/zip", [("p", "Trip"), ("move", "1")])
        self.assertEqual(sorted(zipfile.ZipFile(io.BytesIO(body)).namelist()),
                         ["Trip/day1/a.jpg", "Trip/day2/b.jpg"])
        self.assertFalse(self.exists("Trip/day1", settle=True))
        self.assertFalse(self.exists("Trip/day2", settle=True))
        self.assertTrue(self.exists("Trip/.nomedia"))
        self.assertTrue(self.exists("Other/c.txt"))

    def test_move_whole_share_keeps_the_shared_folder(self):
        self.write("x/1.txt")
        self.post("/zip", [("p", "."), ("move", "1")])
        self.assertFalse(self.exists("x", settle=True))
        self.assertTrue(os.path.isdir(self.root))
        self.assertEqual(os.listdir(self.root), [])

    def test_move_refused_with_no_edit(self):
        ps.CFG.edit = False
        self.write("f.txt")
        self.req("GET", "/raw/f.txt?dl=1&move=1")
        self.post("/zip", [("p", "f.txt"), ("move", "1")])
        self.assertTrue(self.exists("f.txt"))

    # ------------------------------------------------------------ rename
    def test_rename(self):
        self.write("Docs/old name.txt")
        self.write("Docs/taken.txt")
        st, j = self.api("/api/rename", [("p", "Docs/old name.txt"), ("name", "new.txt")])
        self.assertEqual((st, j["path"]), (200, "Docs/new.txt"))
        self.assertTrue(self.exists("Docs/new.txt"))
        st, j = self.api("/api/rename", [("p", "Docs/new.txt"), ("name", "taken.txt")])
        self.assertEqual(st, 409)
        st, _ = self.api("/api/rename", [("p", "Docs/new.txt"), ("name", "../escape.txt")])
        self.assertEqual(st, 200)                                       # slashes are cleaned
        self.assertTrue(self.exists("Docs/escape.txt"))
        self.assertFalse(self.exists("escape.txt"))
        st, _ = self.api("/api/rename", [("p", "Docs"), ("name", "Documents")])
        self.assertTrue(self.exists("Documents/escape.txt"))

    def test_rename_refusals(self):
        self.write("a.txt")
        self.assertEqual(self.api("/api/rename", [("p", ""), ("name", "x")])[0], 400)       # the share itself
        self.assertEqual(self.api("/api/rename", [("p", "../a.txt"), ("name", "x")])[0], 400)
        self.assertEqual(self.api("/api/rename", [("p", "a.txt"), ("name", "  ")])[0], 400)
        ps.CFG.edit = False
        self.assertEqual(self.api("/api/rename", [("p", "a.txt"), ("name", "b.txt")])[0], 403)

    # ------------------------------------------------------------ delete
    def test_delete_files_and_folders(self):
        self.write("a.txt")
        self.write("Folder/sub/b.txt")
        st, j = self.api("/api/delete", [("p", "a.txt"), ("p", "Folder")])
        self.assertEqual((st, j["deleted"]), (200, 2))
        self.assertEqual(os.listdir(self.root), [])

    def test_delete_refusals(self):
        self.write("a.txt")
        self.assertEqual(self.api("/api/delete", [])[0], 400)
        r, _ = self.req("POST", "/api/delete", "p=", FORM)
        self.assertEqual(r.status, 400)
        self.assertEqual(self.api("/api/delete", [("p", "/")])[0], 400)
        self.assertEqual(self.api("/api/delete", [("p", ".")])[0], 400)
        self.assertEqual(self.api("/api/delete", [("p", "../")])[0], 400)
        ps.CFG.read_only = True
        self.assertEqual(self.api("/api/delete", [("p", "a.txt")])[0], 403)
        self.assertTrue(self.exists("a.txt"))

    def test_chosen_items_cannot_delete_the_shared_items_themselves(self):
        a = self.write("Shared/inside.txt")
        cv = self.write("CV.pdf")
        ps.CFG.root, ps.CFG.shares = "", {"Shared": os.path.dirname(a), "CV.pdf": cv}
        self.assertEqual(self.api("/api/delete", [("p", "Shared")])[0], 400)
        self.assertEqual(self.api("/api/delete", [("p", "CV.pdf")])[0], 400)
        self.req("GET", "/raw/CV.pdf?dl=1&move=1")
        self.assertTrue(os.path.exists(cv))
        st, _ = self.api("/api/delete", [("p", "Shared/inside.txt")])
        self.assertEqual(st, 200)
        self.assertFalse(os.path.exists(a))

    def test_page_flags(self):
        r, body = self.req("GET", "/")
        self.assertIn(b'ED=!!"1"', body)
        ps.CFG.edit = False
        r, body = self.req("GET", "/")
        self.assertIn(b'ED=!!""', body)


class DisconnectTest(unittest.TestCase):
    def test_browser_hangups_are_quiet(self):
        import errno
        for e in (OSError(errno.ENOTCONN, "Socket not connected"), ConnectionResetError(),
                  BrokenPipeError(), OSError(errno.ECONNABORTED, "x"), TimeoutError()):
            self.assertTrue(ps.is_disconnect(e), e)
        self.assertFalse(ps.is_disconnect(OSError(errno.ENOENT, "missing")))
        self.assertFalse(ps.is_disconnect(ValueError()))

    def test_server_does_not_print_traceback_for_hangup(self):
        import contextlib
        import errno
        srv = ps.Server(("127.0.0.1", 0), ps.Handler)
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                try:
                    raise OSError(errno.ENOTCONN, "Socket not connected")
                except OSError:
                    srv.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual(err.getvalue(), "")
        finally:
            srv.server_close()


class MoveTrackerTest(unittest.TestCase):
    def test_merge(self):
        m = ps.MoveTracker.merge
        self.assertEqual(m([(5, 10), (0, 5)]), [(0, 10)])
        self.assertEqual(m([(0, 3), (4, 6)]), [(0, 3), (4, 6)])
        self.assertEqual(m([(0, 8), (2, 4)]), [(0, 8)])


if __name__ == "__main__":
    unittest.main()
