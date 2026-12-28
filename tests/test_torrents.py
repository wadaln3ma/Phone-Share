"""Torrent downloader tests, using tests/fake_aria2c.py in place of the real aria2c."""

import http.client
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
import io

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import phone_share as ps  # noqa: E402

FAKE_SCRIPT = os.path.join(HERE, "fake_aria2c.py")
_WRAP_DIR = tempfile.mkdtemp(prefix="fake-aria2-")
FAKE = os.path.join(_WRAP_DIR, "aria2c")
with open(FAKE, "w") as _f:                 # run the fake with this same Python (fast, predictable)
    _f.write(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_SCRIPT}" "$@"\n')
os.chmod(FAKE, 0o755)
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


class TorrentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.root = os.path.join(cls.tmp, "root")
        os.makedirs(os.path.join(cls.root, "Download"))
        with open(os.path.join(cls.root, "Download", "keep.txt"), "w") as f:
            f.write("keep me")
        ps.CFG.root, ps.CFG.pin, ps.CFG.token = cls.root, "1234", "tok123"
        ps.CFG.hidden = ps.CFG.read_only = False
        ps.CACHE = os.path.join(cls.tmp, "cache")
        ps.ARIA2C = FAKE
        ps.TORRENTS = ps.Torrents()
        cls.tdir = os.path.join(cls.root, "Download", "Torrents")
        ps.TORRENTS.setup(cls.tdir)
        ps.TORRENTS.ensure()                # start the engine now, not inside the first request
        cls.httpd = ps.Server(("127.0.0.1", 0), ps.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        ps.TORRENTS.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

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

    def post(self, path, **form):
        r, body = self.req("POST", path, urllib.parse.urlencode(form), FORM)
        return r, json.loads(body)

    def items(self):
        r, body = self.req("GET", "/api/torrents")
        self.assertEqual(r.status, 200)
        return json.loads(body)

    def wait_done(self, name):
        for _ in range(20):
            for it in self.items()["items"]:
                if it["name"] == name and it["state"] == "done":
                    return it
            time.sleep(0.05)
        self.fail(f"{name} never finished")

    def test_needs_login(self):
        r, _ = self.req("GET", "/api/torrents", auth=False)
        self.assertEqual(r.status, 401)
        r, _ = self.req("POST", "/api/torrents/add", "uri=magnet:?xt=x", FORM, auth=False)
        self.assertEqual(r.status, 401)

    def test_api_says_whether_downloads_land_in_files_app(self):
        self.assertIs(self.items()["inFiles"], False)
        ps.TORRENTS.in_files = True
        try:
            self.assertIs(self.items()["inFiles"], True)
        finally:
            ps.TORRENTS.in_files = False

    def test_page_shows_torrent_button(self):
        _, body = self.req("GET", "/")
        self.assertIn(b'TOR=!!"1"', body)

    def test_magnet_folder_download_save_and_delete(self):
        r, j = self.post("/api/torrents/add", uri="magnet:?xt=urn:btih:abc&dn=Movie-folder")
        self.assertEqual((r.status, j["added"]), (200, 1))
        it = self.wait_done("Movie-folder")
        self.assertTrue(it["dir"])
        self.assertEqual(it["rel"], "Download/Torrents/Movie-folder")
        names = [i["name"] for i in self.items()["items"]]
        self.assertNotIn("Getting torrent info…", names)          # metadata step is hidden

        # "Save to iPhone" for a folder = ZIP download
        r, body = self.req("POST", "/zip", "p=" + urllib.parse.quote(it["rel"]), FORM)
        self.assertEqual(r.status, 200)
        self.assertEqual(sorted(zipfile.ZipFile(io.BytesIO(body)).namelist()),
                         ["Movie-folder/a.txt", "Movie-folder/b.txt"])

        r, _ = self.post("/api/torrents/act", id=it["id"], act="delete")
        self.assertEqual(r.status, 200)
        self.assertFalse(os.path.exists(os.path.join(self.tdir, "Movie-folder")))
        self.assertNotIn(it["id"], [i["id"] for i in self.items()["items"]])
        self.assertTrue(os.path.exists(os.path.join(self.root, "Download", "keep.txt")))

    def test_url_single_file_and_clear_keeps_file(self):
        self.post("/api/torrents/add", uri="https://example.com/files/linux.iso")
        it = self.wait_done("linux.iso")
        self.assertFalse(it["dir"])
        r, body = self.req("GET", "/raw/" + urllib.parse.quote(it["rel"]) + "?dl=1")
        self.assertEqual(r.status, 200)
        self.assertIn("attachment", r.getheader("Content-Disposition"))
        self.assertEqual(body, (b"linux.iso" * 100)[:1000])
        self.post("/api/torrents/act", id=it["id"], act="clear")
        self.assertTrue(os.path.exists(os.path.join(self.tdir, "linux.iso")))

    def test_torrent_file_upload(self):
        r, body = self.req("POST", "/api/torrents/file", b"d8:announce3:urle")
        self.assertEqual(r.status, 200, body)
        self.wait_done("from-file")
        r, body = self.req("POST", "/api/torrents/file", b"<html>not a torrent")
        self.assertEqual(r.status, 400)

    def test_pause_resume(self):
        _, j = self.post("/api/torrents/add", uri="magnet:?xt=urn:btih:zz&dn=Paused")
        gid = next(i["id"] for i in ps.TORRENTS.list() if i["name"] == "Paused")
        self.post("/api/torrents/act", id=gid, act="pause")
        st = next(i for i in self.items()["items"] if i["id"] == gid)
        self.assertEqual(st["state"], "paused")
        self.post("/api/torrents/act", id=gid, act="resume")
        self.wait_done("Paused")

    def test_works_when_sharing_chosen_items(self):
        other = os.path.join(self.tmp, "Other")
        os.makedirs(other, exist_ok=True)
        old = ps.CFG.root, ps.CFG.shares
        ps.CFG.root, ps.CFG.shares = "", {"Other": other, "Torrents": self.tdir}
        try:
            self.post("/api/torrents/add", uri="https://example.com/chosen.bin")
            it = self.wait_done("chosen.bin")
            self.assertEqual(it["rel"], "Torrents/chosen.bin")
            r, _ = self.req("GET", "/raw/Torrents/chosen.bin?dl=1")
            self.assertEqual(r.status, 200)
            self.assertEqual(self.items()["folder"], "Torrents")
            ps.CFG.shares = {"Other": other}                     # torrent folder not shared
            it = next(i for i in self.items()["items"] if i["name"] == "chosen.bin")
            self.assertIsNone(it["rel"])                        # so no "Save to iPhone"
        finally:
            ps.CFG.root, ps.CFG.shares = old

    def test_rejects_bad_input(self):
        r, j = self.post("/api/torrents/add", uri="file:///etc/passwd")
        self.assertEqual(r.status, 400)
        self.assertIn("magnet", j["error"])
        r, j = self.post("/api/torrents/act", id="../../x", act="delete")
        self.assertEqual(r.status, 400)

    def test_delete_never_leaves_torrent_folder(self):
        os.makedirs(self.tdir, exist_ok=True)
        ps.TORRENTS.delete_files(os.path.join(self.root, "Download", "keep.txt"))
        ps.TORRENTS.delete_files(self.tdir)
        ps.TORRENTS.delete_files(os.path.join(self.tdir, "..", "keep.txt"))
        self.assertTrue(os.path.exists(os.path.join(self.root, "Download", "keep.txt")))
        self.assertTrue(os.path.isdir(self.tdir))


class CliTest(unittest.TestCase):
    def test_torrent_folder_added_when_sharing_chosen_items(self):
        import unittest.mock as m
        tmp = tempfile.mkdtemp()
        saved = {k: getattr(ps.CFG, k) for k in ("root", "shares", "exclude", "pin", "token", "hidden", "read_only")}
        old = ps.ARIA2C, ps.TORRENTS
        try:
            ps.ARIA2C, ps.TORRENTS = FAKE, ps.Torrents()
            a, b, tdir = (os.path.join(tmp, n) for n in ("a", "b", "tor"))
            os.makedirs(a)
            os.makedirs(b)
            with m.patch.object(ps, "Server", side_effect=OSError(98, "busy")):
                with self.assertRaises(SystemExit):
                    ps.main([a, b, "--torrent-dir", tdir, "--no-wakelock"])
            self.assertEqual(ps.CFG.shares, {"a": a, "b": b, "Torrents": tdir})
        finally:
            ps.ARIA2C, ps.TORRENTS = old
            for k, v in saved.items():
                setattr(ps.CFG, k, v)
            shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipUnless(shutil.which("aria2c"), "real aria2c not installed")
class RealAria2Test(unittest.TestCase):
    """Checks our aria2c options and RPC calls against the real program (runs on CI)."""

    def test_start_add_pause_delete(self):
        tmp = tempfile.mkdtemp()
        old_cache, old_bin, old_root = ps.CACHE, ps.ARIA2C, ps.CFG.root
        ps.CACHE, ps.ARIA2C, ps.CFG.root = os.path.join(tmp, "cache"), shutil.which("aria2c"), tmp
        t = ps.Torrents()
        try:
            t.setup(os.path.join(tmp, "Torrents"))
            self.assertEqual(t.list(), [])                    # starts aria2 with our options
            t.add_uris("magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Test%20Name")
            items = t.list()
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["name"], "Test Name")
            self.assertIn(items[0]["state"], ("meta", "downloading", "waiting"))
            t.act(items[0]["id"], "pause")
            self.assertEqual(t.list()[0]["state"], "paused")
            t.act(items[0]["id"], "delete")
            self.assertEqual(t.list(), [])
        finally:
            t.stop()
            ps.CACHE, ps.ARIA2C, ps.CFG.root = old_cache, old_bin, old_root
            shutil.rmtree(tmp, ignore_errors=True)


class IshTest(unittest.TestCase):
    def test_files_app_folders_are_detected(self):
        tmp = tempfile.mkdtemp()
        dl = os.path.join(tmp, "dl")
        os.makedirs(os.path.join(dl, "Torrents"))
        table = os.path.join(tmp, "mounts")
        with open(table, "w") as f:
            f.write("proc /proc proc rw 0 0\n"
                    "/private/var/mobile/Containers/Shared/AppGroup/X/roots/default/data / fake rw 0 0\n"
                    f"/private/var/mobile/Library/Mobile\\040Documents {dl} ios rw 0 0\n")
        real = ps.ios_mounts
        ps.ios_mounts = lambda table=table: real(table)
        try:
            self.assertEqual(real(table), [dl])
            self.assertTrue(ps.in_files_app(os.path.join(dl, "Torrents")))
            self.assertTrue(ps.in_files_app(dl))
            self.assertFalse(ps.in_files_app(tmp))
            self.assertFalse(ps.in_files_app(dl + "x"))
        finally:
            ps.ios_mounts = real
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(real("/nonexistent/mounts"), [])

    def test_install_hints(self):
        old = ps.ISH
        try:
            ps.ISH = True
            self.assertEqual(ps.install_hint("python-pillow", "py3-pillow"), "apk add py3-pillow")
            ps.ISH = False
            self.assertEqual(ps.install_hint("python-pillow", "py3-pillow"), "pkg install python-pillow")
        finally:
            ps.ISH = old


class TorrentsOffTest(unittest.TestCase):
    def test_disabled_without_aria2(self):
        t = ps.Torrents()
        old = ps.ARIA2C
        ps.ARIA2C = None
        try:
            t.setup("/tmp/x")
            self.assertFalse(t.enabled)
            with self.assertRaises(ps.TorrentError):
                t.list()
        finally:
            ps.ARIA2C = old


if __name__ == "__main__":
    unittest.main()
