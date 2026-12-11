"""End-to-end tests: start the real server on a free port and talk HTTP to it."""

import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import phone_share as ps  # noqa: E402

PIN = "4321"


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.root = os.path.join(cls.tmp, "root")
        os.makedirs(os.path.join(cls.root, "DCIM", "Camera"))
        os.makedirs(os.path.join(cls.root, "Docs", "عربي"))
        os.makedirs(os.path.join(cls.root, "Uploads"))
        cls.video = os.urandom(300_000)
        cls.write("DCIM/Camera/VID_20241203_142233.mp4", cls.video)
        cls.write("DCIM/Camera/IMG_20240115_080000.jpg", b"\xff\xd8fakejpeg")
        cls.write("Docs/a.txt", b"hello")
        cls.write("Docs/page.html", b"<script>alert(1)</script>")
        cls.write("Docs/عربي/ملف.txt", "سلام".encode())
        cls.write(".secret", b"hidden")

        ps.CFG.root, ps.CFG.pin, ps.CFG.token = cls.root, PIN, "tok123"
        ps.CFG.shares, ps.CFG.exclude = {}, []
        ps.CFG.hidden = ps.CFG.read_only = False
        ps.THUMB_DIR = os.path.join(cls.tmp, "thumbs")
        ps.REMUX_DIR = os.path.join(cls.tmp, "remux")
        cls.httpd = ps.Server(("127.0.0.1", 0), ps.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def write(cls, rel, data):
        with open(os.path.join(cls.root, rel), "wb") as f:
            f.write(data)

    def req(self, method, path, body=None, headers=None, auth=True):
        h = dict(headers or {})
        if auth:
            h["Cookie"] = "share_tok=tok123"
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def q(self, rel):
        return urllib.parse.quote(rel)

    # ------------------------------------------------------------------ auth
    def test_requires_pin(self):
        r, _ = self.req("GET", "/api/list?p=", auth=False)
        self.assertEqual(r.status, 401)
        r, body = self.req("GET", "/", auth=False)
        self.assertIn(b"Enter the PIN", body)

    def test_login_and_lockout(self):
        ps.FAILS.clear()
        r, _ = self.req("POST", "/login", "pin=" + PIN, {"Content-Type": "application/x-www-form-urlencoded"}, auth=False)
        self.assertEqual(r.status, 303)
        self.assertIn("share_tok=tok123", r.getheader("Set-Cookie"))
        for _ in range(5):
            self.req("POST", "/login", "pin=0000", auth=False)
        _, body = self.req("POST", "/login", "pin=" + PIN, auth=False)
        self.assertIn(b"Too many tries", body)
        ps.FAILS.clear()

    def test_token_query(self):
        r, _ = self.req("GET", "/raw/Docs/a.txt?k=tok123", auth=False)
        self.assertEqual(r.status, 200)

    def test_public_icon_and_manifest(self):
        r, body = self.req("GET", "/apple-touch-icon.png", auth=False)
        self.assertEqual(r.status, 200)
        self.assertTrue(body.startswith(b"\x89PNG"))
        r, body = self.req("GET", "/manifest.webmanifest", auth=False)
        self.assertEqual(json.loads(body)["display"], "standalone")

    # ------------------------------------------------------------------ browsing
    def test_list_hides_dotfiles(self):
        _, body = self.req("GET", "/api/list?p=")
        names = [i["n"] for i in json.loads(body)["items"]]
        self.assertIn("DCIM", names)
        self.assertNotIn(".secret", names)

    def test_unicode_folder(self):
        r, body = self.req("GET", "/api/list?p=" + self.q("Docs/عربي"))
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(body)["items"][0]["n"], "ملف.txt")

    def test_traversal_blocked(self):
        for p in ("/raw/../../etc/passwd", "/raw/%2e%2e/%2e%2e/etc/passwd", "/api/list?p=../.."):
            r, _ = self.req("GET", p)
            self.assertEqual(r.status, 404, p)

    def test_html_served_as_text(self):
        r, _ = self.req("GET", "/raw/Docs/page.html")
        self.assertTrue(r.getheader("Content-Type").startswith("text/plain"))

    def test_media_timeline_dates_from_names(self):
        _, body = self.req("GET", "/api/media?p=DCIM")
        items = json.loads(body)["items"]
        self.assertEqual([i["n"] for i in items], ["VID_20241203_142233.mp4", "IMG_20240115_080000.jpg"])
        self.assertEqual(time.localtime(items[0]["m"])[:6], (2024, 12, 3, 14, 22, 33))

    # ------------------------------------------------------------------ downloads
    def test_range_and_resume(self):
        path = "/raw/DCIM/Camera/VID_20241203_142233.mp4"
        r, _ = self.req("HEAD", path)
        etag = r.getheader("ETag")
        self.assertEqual(int(r.getheader("Content-Length")), len(self.video))
        r, body = self.req("GET", path + "?dl=1", headers={"Range": "bytes=1000-", "If-Range": etag})
        self.assertEqual(r.status, 206)
        self.assertEqual(body, self.video[1000:])
        r, body = self.req("GET", path, headers={"Range": "bytes=1000-", "If-Range": '"stale"'})
        self.assertEqual(r.status, 200)
        r, body = self.req("GET", path, headers={"Range": "bytes=-10"})
        self.assertEqual(body, self.video[-10:])
        r, _ = self.req("GET", path, headers={"Range": "bytes=999999999-"})
        self.assertEqual(r.status, 416)

    def test_zip_selection(self):
        form = "p=" + self.q("Docs/a.txt") + "&p=DCIM"
        r, body = self.req("POST", "/zip", form, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(int(r.getheader("Content-Length")), len(body))
        z = zipfile.ZipFile(io.BytesIO(body))
        self.assertIsNone(z.testzip())
        self.assertEqual(sorted(z.namelist()), ["DCIM/Camera/IMG_20240115_080000.jpg",
                                                 "DCIM/Camera/VID_20241203_142233.mp4", "Docs/a.txt"])
        self.assertEqual(z.read("DCIM/Camera/VID_20241203_142233.mp4"), self.video)

    def test_zip_whole_share_unicode(self):
        r, body = self.req("GET", "/zip?p=.")
        z = zipfile.ZipFile(io.BytesIO(body))
        self.assertIn("Docs/عربي/ملف.txt", z.namelist())
        self.assertNotIn(".secret", z.namelist())

    # ------------------------------------------------------------------ uploads
    def upload(self, name, data, folder="Uploads", mtime=None):
        h = {"X-Filename": urllib.parse.quote(name), "Content-Type": "application/octet-stream"}
        if mtime:
            h["X-Mtime"] = str(int(mtime * 1000))
        return self.req("POST", "/upload?dir=" + self.q(folder), data, h)

    def test_upload_and_dedupe(self):
        data = os.urandom(2_500_000)
        r, body = self.upload("IMG_0001.HEIC", data, mtime=1700000000)
        self.assertEqual(r.status, 200, body)
        r, body = self.upload("IMG_0001.HEIC", b"second")
        self.assertEqual(json.loads(body)["name"], "IMG_0001 (1).HEIC")
        p = os.path.join(self.root, "Uploads", "IMG_0001.HEIC")
        with open(p, "rb") as f:
            self.assertEqual(f.read(), data)
        self.assertEqual(int(os.path.getmtime(p)), 1700000000)
        self.assertFalse([f for f in os.listdir(os.path.dirname(p)) if f.endswith(".part")])

    def test_upload_sanitizes_names(self):
        r, body = self.upload("../../evil:name?.txt", b"x")
        self.assertEqual(json.loads(body)["name"], "evil_name_.txt")
        self.assertTrue(os.path.exists(os.path.join(self.root, "Uploads", "evil_name_.txt")))

    def test_upload_read_only(self):
        ps.CFG.read_only = True
        try:
            r, _ = self.upload("x.txt", b"x")
            self.assertEqual(r.status, 403)
        finally:
            ps.CFG.read_only = False

    # ------------------------------------------------------------------ zip64 math
    def test_zip_size_prediction(self):
        entries = [(os.path.join(self.root, "Docs/a.txt"), "a.txt", 5, time.time(), 0o100644)] * 1
        z = ps.ZipStream(entries)
        buf = io.BytesIO()
        z.write_to(buf.write)
        self.assertEqual(len(buf.getvalue()), z.total_size())

    # ------------------------------------------------------------------ MKV remux (needs ffmpeg)
    @unittest.skipUnless(ps.FFMPEG and ps.FFPROBE, "ffmpeg not installed")
    def test_remux_mkv(self):
        os.makedirs(os.path.join(self.root, "Movies"), exist_ok=True)
        mkv = os.path.join(self.root, "Movies", "clip.mkv")
        subprocess.run([ps.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25",
                        "-f", "lavfi", "-i", "sine=frequency=440", "-t", "2", "-c:v", "libx264",
                        "-pix_fmt", "yuv420p", "-c:a", "libopus", "-y", mkv], check=True)
        for _ in range(60):
            _, body = self.req("GET", "/api/remux?p=Movies/clip.mkv")
            st = json.loads(body)
            if st["state"] != "running":
                break
            time.sleep(0.5)
        self.assertEqual(st["state"], "done", st)
        r, body = self.req("GET", "/remuxed/Movies/clip.mkv", headers={"Range": "bytes=0-1"})
        self.assertEqual(r.status, 206)
        self.assertEqual(r.getheader("Content-Type"), "video/mp4")


class SelectedItemsTest(unittest.TestCase):
    """phone-share <folder> <file> ...: only the chosen items are reachable."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        storage = os.path.join(cls.tmp, "storage")
        for d in ("DCIM/Camera", "Private", "Download"):
            os.makedirs(os.path.join(storage, d))
        for rel, data in {"DCIM/Camera/IMG_20250101_100000.jpg": b"\xff\xd8a",
                          "DCIM/Camera/app.apk": b"apk",
                          "Private/secret.txt": b"no",
                          "Download/CV.pdf": b"%PDF-cv",
                          "Download/other.pdf": b"%PDF-x"}.items():
            with open(os.path.join(storage, rel), "wb") as f:
                f.write(data)
        cls.storage = storage
        ps.CFG.root, ps.CFG.pin, ps.CFG.token = "", None, "t"
        ps.CFG.hidden = ps.CFG.read_only = False
        ps.CFG.exclude = ["*.apk"]
        ps.CFG.shares = {"DCIM": os.path.join(storage, "DCIM"), "CV.pdf": os.path.join(storage, "Download", "CV.pdf")}
        ps.THUMB_DIR = os.path.join(cls.tmp, "thumbs")
        cls.httpd = ps.Server(("127.0.0.1", 0), ps.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        ps.CFG.shares, ps.CFG.exclude = {}, []
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def get(self, path, method="GET", body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def test_top_level_lists_only_chosen_items(self):
        _, body = self.get("/api/list?p=")
        d = json.loads(body)
        self.assertEqual(sorted(i["n"] for i in d["items"]), ["CV.pdf", "DCIM"])
        self.assertEqual(d["up"], 0)

    def test_chosen_items_work(self):
        r, body = self.get("/raw/CV.pdf")
        self.assertEqual(body, b"%PDF-cv")
        r, body = self.get("/api/list?p=DCIM/Camera")
        self.assertEqual([i["n"] for i in json.loads(body)["items"]], ["IMG_20250101_100000.jpg"])

    def test_everything_else_is_unreachable(self):
        for p in ("/raw/Private/secret.txt", "/raw/Download/other.pdf", "/raw/DCIM/../Private/secret.txt",
                  "/raw/CV.pdf/x", "/raw/DCIM/Camera/app.apk", "/api/list?p=Private", "/api/list?p=..",
                  "/thumb/DCIM/Camera/app.apk"):
            r, _ = self.get(p)
            self.assertEqual(r.status, 404, p)

    def test_zip_everything_contains_only_chosen_items(self):
        _, body = self.get("/zip?p=.")
        names = sorted(n for n in zipfile.ZipFile(io.BytesIO(body)).namelist() if n != "DCIM/new.txt")
        self.assertEqual(names, ["CV.pdf", "DCIM/Camera/IMG_20250101_100000.jpg"])

    def test_media_timeline_across_items(self):
        _, body = self.get("/api/media?p=")
        self.assertEqual([i["r"] for i in json.loads(body)["items"]], ["DCIM/Camera/IMG_20250101_100000.jpg"])

    def test_upload_into_chosen_folder_only(self):
        h = {"X-Filename": "new.txt"}
        r, _ = self.get("/upload?dir=", "POST", b"x", h)
        self.assertEqual(r.status, 400)
        r, _ = self.get("/upload?dir=DCIM", "POST", b"x", h)
        self.assertEqual(r.status, 200)
        self.assertTrue(os.path.exists(os.path.join(self.storage, "DCIM", "new.txt")))

    def test_cli_builds_shares(self):
        a = os.path.join(self.storage, "Download", "CV.pdf")
        b = os.path.join(self.tmp, "other", "CV.pdf")
        os.makedirs(os.path.dirname(b))
        open(b, "w").close()
        saved = {k: getattr(ps.CFG, k) for k in ("root", "shares", "exclude", "pin", "token", "hidden", "read_only")}
        try:
            import unittest.mock as m
            with m.patch.object(ps, "Server", side_effect=OSError(98, "busy")):
                with self.assertRaises(SystemExit):
                    ps.main([a, b, "--no-wakelock", "--no-torrents"])
            self.assertEqual(list(ps.CFG.shares), ["CV.pdf", "CV.pdf (2)"])
        finally:
            for k, v in saved.items():
                setattr(ps.CFG, k, v)


if __name__ == "__main__":
    unittest.main(verbosity=2)
