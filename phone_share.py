#!/usr/bin/env python3
"""
Phone Share - share your phone's files over Wi-Fi with a fast, good-looking web UI.

One Python file, standard library only. Built for Termux on Android, works on any
computer too. Open the address it prints in any browser on the same network
(designed around iPhone Safari - nothing to install on the other device).

  * browse in a grid (thumbnails), list or a Photos timeline grouped by month
  * preview photos, stream videos & music with seeking, read text and PDFs
  * play MKV/TS/FLV in Safari: converted on the fly with ffmpeg (no re-encoding)
  * download files (resumable) or any selection as one ZIP with real progress (>4 GB OK)
  * upload from the other device back to the phone
  * download torrents on the phone from the iPhone, then save them to the iPhone
  * PIN protection, QR-code login, Add-to-Home-Screen app, live transfer speed in terminal

Optional extras, auto-detected (Termux):
  pkg install python-pillow   fast photo thumbnails
  pkg install ffmpeg          video thumbnails + MKV playback in Safari
  pkg install libqrencode     QR code in the terminal
  pkg install aria2           torrent downloads, controlled from the iPhone

  https://github.com/wadaln3ma/Phone-Share  -  MIT License
"""

import argparse
import base64
import errno
import fnmatch
import hashlib
import json
import mimetypes
import os
import posixpath
import re
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime
from email.utils import formatdate
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

__version__ = "1.4.1"

try:
    from PIL import Image, ImageOps  # optional
    HAVE_PIL = True
except Exception:
    HAVE_PIL = False

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
CHUNK = 1024 * 1024
CACHE = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "phone-share")
THUMB_DIR = os.path.join(CACHE, "thumbs")
REMUX_DIR = os.path.join(CACHE, "remux")
REMUX_KEEP = 3                               # converted videos kept in cache
THUMB_SEM = threading.BoundedSemaphore(2)    # don't cook the phone
MEDIA_SCAN_LIMIT = 50000


class CFG:
    root = ""         # single shared folder ...
    shares = {}       # ... or several chosen folders/files: {name shown in the browser: path}
    exclude = []      # name patterns hidden everywhere (--exclude)
    pin = None
    token = ""
    hidden = False
    read_only = False
    edit = True       # rename / delete / move from the web app (off with --read-only or --no-edit)


# =========================================================================== file types

KINDS = {
    "image": {"jpg", "jpeg", "png", "gif", "webp", "heic", "heif", "bmp", "avif", "tif", "tiff", "dng"},
    "video": {"mp4", "m4v", "mov", "3gp", "mkv", "avi", "webm", "m2ts", "mts", "wmv", "flv", "mpg", "mpeg"},
    "audio": {"mp3", "m4a", "aac", "wav", "flac", "ogg", "opus", "amr", "wma"},
    "pdf": {"pdf"},
    "text": {"txt", "md", "csv", "tsv", "json", "xml", "log", "py", "js", "ts", "html", "htm",
             "css", "ini", "cfg", "conf", "yaml", "yml", "sh", "srt", "vtt", "kml", "geojson",
             "sql", "java", "kt", "c", "cpp", "h", "cs", "go", "rs", "toml", "gpx"},
    "archive": {"zip", "rar", "7z", "tar", "gz", "tgz", "bz2", "xz", "apk"},
}
WEB_OK = {  # what iPhone Safari can show / play natively
    "image": {"jpg", "jpeg", "png", "gif", "webp", "heic", "heif", "bmp", "avif", "tif", "tiff"},
    "video": {"mp4", "m4v", "mov", "3gp"},
    "audio": {"mp3", "m4a", "aac", "wav", "flac"},
}
REMUXABLE = {"mkv", "m2ts", "mts", "flv", "avi", "webm", "mpg", "mpeg", "wmv"}
SAFARI_VCODECS = {"h264", "hevc"}
SAFARI_ACODECS = {"aac", "mp3", "alac", "ac3", "eac3"}
MIME = {
    "mp4": "video/mp4", "m4v": "video/x-m4v", "mov": "video/quicktime", "3gp": "video/3gpp",
    "mkv": "video/x-matroska", "webm": "video/webm", "avi": "video/x-msvideo",
    "heic": "image/heic", "heif": "image/heif", "webp": "image/webp", "avif": "image/avif",
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
    "mp3": "audio/mpeg", "m4a": "audio/mp4", "aac": "audio/aac", "wav": "audio/wav",
    "flac": "audio/flac", "ogg": "audio/ogg", "opus": "audio/ogg", "pdf": "application/pdf",
    "zip": "application/zip", "apk": "application/vnd.android.package-archive",
}
DATE_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])"
                     r"(?:[-_ T]?([01]\d|2[0-3])[-_.:]?([0-5]\d)[-_.:]?([0-5]\d))?(?!\d)")


def kind_of(name):
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    for k, exts in KINDS.items():
        if ext in exts:
            return k, ext
    return "other", ext


def web_ok(kind, ext):
    if kind in ("pdf", "text"):
        return True
    return ext in WEB_OK.get(kind, ())


def has_thumb(kind, ext):
    if kind == "image":
        return HAVE_PIL or ext in WEB_OK["image"]
    if kind == "video":
        return bool(FFMPEG)
    return False


def content_type(path, kind, ext):
    if kind == "text":  # never let a shared .html/.js run inside the page
        return "text/plain; charset=utf-8"
    return MIME.get(ext) or mimetypes.guess_type(path)[0] or "application/octet-stream"


def taken_time(name, mtime):
    """Date from names like IMG_20241203_142233.jpg / PXL_20241203... / 2024-12-03 14.22.33.png"""
    m = DATE_RE.search(name)
    if m:
        try:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            hh, mm, ss = (int(m.group(i) or 0) for i in (4, 5, 6))
            return int(datetime(y, mo, d, hh, mm, ss).timestamp())
        except (ValueError, OverflowError, OSError):
            pass
    return int(mtime)


# =========================================================================== helpers

def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def human(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


VROOT = "\x00virtual-root"   # the top level when several items are shared


def is_hidden(name):
    """Dot files (unless --hidden) and anything matching an --exclude pattern."""
    if not CFG.hidden and name.startswith("."):
        return True
    low = name.lower()
    return any(fnmatch.fnmatchcase(low, pat.lower()) for pat in CFG.exclude)


def safe_path(rel, allow_root=False):
    """Map a URL path to a real path inside what is shared. None = not allowed.

    With several shared items the top level is virtual: VROOT is returned for it
    (only when allow_root=True), and the first path part picks the shared item."""
    parts = [p for p in (rel or "").replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." or is_hidden(p) for p in parts):
        return None
    if not CFG.shares:
        return os.path.join(CFG.root, *parts) if parts else CFG.root
    if not parts:
        return VROOT if allow_root else None
    base = CFG.shares.get(parts[0])
    if base is None or (len(parts) > 1 and not os.path.isdir(base)):
        return None
    return os.path.join(base, *parts[1:])


def rel_of(full):
    """Inverse of safe_path: real path -> path as shown in the browser."""
    if not CFG.shares:
        r = os.path.relpath(full, CFG.root)
        return "" if r == "." else r.replace(os.sep, "/")
    best = None
    for name, base in CFG.shares.items():
        if (full == base or full.startswith(base.rstrip(os.sep) + os.sep)) and (best is None or len(base) > len(best[1])):
            best = (name, base)
    if best is None:
        return ""
    r = os.path.relpath(full, best[1])
    return best[0] if r == "." else best[0] + "/" + r.replace(os.sep, "/")


def share_rel(full):
    """Browser path for a real path, or None if it isn't reachable through what is shared."""
    full = os.path.normpath(full)
    r = rel_of(full)
    if CFG.shares and not r:
        return None
    p = safe_path(r)
    return r if p and os.path.normpath(p) == full else None


def all_shared():
    """Top-level real paths being shared."""
    return list(CFG.shares.values()) if CFG.shares else [CFG.root]


def disposition(kind, name):
    return f"{kind}; filename*=UTF-8''" + urllib.parse.quote(name)


BAD_CHARS = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')


def clean_filename(name):
    name = os.path.basename((name or "").replace("\\", "/"))
    name = BAD_CHARS.sub("_", name).strip().strip(".")
    if not name:
        name = "upload"
    while len(name.encode("utf-8")) > 200:          # Android filename limit is 255 bytes
        stem, ext = os.path.splitext(name)
        name = stem[:-1] + ext
    return name


def can_modify(full):
    """True for a real file/folder inside what is shared, but never the shared folder(s) themselves."""
    if not full or full == VROOT or not os.path.lexists(full):
        return False
    full = os.path.normpath(full)
    return full not in {os.path.normpath(p) for p in all_shared()}


def remove_path(full):
    if os.path.isdir(full) and not os.path.islink(full):
        shutil.rmtree(full)
    else:
        os.remove(full)


def download_name(raw, ext):
    """Name chosen on the iPhone for a download; keeps the expected extension."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    name = clean_filename(raw)
    if ext and not name.lower().endswith(ext.lower()):
        name += ext
    return name


class MoveTracker:
    """For "move" downloads: delete the file once every byte of it has been sent.

    Safari may fetch a file in several range requests (resume after a drop), so we
    collect the byte ranges actually delivered and delete when they cover the file,
    as long as the file hasn't changed meanwhile."""

    def __init__(self):
        self.lock = threading.Lock()
        self.files = {}

    def sent(self, full, st, start, stop):
        sig = (st.st_size, st.st_mtime_ns)
        with self.lock:
            rec = self.files.get(full)
            if not rec or rec["sig"] != sig:
                rec = self.files[full] = {"sig": sig, "r": []}
            if stop > start:
                rec["r"] = self.merge(rec["r"] + [(start, stop)])
            done = sig[0] == 0 or rec["r"] == [(0, sig[0])]
            if done:
                del self.files[full]
        if done:
            try:
                now = os.stat(full)
                if (now.st_size, now.st_mtime_ns) == sig and can_modify(full):
                    os.remove(full)
                    return True
            except OSError:
                pass
        return False

    @staticmethod
    def merge(ranges):
        out = []
        for a, b in sorted(ranges):
            if out and a <= out[-1][1]:
                out[-1] = (out[-1][0], max(out[-1][1], b))
            else:
                out.append((a, b))
        return out


MOVES = MoveTracker()


class RangeCoverage:
    """Which byte ranges of a ZIP were delivered, across resumed requests."""

    def __init__(self):
        self.lock = threading.Lock()
        self.seen = {}

    def covered(self, key, total, a, b):
        with self.lock:
            r = MoveTracker.merge(self.seen.get(key, []) + ([(a, b)] if b > a else []))
            if r == [(0, total)]:
                self.seen.pop(key, None)
                return True
            self.seen[key] = r
            return False


ZIP_MOVES = RangeCoverage()


def unique_path(folder, name):
    path = os.path.join(folder, name)
    stem, ext = os.path.splitext(name)
    n = 1
    while os.path.exists(path):
        path = os.path.join(folder, f"{stem} ({n}){ext}")
        n += 1
    return path


# =========================================================================== terminal output & live transfer stats

OUT_LOCK = threading.Lock()
TTY = sys.stderr.isatty()


def emit(line):
    with OUT_LOCK:
        if TTY:
            sys.stderr.write("\r\033[K")
        sys.stderr.write(line + "\n")
        sys.stderr.flush()


class Transfers:
    """Tracks running downloads/uploads for the live status line and session totals."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = {}
        self.seq = 0
        self.sent = self.received = 0
        self.files_out = self.files_in = 0

    def start(self, name, total, up=False):
        with self.lock:
            self.seq += 1
            now = time.time()
            self.active[self.seq] = {"name": name, "total": total, "done": 0, "up": up,
                                     "t": now, "last_t": now, "last_done": 0, "speed": 0.0}
            return self.seq

    def add(self, tid, n):
        with self.lock:
            a = self.active.get(tid)
            if a:
                a["done"] += n
                if a["up"]:
                    self.received += n
                else:
                    self.sent += n

    def end(self, tid, ok):
        with self.lock:
            a = self.active.pop(tid, None)
            if a and ok:
                if a["up"]:
                    self.files_in += 1
                else:
                    self.files_out += 1
            return a

    def status_line(self):
        with self.lock:
            now = time.time()
            parts = []
            for a in self.active.values():
                dt = now - a["last_t"]
                if dt >= 0.8:
                    inst = (a["done"] - a["last_done"]) / dt
                    a["speed"] = inst if a["speed"] == 0 else a["speed"] * 0.5 + inst * 0.5
                    a["last_t"], a["last_done"] = now, a["done"]
                name = a["name"] if len(a["name"]) <= 22 else a["name"][:10] + "…" + a["name"][-11:]
                pct = f"{a['done'] * 100 // a['total']:>3}%" if a["total"] else human(a["done"])
                parts.append(f"{'↑' if a['up'] else '↓'} {name} {pct} {human(a['speed'])}/s")
            return "  " + "   ".join(parts) if parts else ""


TRANSFERS = Transfers()


def status_loop():
    shown = False
    while True:
        time.sleep(1)
        line = TRANSFERS.status_line()
        with OUT_LOCK:
            if line:
                width = shutil.get_terminal_size((80, 20)).columns
                sys.stderr.write("\r\033[K" + line[: width - 1])
                sys.stderr.flush()
                shown = True
            elif shown:
                sys.stderr.write("\r\033[K")
                sys.stderr.flush()
                shown = False


# =========================================================================== PIN lockout

FAILS = {}
FAIL_LOCK = threading.Lock()


def check_pin(ip, pin):
    """'ok', 'bad' or 'locked'. 5 wrong tries -> 60 s lockout per device."""
    with FAIL_LOCK:
        n, until = FAILS.get(ip, (0, 0))
        if until > time.time():
            return "locked"
        if CFG.pin and secrets.compare_digest(pin or "", CFG.pin):
            FAILS.pop(ip, None)
            return "ok"
        n += 1
        FAILS[ip] = (0, time.time() + 60) if n >= 5 else (n, 0)
        return "locked" if n >= 5 else "bad"


# =========================================================================== thumbnails

def file_key(full):
    st = os.stat(full)
    return hashlib.sha1(f"{full}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()


def build_thumb(full, kind):
    try:
        key = file_key(full)
    except OSError:
        return None
    out = os.path.join(THUMB_DIR, key[:2], key + ".jpg")
    if os.path.exists(out):
        return out
    with THUMB_SEM:
        if os.path.exists(out):
            return out
        os.makedirs(os.path.dirname(out), exist_ok=True)
        tmp = f"{out}.{threading.get_ident()}.tmp"
        try:
            if kind == "image" and HAVE_PIL:
                with Image.open(full) as src:
                    src.draft("RGB", (720, 720))          # fast JPEG downscale
                    im = ImageOps.exif_transpose(src) or src
                    im.thumbnail((360, 360))
                    im.convert("RGB").save(tmp, "JPEG", quality=78)
            elif kind == "video" and FFMPEG:
                for ss in ("1", "0"):
                    subprocess.run(
                        [FFMPEG, "-v", "error", "-ss", ss, "-i", full, "-frames:v", "1",
                         "-vf", "scale=360:-2", "-f", "mjpeg", "-y", tmp],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=40)
                    if os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                        break
            if os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                os.replace(tmp, out)
                return out
        except Exception:
            pass
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    return None


# =========================================================================== MKV -> MP4 for Safari (remux, no re-encode)

REMUX_JOBS = {}
REMUX_LOCK = threading.Lock()


def probe(full):
    r = subprocess.run([FFPROBE, "-v", "error", "-show_entries",
                        "stream=codec_type,codec_name:format=duration", "-of", "json", full],
                       capture_output=True, text=True, timeout=30)
    data = json.loads(r.stdout or "{}")
    v = [s.get("codec_name", "") for s in data.get("streams", []) if s.get("codec_type") == "video"]
    a = [s.get("codec_name", "") for s in data.get("streams", []) if s.get("codec_type") == "audio"]
    try:
        dur = float(data.get("format", {}).get("duration") or 0)
    except ValueError:
        dur = 0.0
    return v, a, dur


def prune_remux_cache(keep):
    try:
        files = [os.path.join(REMUX_DIR, f) for f in os.listdir(REMUX_DIR) if f.endswith(".mp4")]
    except OSError:
        return
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    for p in files[keep:]:
        try:
            os.remove(p)
        except OSError:
            pass


class RemuxJob(threading.Thread):
    def __init__(self, full, key):
        super().__init__(daemon=True)
        self.full, self.key = full, key
        self.out = os.path.join(REMUX_DIR, key + ".mp4")
        self.state, self.pct, self.reason = "running", 0, ""

    def run(self):
        tmp = self.out + ".part"
        try:
            vcodecs, acodecs, dur = probe(self.full)
            vc = vcodecs[0] if vcodecs else ""
            if vc not in SAFARI_VCODECS:
                self.fail(f"The video uses {vc.upper() or 'an unknown codec'}, which Safari can't play. "
                          "Open it in VLC instead.")
                return
            os.makedirs(REMUX_DIR, exist_ok=True)
            prune_remux_cache(REMUX_KEEP - 1)
            need = os.path.getsize(self.full) * 1.05 + 200 * 1024 * 1024
            if shutil.disk_usage(REMUX_DIR).free < need:
                self.fail("Not enough free space on the phone to convert this video.")
                return
            cmd = [FFMPEG, "-v", "error", "-y", "-i", self.full, "-map", "0:v:0", "-map", "0:a?",
                   "-c:v", "copy"]
            if vc == "hevc":
                cmd += ["-tag:v", "hvc1"]                   # needed for Apple players
            if acodecs and any(c not in SAFARI_ACODECS for c in acodecs):
                cmd += ["-c:a", "aac", "-b:a", "192k", "-ac", "2"]
            else:
                cmd += ["-c:a", "copy"]
            cmd += ["-sn", "-dn", "-progress", "pipe:1", "-nostats", "-f", "mp4", tmp]
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for line in p.stdout:
                if line.startswith("out_time_us=") and dur > 0:
                    try:
                        self.pct = max(0, min(99, int(int(line.split("=")[1]) / 1e4 / dur)))
                    except ValueError:
                        pass
            err = p.stderr.read()
            if p.wait() != 0 or not os.path.exists(tmp):
                self.fail("Conversion failed: " + (err.strip().splitlines() or ["unknown error"])[-1][:160])
                return
            os.replace(tmp, self.out)
            self.pct, self.state = 100, "done"
            emit(f"{time.strftime('%H:%M:%S')}  🎞  ready for Safari: {os.path.basename(self.full)}")
        except Exception as e:  # noqa: BLE001 - report anything to the UI
            self.fail(f"Conversion failed: {e}")
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def fail(self, reason):
        self.state, self.reason = "error", reason


def remux_status(full):
    key = file_key(full)
    out = os.path.join(REMUX_DIR, key + ".mp4")
    with REMUX_LOCK:
        job = REMUX_JOBS.get(key)
        if os.path.exists(out) and (job is None or job.state == "done"):
            os.utime(out)                                # mark as recently used
            return {"state": "done", "pct": 100}, out
        if job is None or job.state == "error" and job.reason.startswith("Conversion failed"):
            job = RemuxJob(full, key)
            REMUX_JOBS[key] = job
            job.start()
    return {"state": job.state, "pct": job.pct, "reason": job.reason}, out


# =========================================================================== torrents (aria2c, driven over JSON-RPC)
# The phone does the torrenting; the iPhone just adds links, watches progress and then
# saves the finished file (or a ZIP of the folder) with a normal Safari download.

ARIA2C = shutil.which("aria2c")
ISH = os.path.exists("/proc/ish")          # iSH: Linux running inside an iPhone/iPad app


def device_name():
    """How the web app refers to the machine Phone Share runs on."""
    if ISH:
        return "the iPhone"
    if "com.termux" in os.environ.get("PREFIX", "") or os.path.isdir("/data/data/com.termux"):
        return "the Android phone"
    return "the Mac" if sys.platform == "darwin" else "the computer"


def install_hint(termux_pkg, alpine_pkg):
    return f"apk add {alpine_pkg}" if ISH else f"pkg install {termux_pkg}"


def ios_mounts(table="/proc/mounts"):
    """Folders linked from the iPhone's Files app inside iSH (made with: mount -t ios . DIR)."""
    out = []
    try:
        with open(table) as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[2].startswith("ios"):
                    out.append(parts[1])
    except OSError:
        pass
    return out


def in_files_app(path):
    p = os.path.realpath(path)
    for m in ios_mounts():
        m = os.path.realpath(m)
        if p == m or p.startswith(m.rstrip("/") + "/"):
            return True
    return False
TORRENT_FILE_LIMIT = 10 * 1024 * 1024
STATUS_KEYS = ["gid", "status", "totalLength", "completedLength", "downloadSpeed", "uploadSpeed",
               "connections", "numSeeders", "dir", "files", "bittorrent", "errorMessage",
               "followedBy", "seeder", "infoHash"]


class TorrentError(Exception):
    pass


class Torrents:
    """Runs aria2c in the background (localhost RPC only, random secret) and talks to it."""

    def __init__(self):
        self.enabled = False
        self.in_files = False
        self.dir = ""
        self.seed = False
        self.proc = None
        self.port = 0
        self.secret = ""
        self.lock = threading.Lock()
        self.names = {}            # gid -> name from the magnet's dn= while metadata loads
        self.seen_done = None      # gids already announced as finished
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def setup(self, folder, seed=False):
        self.dir, self.seed = folder, seed
        self.enabled = bool(ARIA2C)
        # iSH: everything is already on the iPhone (a mounted Files folder, or iSH's own storage,
        # which the Files app shows under Browse → iSH), so no "Save to iPhone" step is needed
        self.in_files = ISH
        if self.enabled:
            threading.Thread(target=self.watch, daemon=True).start()

    # ---- process
    def ensure(self):
        if not self.enabled:
            raise TorrentError(f"aria2 is not installed ({install_hint('aria2', 'aria2')}).")
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return
            os.makedirs(self.dir, exist_ok=True)
            os.makedirs(CACHE, exist_ok=True)
            session = os.path.join(CACHE, "aria2.session")
            if not os.path.exists(session):
                open(session, "a").close()
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
            s.close()
            self.secret = secrets.token_hex(16)
            cmd = [ARIA2C, "--enable-rpc", "--rpc-listen-all=false", f"--rpc-listen-port={self.port}",
                   f"--rpc-secret={self.secret}", f"--dir={self.dir}",
                   f"--input-file={session}", f"--save-session={session}", "--save-session-interval=20",
                   "--continue=true", "--file-allocation=none", "--async-dns=false",
                   "--max-concurrent-downloads=3", "--max-download-result=200",
                   "--keep-unfinished-download-result=true", "--follow-torrent=mem",
                   "--bt-save-metadata=false", "--enable-dht=true", "--enable-peer-exchange=true",
                   "--bt-enable-lpd=true", "--dht-entry-point=router.bittorrent.com:6881",
                   f"--dht-file-path={os.path.join(CACHE, 'dht.dat')}",
                   "--seed-ratio=1.0" if self.seed else "--seed-time=0",
                   "--summary-interval=0", "--console-log-level=warn", "--quiet=true"]
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL)
            deadline = time.time() + 20                # a cold start can be slow on some systems
            while time.time() < deadline:
                time.sleep(0.1)
                if self.proc.poll() is not None:
                    raise TorrentError("aria2 failed to start.")
                try:
                    self.rpc("getVersion", timeout=1)
                    return
                except (OSError, TorrentError):
                    continue
            raise TorrentError("aria2 did not respond.")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.rpc("saveSession", timeout=2)
            except (OSError, TorrentError):
                pass
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def rpc(self, method, *params, timeout=8):
        body = json.dumps({"jsonrpc": "2.0", "id": "ps", "method": "aria2." + method,
                           "params": ["token:" + self.secret, *params]}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/jsonrpc", body,
                                     {"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=timeout) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                data = json.loads(e.read())
            except ValueError:
                raise TorrentError(f"aria2 error {e.code}") from None
        if data.get("error"):
            raise TorrentError(data["error"].get("message", "aria2 error"))
        return data.get("result")

    def call(self, method, *params):
        self.ensure()
        return self.rpc(method, *params)

    # ---- actions
    def add_uris(self, text):
        added = 0
        for line in (text or "").split():
            uri = line.strip()
            if not re.match(r"(?i)^(magnet:\?|https?://)", uri):
                continue
            gid = self.call("addUri", [uri])
            if uri.lower().startswith("magnet:"):
                dn = urllib.parse.parse_qs(urllib.parse.urlsplit(uri).query).get("dn")
                if dn:
                    self.names[gid] = dn[0]
            added += 1
        if not added:
            raise TorrentError("Paste a magnet link (magnet:?…) or a download link (https://…).")
        return added

    def add_file(self, data):
        if not data.startswith(b"d"):
            raise TorrentError("That doesn't look like a .torrent file.")
        self.call("addTorrent", base64.b64encode(data).decode())

    def act(self, gid, action):
        if not re.fullmatch(r"[0-9a-fA-F]{1,16}", gid or ""):
            raise TorrentError("Unknown torrent.")
        if action == "pause":
            return self.call("forcePause", gid)
        if action == "resume":
            return self.call("unpause", gid)
        if action not in ("clear", "delete"):
            raise TorrentError("Unknown action.")
        st = self.call("tellStatus", gid, STATUS_KEYS)
        path = self.content_path(st)
        if st.get("status") in ("active", "waiting", "paused"):
            self.call("forceRemove", gid)
        for _ in range(30):                           # wait for aria2 to let go of the files
            try:
                self.call("removeDownloadResult", gid)
                break
            except TorrentError:
                time.sleep(0.1)
        self.names.pop(gid, None)
        if action == "delete" and path:
            self.delete_files(path)

    def delete_files(self, path):
        base = os.path.realpath(self.dir)
        real = os.path.realpath(path)
        if real == base or not real.startswith(base + os.sep):
            return                                     # only ever delete inside the torrent folder
        for p in (real, real + ".aria2"):
            try:
                if os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p)
                elif os.path.lexists(p):
                    os.remove(p)
            except OSError as e:
                emit(f"  ! could not delete {p}: {e}")

    # ---- status
    @staticmethod
    def content_path(st):
        name = ((st.get("bittorrent") or {}).get("info") or {}).get("name")
        if name:
            return os.path.join(st.get("dir") or "", name)
        files = st.get("files") or []
        p = files[0].get("path") if files else ""
        return p if p and not p.startswith("[METADATA]") else ""

    def item(self, st):
        gid = st["gid"]
        total, done = int(st.get("totalLength") or 0), int(st.get("completedLength") or 0)
        down, up = int(st.get("downloadSpeed") or 0), int(st.get("uploadSpeed") or 0)
        status = st.get("status")
        path = self.content_path(st)
        meta = not path and bool(st.get("infoHash") or (st.get("bittorrent") is not None))
        if status == "complete" or (status == "active" and st.get("seeder") == "true"):
            state = "seeding" if status == "active" else "done"
        elif status == "error":
            state = "error"
        elif status in ("paused", "waiting"):
            state = status
        else:
            state = "meta" if meta else "downloading"
        if state in ("done", "seeding") and path and not os.path.lexists(path):
            state = "gone"                             # saved to the iPhone with "move"
        name = (os.path.basename(path) if path else "") or self.names.get(gid) or "Getting torrent info…"
        rel = share_rel(path) if path else None
        return {"id": gid, "name": name, "state": state, "size": total, "done": done,
                "down": down, "up": up, "peers": int(st.get("connections") or 0),
                "seeds": int(st.get("numSeeders") or 0),
                "eta": int((total - done) / down) if down and total > done else None,
                "rel": rel, "dir": bool(path and os.path.isdir(path)),
                "err": st.get("errorMessage") or ""}

    def list(self):
        self.ensure()
        raw = (self.rpc("tellActive", STATUS_KEYS) + self.rpc("tellWaiting", 0, 200, STATUS_KEYS)
               + self.rpc("tellStopped", 0, 200, STATUS_KEYS))
        out = []
        for st in raw:
            if st.get("followedBy"):                   # finished magnet-metadata step: hide it
                if st.get("status") in ("complete", "removed"):
                    try:
                        self.rpc("removeDownloadResult", st["gid"])
                    except (OSError, TorrentError):
                        pass
                for child in st["followedBy"]:
                    if st["gid"] in self.names:
                        self.names.setdefault(child, self.names[st["gid"]])
                continue
            if st.get("status") == "removed":
                continue
            out.append(self.item(st))
        self.announce(out)
        return out

    def announce(self, items):
        done = {i["id"] for i in items if i["state"] in ("done", "seeding")}
        if self.seen_done is None:                     # don't announce what was already finished
            self.seen_done = done
            return
        for i in items:
            if i["id"] in done and i["id"] not in self.seen_done:
                emit(f"{time.strftime('%H:%M:%S')}  🧲  torrent finished: {i['name']}  ({human(i['size'])})")
        self.seen_done |= done

    def watch(self):
        while True:
            time.sleep(5)
            if self.proc and self.proc.poll() is None:
                try:
                    self.list()
                except (OSError, TorrentError, ValueError):
                    pass


TORRENTS = Torrents()


# =========================================================================== streaming ZIP64
# Uncompressed (STORED) ZIP64 written on the fly. Every size is known up front, so the
# exact Content-Length is sent and the browser shows real progress. No temp files.

def dos_datetime(ts):
    t = time.localtime(ts)
    if t.tm_year < 1980:
        return 0, (1 << 5) | 1
    y = min(t.tm_year, 2107)
    return ((t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2),
            ((y - 1980) << 9) | (t.tm_mon << 5) | t.tm_mday)


# CRC of each file's data, remembered while streaming so a resumed ZIP (Range request)
# doesn't have to re-read gigabytes: (path, size, mtime) -> (bytes covered, crc so far)
CRC_CACHE = {}
CRC_LOCK = threading.Lock()


def parse_range(header, size):
    """'bytes=a-b' -> (start, end) inclusive; None if absent; ValueError if unsatisfiable."""
    if not header:
        return None
    unit, spec = header.split("=", 1)
    if unit.strip() != "bytes":
        raise ValueError
    s, e = spec.split(",")[0].strip().split("-")
    if s:
        start = int(s)
        end = min(int(e), size - 1) if e else size - 1
    else:
        start, end = max(0, size - int(e)), size - 1
    if start > end or start >= size:
        raise ValueError
    return start, end


class ZipStream:
    """Byte-exact, random-access view of the ZIP, so any byte range can be produced
    on demand: downloads resume after Wi-Fi drops instead of starting over."""
    LOCAL_FIXED = 30 + 20      # header + zip64 extra
    DESC = 24                  # zip64 data descriptor
    CENTRAL_FIXED = 46 + 28    # header + zip64 extra
    END = 56 + 20 + 22         # zip64 EOCD + locator + EOCD

    def __init__(self, entries):
        self.entries = [(fp, arc.encode("utf-8"), size, mt, mode) for fp, arc, size, mt, mode in entries]
        self.layout, off = [], 0
        for _, name, size, _, _ in self.entries:
            data = off + self.LOCAL_FIXED + len(name)
            self.layout.append((off, data, data + size))       # header, data, descriptor offsets
            off = data + size + self.DESC
        self.cd_off = off
        self.total = off + sum(self.CENTRAL_FIXED + len(e[1]) for e in self.entries) + self.END
        self.read_errors = set()

    def total_size(self):
        return self.total

    def etag(self):
        h = hashlib.md5()
        for fp, name, size, mt, mode in self.entries:
            h.update(f"{fp}\0{size}\0{mt!r}\0".encode("utf-8", "surrogateescape"))
        return f'"z{h.hexdigest()[:20]}-{self.total:x}"'

    # ---- file data (zero-padded if a file shrank or can't be read, so sizes stay exact)
    def _data(self, i, start, n):
        fp = self.entries[i][0]
        try:
            with open(fp, "rb") as f:
                f.seek(start)
                while n > 0:
                    buf = f.read(min(CHUNK, n))
                    if not buf:
                        break
                    n -= len(buf)
                    yield buf
        except OSError as e:
            if fp not in self.read_errors:
                self.read_errors.add(fp)
                emit(f"  ! could not read {fp}: {e}")
        while n > 0:
            pad = b"\0" * min(CHUNK, n)
            n -= len(pad)
            yield pad

    def _key(self, i):
        fp, _, size, mt, _ = self.entries[i]
        return fp, size, mt

    def _remember(self, i, upto, crc):
        key = self._key(i)
        with CRC_LOCK:
            if CRC_CACHE.get(key, (-1, 0))[0] < upto:
                CRC_CACHE[key] = (upto, crc)

    def _crc_upto(self, i, upto):
        with CRC_LOCK:
            k, crc = CRC_CACHE.get(self._key(i), (0, 0))
        if k > upto:
            k, crc = 0, 0
        for buf in self._data(i, k, upto - k):
            crc = zlib.crc32(buf, crc)
            k += len(buf)
            self._remember(i, k, crc)
        return crc

    # ---- headers
    def _local(self, i):
        _, name, size, mtime, _ = self.entries[i]
        t, d = dos_datetime(mtime)
        return (struct.pack("<IHHHHHIIIHH", 0x04034B50, 45, 0x0808, 0, t, d, 0,
                            0xFFFFFFFF, 0xFFFFFFFF, len(name), 20)
                + name + struct.pack("<HHQQ", 1, 16, 0, 0))

    def _central(self):
        cd = bytearray()
        for i, (_, name, size, mtime, mode) in enumerate(self.entries):
            t, d = dos_datetime(mtime)
            crc = self._crc_upto(i, size)
            cd += struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, (3 << 8) | 45, 45, 0x0808, 0,
                              t, d, crc, 0xFFFFFFFF, 0xFFFFFFFF, len(name), 28, 0, 0, 0,
                              ((mode or 0o100644) & 0xFFFF) << 16, 0xFFFFFFFF)
            cd += name + struct.pack("<HHQQQ", 1, 24, size, size, self.layout[i][0])
        n, cd_size = len(self.entries), len(cd)
        cd += struct.pack("<IQHHIIQQQQ", 0x06064B50, 44, 45, 45, 0, 0, n, n, cd_size, self.cd_off)
        cd += struct.pack("<IIQI", 0x07064B50, 0, self.cd_off + cd_size, 1)
        cd += struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, min(n, 0xFFFF), min(n, 0xFFFF),
                          0xFFFFFFFF, 0xFFFFFFFF, 0)
        return bytes(cd)

    # ---- output
    def write_to(self, write):
        self.write_range(write, 0, self.total - 1)

    def write_range(self, write, first, last):
        stop = last + 1

        def part(blob, at):                       # the slice of blob (placed at offset `at`) in range
            a, b = max(first, at), min(stop, at + len(blob))
            if a < b:
                write(blob[a - at:b - at])

        for i, (_, name, size, _, _) in enumerate(self.entries):
            hdr, data, desc = self.layout[i]
            if hdr >= stop:
                return
            if desc + self.DESC <= first:
                continue
            if data > first:
                part(self._local(i), hdr)
            if size and data < stop and desc > first:
                s, e = max(first, data) - data, min(stop, desc) - data
                crc = self._crc_upto(i, s)
                for buf in self._data(i, s, e - s):
                    crc = zlib.crc32(buf, crc)
                    s += len(buf)
                    self._remember(i, s, crc)
                    write(buf)
            if desc + self.DESC > first and desc < stop:
                part(struct.pack("<IIQQ", 0x08074B50, self._crc_upto(i, size), size, size), desc)
        if stop > self.cd_off:
            part(self._central(), self.cd_off)


def walk_files(top):
    """Yield readable files under a folder (or the file itself), skipping hidden/excluded names."""
    if os.path.isfile(top):
        yield top
        return
    for dirpath, dirnames, filenames in os.walk(top):
        dirnames[:] = sorted(d for d in dirnames if not is_hidden(d))
        for fn in sorted(filenames):
            if not is_hidden(fn):
                yield os.path.join(dirpath, fn)


def collect_entries(targets):
    """Expand selected files/folders into (full, arcname, size, mtime, mode)."""
    rels = [rel_of(t) for t in targets]
    if len(rels) == 1:
        parent = posixpath.dirname(rels[0])
    else:
        try:
            parent = posixpath.commonpath(rels) if all(rels) else ""
        except ValueError:
            parent = ""
    out, seen = [], set()
    for t in targets:
        for fp in walk_files(t):
            try:
                st = os.stat(fp)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or not os.access(fp, os.R_OK):
                continue
            arc = rel_of(fp)
            if parent:
                arc = posixpath.relpath(arc, parent)
            if arc not in seen:
                seen.add(arc)
                out.append((fp, arc, st.st_size, st.st_mtime, st.st_mode))
    return out


def scan_media(folders, limit=MEDIA_SCAN_LIMIT, time_budget=15.0):
    """All photos/videos under the given folders (recursive), newest first."""
    items, t0, truncated = [], time.time(), False
    for top in folders:
        for fp in walk_files(top):
            fn = os.path.basename(fp)
            k, ext = kind_of(fn)
            if k not in ("image", "video"):
                continue
            try:
                st = os.stat(fp)
            except OSError:
                continue
            items.append({"r": rel_of(fp), "n": fn, "d": 0, "s": st.st_size,
                          "m": taken_time(fn, st.st_mtime), "k": k,
                          "w": int(web_ok(k, ext)), "t": int(has_thumb(k, ext)),
                          "x": int(bool(FFMPEG and FFPROBE and ext in REMUXABLE))})
            if len(items) >= limit or time.time() - t0 > time_budget:
                truncated = True
                break
        if truncated:
            break
    items.sort(key=lambda i: i["m"], reverse=True)
    return items[:limit], truncated


def entry_json(name, st, is_dir):
    if is_dir:
        return {"n": name, "d": 1, "s": 0, "m": int(st.st_mtime)}
    k, ext = kind_of(name)
    return {"n": name, "d": 0, "s": st.st_size, "m": int(st.st_mtime), "k": k,
            "w": int(web_ok(k, ext)), "t": int(has_thumb(k, ext)),
            "x": int(bool(FFMPEG and FFPROBE and ext in REMUXABLE))}


# =========================================================================== HTTP handler

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"      # keep-alive: much smoother video seeking
    server_version = f"phone-share/{__version__}"
    timeout = 300

    # ---- plumbing
    def log_message(self, fmt, *args):
        pass

    def note(self, msg):
        emit(f"{time.strftime('%H:%M:%S')}  {self.client_address[0]:<15} {msg}")

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except OSError as e:
            if not is_disconnect(e):
                raise
            self.close_connection = True

    def send_bytes(self, data, ctype, status=200, headers=None, head=False):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def send_json(self, obj, status=200):
        self.send_bytes(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode(),
                        "application/json; charset=utf-8", status, {"Cache-Control": "no-store"})

    def send_plain(self, status, msg):
        self.send_bytes(msg.encode(), "text/plain; charset=utf-8", status)

    def redirect(self, loc, set_cookie=False):
        self.send_response(303)
        self.send_header("Location", loc)
        self.send_header("Content-Length", "0")
        if set_cookie:
            self.send_header("Set-Cookie", f"share_tok={CFG.token}; Path=/; HttpOnly; "
                                           "SameSite=Lax; Max-Age=2592000")
        self.end_headers()

    def read_form(self, limit=8 * 1024 * 1024):
        n = int(self.headers.get("Content-Length") or 0)
        if n > limit:
            raise ValueError("body too large")
        return urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace") if n else "")

    # ---- auth
    def authed(self, query):
        if CFG.pin is None:
            return True
        k = query.get("k", [""])[0]
        if k and secrets.compare_digest(k, CFG.token):
            return True
        c = cookies.SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except cookies.CookieError:
            return False
        m = c.get("share_tok")
        return bool(m and secrets.compare_digest(m.value, CFG.token))

    def login_page(self, msg="", status=401):
        self.send_bytes(LOGIN_HTML.replace("__MSG__", msg).encode(), "text/html; charset=utf-8",
                        status, {"Cache-Control": "no-store"})

    # ---- routing
    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        url = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(url.query)
        path = url.path

        # public: app icon + manifest (iOS fetches them without cookies)
        if path == "/favicon.ico":
            return self.send_bytes(b"", "image/x-icon", 204)
        if path in ("/icon.png", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
            return self.send_bytes(ICON_PNG, "image/png", 200, {"Cache-Control": "public, max-age=604800"}, head)
        if path == "/manifest.webmanifest":
            return self.send_bytes(MANIFEST, "application/manifest+json", 200, None, head)

        if "pin" in q and CFG.pin:                       # QR-code / link login
            r = check_pin(self.client_address[0], q["pin"][0])
            if r == "ok":
                return self.redirect(path or "/", set_cookie=True)
            return self.login_page("Too many tries, wait a minute." if r == "locked" else "Wrong PIN")

        if not self.authed(q):
            if path.startswith(("/api/", "/raw/", "/thumb/", "/zip", "/remuxed/")):
                return self.send_plain(401, "PIN required")
            return self.login_page()

        if path == "/":
            page = (APP_HTML.replace("__TOKEN__", CFG.token if CFG.pin else "")
                    .replace("__RO__", "1" if CFG.read_only else "")
                    .replace("__DEV__", device_name())
                    .replace("__ED__", "1" if CFG.edit and not CFG.read_only else "")
                    .replace("__VER__", __version__)
                    .replace("__TOR__", "1" if TORRENTS.enabled and not CFG.read_only else ""))
            return self.send_bytes(page.encode(), "text/html; charset=utf-8", 200,
                                   {"Cache-Control": "no-store"}, head)
        if path == "/api/list":
            return self.api_list(q.get("p", [""])[0])
        if path == "/api/media":
            return self.api_media(q.get("p", [""])[0])
        if path == "/api/remux":
            return self.api_remux(q.get("p", [""])[0])
        if path == "/api/torrents":
            return self.api_torrents()
        if path.startswith("/raw/"):
            dl = "dl" in q
            return self.serve_raw(safe_path(urllib.parse.unquote(path[5:])), download=dl, head=head,
                                  name=q.get("name", [""])[0] if dl else None,
                                  move=dl and "move" in q and CFG.edit)
        if path.startswith("/remuxed/"):
            return self.serve_remuxed(safe_path(urllib.parse.unquote(path[9:])), head)
        if path.startswith("/thumb/"):
            return self.serve_thumb(safe_path(urllib.parse.unquote(path[7:])), head)
        if path == "/zip":
            return self.serve_zip(q.get("p", []), head, q.get("name", [""])[0],
                                  move="move" in q and CFG.edit)
        self.send_plain(404, "Not found")

    def do_POST(self):
        url = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(url.query)
        if url.path == "/upload":
            if not self.authed(q):
                self.close_connection = True
                return self.send_plain(401, "PIN required")
            return self.handle_upload(q)
        if url.path == "/api/torrents/file":
            if not self.authed(q):
                self.close_connection = True
                return self.send_plain(401, "PIN required")
            return self.torrent_file()
        try:
            form = self.read_form()
        except ValueError:
            self.close_connection = True
            return self.send_plain(413, "Too large")
        if url.path == "/login":
            r = check_pin(self.client_address[0], form.get("pin", [""])[0].strip())
            if r == "ok":
                return self.redirect("/", set_cookie=True)
            return self.login_page("Too many tries, wait a minute." if r == "locked" else "Wrong PIN")
        if not self.authed(q):
            return self.send_plain(401, "PIN required")
        if url.path == "/zip":
            return self.serve_zip(form.get("p", []), False, form.get("name", [""])[0],
                                  move=bool(form.get("move")) and CFG.edit)
        if url.path == "/api/rename":
            return self.api_rename(form.get("p", [""])[0], form.get("name", [""])[0])
        if url.path == "/api/delete":
            return self.api_delete(form.get("p", []))
        if url.path == "/api/torrents/add":
            return self.torrent_do(lambda: {"added": TORRENTS.add_uris(form.get("uri", [""])[0])})
        if url.path == "/api/torrents/act":
            def act():
                TORRENTS.act(form.get("id", [""])[0], form.get("act", [""])[0])
            return self.torrent_do(act)
        self.send_plain(404, "Not found")

    # ---- torrents
    def torrents_off(self):
        if CFG.read_only:
            return "Torrents are off in read-only mode."
        if not TORRENTS.enabled:
            return "Install aria2 to download torrents:  " + install_hint("aria2", "aria2")
        return ""

    def torrent_do(self, fn):
        off = self.torrents_off()
        if off:
            return self.send_json({"error": off}, 403)
        try:
            res = fn() or {}
        except TorrentError as e:
            return self.send_json({"error": str(e)}, 400)
        except (OSError, ValueError) as e:
            return self.send_json({"error": f"Torrent engine problem: {e}"}, 500)
        self.send_json({"ok": True, **res})

    def api_torrents(self):
        off = self.torrents_off()
        if off:
            return self.send_json({"enabled": False, "reason": off, "items": []})
        try:
            items = TORRENTS.list()
        except (TorrentError, OSError, ValueError) as e:
            return self.send_json({"enabled": True, "error": str(e), "items": []})
        self.send_json({"enabled": True, "items": items, "folder": share_rel(TORRENTS.dir),
                        "inFiles": TORRENTS.in_files})

    def torrent_file(self):
        try:
            n = int(self.headers.get("Content-Length", ""))
        except ValueError:
            n = -1
        if n < 0 or n > TORRENT_FILE_LIMIT:
            self.close_connection = True
            return self.send_json({"error": "Not a .torrent file (too large)"}, 413)
        data = self.rfile.read(n)
        self.torrent_do(lambda: TORRENTS.add_file(data))

    # ---- JSON APIs
    def api_list(self, rel):
        full = safe_path(rel, allow_root=True)
        items = []
        if full == VROOT:                                 # several shared items: list them
            for name, path in CFG.shares.items():
                try:
                    items.append(entry_json(name, os.stat(path), os.path.isdir(path)))
                except OSError:
                    continue
            return self.send_json({"path": "", "items": items, "up": 0})
        if not full or not os.path.isdir(full):
            return self.send_json({"error": "not found"}, 404)
        try:
            with os.scandir(full) as it:
                for e in it:
                    if is_hidden(e.name):
                        continue
                    try:
                        items.append(entry_json(e.name, e.stat(), e.is_dir()))
                    except OSError:
                        continue
        except PermissionError:
            return self.send_json({"error": "permission denied"}, 403)
        self.send_json({"path": rel_of(full), "items": items, "up": int(not CFG.read_only)})

    def api_media(self, rel):
        full = safe_path(rel, allow_root=True)
        if full == VROOT:
            folders = all_shared()
        elif full and os.path.isdir(full):
            folders = [full]
        else:
            return self.send_json({"error": "not found"}, 404)
        items, truncated = scan_media(folders)
        self.send_json({"path": "" if full == VROOT else rel_of(full), "items": items,
                        "truncated": truncated, "up": int(not CFG.read_only and full != VROOT)})

    def api_remux(self, rel):
        full = safe_path(rel)
        if not full or not os.path.isfile(full):
            return self.send_json({"state": "error", "reason": "File not found"}, 404)
        if not (FFMPEG and FFPROBE):
            return self.send_json({"state": "error", "reason": "ffmpeg is not installed in Termux "
                                                               f"({install_hint('ffmpeg', 'ffmpeg')})."})
        status, _ = remux_status(full)
        self.send_json(status)

    # ---- single file: Range + If-Range + ETag (resumable downloads, video seeking)
    def serve_raw(self, full, download=False, head=False, cache=None, name=None, move=False):
        if not full or not os.path.isfile(full):
            return self.send_plain(404, "Not found")
        try:
            st = os.stat(full)
        except OSError:
            return self.send_plain(404, "Not found")
        size = st.st_size
        etag = f'"{st.st_mtime_ns:x}-{size:x}"'
        lastmod = formatdate(st.st_mtime, usegmt=True)
        kind, ext = kind_of(full)
        base = os.path.basename(full)
        name = download_name(name, os.path.splitext(base)[1]) or base
        move = move and can_modify(full)

        if not download and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        start, end, status = 0, size - 1, 200
        rng = self.headers.get("Range")
        if_range = self.headers.get("If-Range")
        if rng and if_range and if_range not in (etag, lastmod):
            rng = None                               # file changed: send it whole
        if rng and size > 0:
            try:
                unit, spec = rng.split("=", 1)
                if unit.strip() != "bytes":
                    raise ValueError
                s, e = spec.split(",")[0].strip().split("-")
                if s:
                    start = int(s)
                    end = min(int(e), size - 1) if e else size - 1
                else:
                    start = max(0, size - int(e))
                if start > end or start >= size:
                    raise ValueError
                status = 206
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        length = max(0, end - start + 1)

        self.send_response(status)
        self.send_header("Content-Type", content_type(full, kind, ext))
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", lastmod)
        self.send_header("Cache-Control", cache or "private, max-age=3600")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Disposition", disposition("attachment" if download else "inline", name))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head:
            return
        if length == 0:
            if move and MOVES.sent(full, st, 0, 0):
                self.note(f"🚚  moved {rel_of(full)} (deleted from this phone)")
            return

        tid = None
        if download:
            self.note(f"⬇  {rel_of(full)}  ({human(size)}){'  · move' if move else ''}" if start == 0
                      else f"⏯  resuming {rel_of(full)} at {human(start)}")
            tid = TRANSFERS.start(name, length)
        ok, pos = False, start
        try:
            with open(full, "rb") as f:
                left = length
                fast = USE_SENDFILE
                while left > 0:
                    if fast:                             # kernel-level copy in 8 MB steps
                        try:
                            n = self.connection.sendfile(f, pos, min(8 * CHUNK, left)) or 0
                        except OSError as e:
                            if is_disconnect(e):
                                raise
                            n = 0
                            self.note(f"  (sendfile stopped at {human(pos)}: {e}; continuing without it)")
                        if n <= 0:                       # some systems (e.g. 32-bit iSH) can't go
                            fast = False                 # past 2/4 GB with sendfile: plain copy
                            continue
                    else:
                        f.seek(pos)
                        data = f.read(min(CHUNK, left))
                        if not data:
                            break                        # file got shorter while sending
                        self.wfile.write(data)
                        n = len(data)
                    pos += n
                    left -= n
                    if tid:
                        TRANSFERS.add(tid, n)
            ok = left == 0
        except OSError as e:
            self.close_connection = True
            if not is_disconnect(e):
                self.note(f"✖  {name}: {e}")
        finally:
            if tid:
                TRANSFERS.end(tid, ok)
                if not ok:
                    self.note(f"✖  {name} interrupted (Safari can resume it)")
            if move and MOVES.sent(full, st, start, pos):
                self.note(f"🚚  moved {rel_of(full)} (deleted from this phone)")

    def serve_remuxed(self, full, head):
        if not full or not os.path.isfile(full) or not FFMPEG:
            return self.send_plain(404, "Not found")
        status, out = remux_status(full)
        if status["state"] != "done":
            return self.send_plain(409, "Not ready")
        self.serve_raw(out, head=head, name=os.path.splitext(os.path.basename(full))[0] + ".mp4")

    # ---- thumbnails
    def serve_thumb(self, full, head):
        if not full or not os.path.isfile(full):
            return self.send_plain(404, "Not found")
        kind, ext = kind_of(full)
        out = None
        if (kind == "image" and HAVE_PIL) or (kind == "video" and FFMPEG):
            out = build_thumb(full, kind)
        if out:
            with open(out, "rb") as f:
                data = f.read()
            return self.send_bytes(data, "image/jpeg", 200, {"Cache-Control": "private, max-age=604800"}, head)
        if kind == "image" and ext in WEB_OK["image"]:
            return self.serve_raw(full, head=head, cache="private, max-age=604800")
        self.send_plain(404, "No thumbnail")

    # ---- ZIP download
    def serve_zip(self, rels, head, name="", move=False):
        targets, everything = [], False
        for r in rels:
            full = safe_path(r, allow_root=True)
            if full == VROOT or full == CFG.root and not CFG.shares:
                everything = True
            for c in (all_shared() if full == VROOT else [full] if full else []):
                if os.path.exists(c) and c not in targets:
                    targets.append(c)
        if not targets:
            return self.send_plain(400, "Nothing selected")
        entries = collect_entries(targets)
        if not entries:
            return self.send_plain(400, "No readable files in the selection")

        if everything:
            zipname = "all-files.zip"
        elif len(targets) == 1:
            base = os.path.basename(targets[0])
            zipname = (base if os.path.isdir(targets[0]) else os.path.splitext(base)[0]) + ".zip"
        else:
            zipname = f"{len(entries)}-files.zip"
        zipname = download_name(name, ".zip") or zipname

        z = ZipStream(entries)
        total, etag = z.total_size(), z.etag()
        first, last, status = 0, total - 1, 200
        rng = self.headers.get("Range")
        if rng and self.headers.get("If-Range") not in (None, etag):
            rng = None                                   # selection changed: send it whole
        try:
            r = parse_range(rng, total)
        except ValueError:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{total}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if r:
            first, last, status = r[0], r[1], 206
        length = last - first + 1

        self.send_response(status)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", etag)
        if status == 206:
            self.send_header("Content-Range", f"bytes {first}-{last}/{total}")
        self.send_header("Content-Disposition", disposition("attachment", zipname))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if head:
            return
        self.note(f"🗜  {zipname}: {len(entries)} files, {human(total)}" if first == 0
                  else f"⏯  resuming {zipname} at {human(first)} of {human(total)}")
        tid, t0, ok, sent = TRANSFERS.start(zipname, length), time.time(), False, [0]

        def write(b):
            self.wfile.write(b)
            sent[0] += len(b)
            TRANSFERS.add(tid, len(b))

        try:
            z.write_range(write, first, last)
            ok = True
        except OSError as e:
            self.close_connection = True
            if not is_disconnect(e):
                self.note(f"✖  {zipname}: {e}")
        finally:
            TRANSFERS.end(tid, ok)
        dt = max(time.time() - t0, 0.001)
        if not ok:
            self.note(f"✖  {zipname} stopped at {human(first + sent[0])} of {human(total)}"
                      " (Safari can resume it)")
        elif last == total - 1:
            self.note(f"✔  {zipname} done in {dt:.0f}s ({human(sent[0] / dt)}/s)")
        if move and ZIP_MOVES.covered(etag, total, first, first + sent[0]):
            n = self.delete_sent(entries, targets)
            self.note(f"🚚  moved {n} file{'s' if n != 1 else ''} (deleted from this phone)")

    @staticmethod
    def delete_sent(entries, targets):
        """After a complete "move" ZIP: delete the files that went into it (if unchanged),
        then folders the move left empty. Files that weren't in the ZIP are kept."""
        n = 0
        for fp, _arc, size, mtime, _mode in entries:
            try:
                st = os.stat(fp)
                if st.st_size == size and st.st_mtime == mtime and can_modify(fp):
                    os.remove(fp)
                    n += 1
            except OSError:
                pass
        for t in targets:
            if os.path.isdir(t) and not os.path.islink(t):
                for dirpath, _dirs, _files in sorted(os.walk(t), key=lambda w: -len(w[0])):
                    if can_modify(dirpath):
                        try:
                            os.rmdir(dirpath)            # only succeeds when empty
                        except OSError:
                            pass
        return n

    # ---- rename & delete
    def edit_refused(self):
        if CFG.read_only:
            return "The phone is in read-only mode."
        if not CFG.edit:
            return "Renaming and deleting are turned off (--no-edit)."
        return ""

    def api_rename(self, rel, new):
        off = self.edit_refused()
        if off:
            return self.send_json({"error": off}, 403)
        full = safe_path(rel)
        if not can_modify(full):
            return self.send_json({"error": "This item can't be renamed."}, 400)
        new = (new or "").strip()
        name = clean_filename(new) if new.strip(". ") else ""
        if not name:
            return self.send_json({"error": "Type a name."}, 400)
        dest = os.path.join(os.path.dirname(full), name)
        if os.path.basename(full) == name:
            return self.send_json({"ok": True, "name": name, "path": rel_of(dest)})
        if os.path.lexists(dest) and os.path.normcase(dest) != os.path.normcase(full):
            return self.send_json({"error": f"“{name}” already exists here."}, 409)
        try:
            os.rename(full, dest)
        except OSError as e:
            return self.send_json({"error": f"Couldn't rename: {e.strerror or e}"}, 500)
        self.note(f"✏️   {rel_of(full)}  →  {name}")
        self.send_json({"ok": True, "name": name, "path": rel_of(dest)})

    def api_delete(self, rels):
        off = self.edit_refused()
        if off:
            return self.send_json({"error": off}, 403)
        done, failed = 0, []
        for r in rels:
            full = safe_path(r)
            if not can_modify(full):
                failed.append(r)
                continue
            try:
                remove_path(full)
                done += 1
                self.note(f"🗑   deleted {rel_of(full)}")
            except OSError:
                failed.append(r)
        if not done:
            return self.send_json({"error": ("Couldn't delete " + ", ".join(failed)) if failed
                                   else "Nothing selected"}, 400)
        self.send_json({"ok": True, "deleted": done, "failed": failed})

    # ---- upload (raw body streamed straight to disk; no multipart parsing, no RAM limits)
    def handle_upload(self, q):
        def refuse(status, msg):
            self.close_connection = True                  # body not read: drop the connection
            return self.send_json({"error": msg}, status)

        if CFG.read_only:
            return refuse(403, "Uploads are turned off (--read-only)")
        folder = safe_path(q.get("dir", [""])[0])
        if folder is None and CFG.shares and not q.get("dir", [""])[0].strip("/"):
            return refuse(400, "Open one of the shared folders to upload into it")
        if not folder or not os.path.isdir(folder):
            return refuse(404, "Folder not found")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return refuse(411, "Content-Length required")
        name = clean_filename(urllib.parse.unquote(self.headers.get("X-Filename", "")) or "upload")
        try:
            if shutil.disk_usage(folder).free < length + 50 * 1024 * 1024:
                return refuse(507, "Not enough free space on the phone")
        except OSError:
            pass

        tmp = os.path.join(folder, f".{name}.{secrets.token_hex(3)}.part")
        tid, ok = TRANSFERS.start(name, length, up=True), False
        try:
            with open(tmp, "wb") as f:
                left = length
                while left > 0:
                    buf = self.rfile.read(min(CHUNK, left))
                    if not buf:
                        raise ConnectionError("client went away")
                    f.write(buf)
                    left -= len(buf)
                    TRANSFERS.add(tid, len(buf))
            final = unique_path(folder, name)
            os.replace(tmp, final)
            try:
                mtime = int(self.headers.get("X-Mtime", "0")) / 1000
                if mtime > 0:
                    os.utime(final, (mtime, mtime))       # keep the photo's original date
            except (ValueError, OSError):
                pass
            ok = True
        except PermissionError:
            return refuse(403, "No permission to write in this folder")
        except (ConnectionError, TimeoutError, socket.timeout, OSError) as e:
            self.close_connection = True
            self.note(f"✖  upload {name} failed: {e}")
            return
        finally:
            TRANSFERS.end(tid, ok)
            if not ok and os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        self.note(f"⬆  {rel_of(final)}  ({human(length)})")
        self.send_json({"ok": True, "name": os.path.basename(final)})


# sendfile is fast but some emulated/32-bit systems (iSH) handle large offsets badly
USE_SENDFILE = hasattr(os, "sendfile") and sys.maxsize > 2 ** 32 and not os.path.exists("/proc/ish")

DISCONNECT_ERRNOS = {errno.ECONNRESET, errno.EPIPE, errno.ENOTCONN, errno.ECONNABORTED,
                     errno.ETIMEDOUT, errno.ESHUTDOWN}


def is_disconnect(e):
    """The browser went away (Safari opens spare connections and drops them; iSH reports
    that as ENOTCONN). Nothing to report."""
    return isinstance(e, (ConnectionError, TimeoutError, socket.timeout)) or \
        (isinstance(e, OSError) and e.errno in DISCONNECT_ERRNOS)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def handle_error(self, request, client_address):
        if is_disconnect(sys.exc_info()[1]):
            return
        super().handle_error(request, client_address)


# =========================================================================== web assets

ICON_PNG = base64.b64decode((
    "iVBORw0KGgoAAAANSUhEUgAAAgAAAAIACAIAAAB7GkOtAAAt7UlEQVR42u3de5AsZ33e8ed9u2dmL+cmCWQbV2IhDkbSCReV"
    "JLAQSEJYsmRVgKRIIDhcJAE2kCBSEBNXEidlp1QuKByEkSEFSIaAbSrBxjIGmYsRAkkm4mIC4uIKcoWqYATSOTqX3Z1Ld7/5"
    "Y2bP7uxOT/fM9Fz2fb9PnXIB3tM7u6f783vft/v9tVn57UxFMVKpr3Ea5VCu4GtcFR9p8KHcSMfZ+WVuko+06y+7yX60/EOZ"
    "wu80/Nu5Kj5S71CumuNs+2ClD1VwUhqnqZ3/bqLzdqLz3w09/zXN89+N9rGrPP/dpD/a+Oe/M0Vn7NTOfzfJP67VDDOrs3+a"
    "H9tVUZBKXJlz/hdxc/ttV6q/Jtef85/z39vzX4oZ+zP2Z+zP2J+xf2hj/+75b6sqSoujv0ror8XTf2q/fze3sY9z8xv7uNmN"
    "/RdM/wrPsVnqP+PTrCr9J4RxgvPfVTL3tTOYRM9Yf1PisjSLp39Vk2gzW/1NicuyguHPPPQf6/yfv/7VT6Nnov+457+rbBox"
    "lv6zmEZPTf9hBQD90R/90R/9PdY/twCgP/qjP/qjv9/6Dy4A6I/+6I/+6O+9/gMKAPqjP/qjP/qHoP/OAoD+6I/+6I/+geiv"
    "0/sAyl786I/+6I/+6O+F/qPtA0B/9Ed/9Ed/b/SXFDP2R3/0R3/0D1D/sjMA9Ed/9Ed/9PdMfxX2AkJ/9Ed/9Ed///Q3ZWYA"
    "6I/+6I/+6O/f2L9ELyD0R3/0R3/0905/U9wLCP3RH/3RH/391T+/FxD6oz/6oz/6e61/Ti8g9Ed/9Ed/9Pdd/0G9gNAf/dEf"
    "/dE/AP139QJCf/RHf/RH/zD0l1y8sO/1RX/0R3/0R//p6b9tBoD+6I/+6I/+IemvEXoBoT/6oz/6o79H+kuKGfujP/qjP/oH"
    "qH+5XkDoj/7oj/7o75f+pkwBQH/0R3/0R3//xv7d/2bRH/3RH/3RPyj9TeESEPqjP/qjP/p7qL8r7AWE/uiP/uiP/l7rn9ML"
    "CP3RH/3RH/19139QLyD0R3/0R3/0D0D/Xb2A0B/90R/90T8M/fsKAPqjP/qjP/qHo/9WAUB/9Ed/9Ef/oPTvFQD0R3/0R3/0"
    "D01/SRb90R/90R/9A9R/+z0A9Ed/9Ed/9A9IfzO8FQT6oz/6oz/6+6q/pJixP/qjP/qjf4D6D2sGh/7oj/7oj/4e61/UCwj9"
    "0R/90R/9PdV/aC8g9Ed/9Ed/9PdX//xeQOiP/uiP/ujvtf45vYDQH/3RH/3R33f9B/UCQn/0R3/0R/8A9N/VCwj90R/90R/9"
    "w9C/vxcQ+qM/+qM/+gej/7ZeQOiP/uiP/ugfkv6bS0Doj/7oj/7oH5j+RrLoj/7oj/7oH6D+Gt4MDv3RH/3RH/191V+usBcQ"
    "+qM/+qM/+vuof1EvIPRHf/RHf/T3VP+hvYDQH/3RH/3R31/983sBoT/6oz/6o7/X+uf0AkJ/9Ed/9Ed/3/Uf1AsI/dEf/dEf"
    "/QPQf1cvIPRHf/RHf/QPQ//+XkDoj/7oj/7oH4z+23oBoT/6oz/6o39I+hfsBEZ/9Ed/9Ed/X/U3chb90R/90R/9A9S/eAaA"
    "/uiP/uiP/l7qX64ZHPqjP/qjP/p7p/+wAoD+6I/+6I/+Hutf1AwO/dEf/dEf/T3Vf2gzOPRHf/RHf/T3V//8ZnDoj/7oj/7o"
    "77X+Oc3g0B/90R/90d93/SXFO78T+qM/+qM/+geg/64lIPRHf/RHf/QPQ39JMWN/9Ed/9Ef/APXfNgNAf/RHf/RH/5D037oH"
    "gP7oj/7oj/7h6G96BYCxP/qjP/qjf2Bj/4H7ANAf/dEf/dHfc/3NoCUg9Ed/9Ed/9A9Df9c3A0B/9Ed/9Ef/UMb+uTeB0R/9"
    "0R/90d/vsf/pAsDYH/3RH/3RPzj9c3oBoT/6oz/6o7/v+g/qBYT+6I/+6I/+Aehf/E5g9Ed/9Ed/9PdS//5eQOiP/uiP/ugf"
    "jP5lZwDoj/7oj/7o75n+eb2A0B/90R/90d9n/U2ZGQD6oz/6oz/6+zf2L14CQn/0R3/0R3//9DeFBQD90R/90R/9PdY/twCg"
    "P/qjP/qjv9/6Dy4A6I/+6I/+6O+9/gMKAPqjP/qjP/qHoP/QXkDoj/7oj/7o76/+fQUA/dEf/dEf/cPRf6sAoD/6oz/6o39Q"
    "+vcKAPqjP/qjP/qHpr8ki/7oj/7oj/4B6t9/Exj90R/90R/9g9HfbBUA9Ed/9Ed/9A9J/80ZAPqjP/qjP/oHpr8ki/7oj/7o"
    "j/4B6l+uFxD6oz/6oz/6e6e/nLPoj/7oj/7oH6D+Rb2A0B/90R/90d9T/Yf2AkJ/9Ed/9Ed/f/XP7wWE/uiP/uiP/l7rn9ML"
    "CP3RH/3RH/19139QLyD0R3/0R3/0D0D/Xb2A0B/90R/90T8M/Ye9FB790R/90R/9PdbfFBYA9Ed/9Ed/9PdS/4IZAPqjP/qj"
    "P/r7qv+wAoD+6I/+6I/+Hus/pBcQ+qM/+qM/+vus/+ACgP7oj/7oj/7e6z+wFxD6oz/6oz/6+6//7l5A6I/+6I/+6B+E/jt6"
    "AaE/+qM/+qN/KPpv7wWE/uiP/uiP/gHpn98LCP3RH/3RH/291l9SzNgf/dEf/dE/QP0HPQaK/uiP/uiP/gHov6sXEPqjP/qj"
    "P/qHoX//DAD90R/90R/9g9F/WwFAf/RHf/RH/5D03ywA6I/+6I/+6B+Y/pIs+qM/+qM/+geof14zOPRHf/RHf/T3XH+5Ac3g"
    "0B/90R/90d9//Xc3g0N/9Ed/9Ef/IPSXFE9KLfqjP/qjP/rvQf1V+FJ49Ed/9Ed/9PdS/24vIPRHf/RHf/QPTv+yMwD0R3/0"
    "R3/090z/rXsA6I/+6I/+6B+O/qbMDAD90R/90R/9/Rv7Fy8BoT/6oz/6o79/+pvCAoD+6I/+6I/+HuufWwDQH/3RH/3R32/9"
    "S/cCQn/0R3/0R3+/9B9QANAf/dEf/dE/BP1L9AJCf/RHf/RHfx/1V0EvIPRHf/RHf/T3VH/JWZU4ydAf/dEf/dHfM/3zewGh"
    "P/qjP/qjv9f657SCQP9Z6W8GfUXvUGbY9yz1sbcfwYx/nN5Pd/popoqzP/+DjfMvO/BoY3uE/ugfhv6DCgD6T19/YxQZSWol"
    "jP2nNfaPrWqR0kyZQ3/0R//B13WM/jPQ32z+3zhSkqqT6NGmM0Y/e8hY0/9lbmZnv8rNIlyhyVXp3/9lJU+Z3Ca3xzfcIyfd"
    "SsMs1VSL5KQsQ3/0R/+8bqDoP82xf2TVSvTIKXdg2fzUfv2rq+L9Db30mXE9Gv5ZR3Gwysz3W090sWWZrNXX/i574PvZ3/4o"
    "u+9v02NrLrJm/5KMUZrlPfOG/ugfiv5bqxFn/2YH/aeqf2yVpjq24Z70ePOiZ0RX/Ly96Ofsal1kNnnkpPuTB5IHvp999puJ"
    "k85YMZ0U/dEf/fMLAPpXpX/N6uiaDi7rjc+PXnVpfGil978nmSRFZprjbKeQ013zibdNsL743fR9f9X5y2+kZx80RtvuDaA/"
    "+gepvyRz9n/sMPafhv7WyBodXXNXnWff9Pz4OYdt130rGTu35ZUQK4FT6hQZGSPn9O5Pd973uc5GRyt1pZkkN3T0g/7o763+"
    "AwoA+lelf5Zpve2uf1p0+ytqxqiTKo5wf57prv5bq3u+k/6bD7WOb2i1rrT/ISH0R/9w9B/eCwj9x9VfypzSzH34pvodr6w5"
    "Kc1UQ/95J7KyVkmqy8+P7v7N5aufao+tZdvXiNAf/QPS30luswAY9K/uiU9rtdZ0H7yhfs0FNs1kjSILv4uSOFKaaf+yue2G"
    "pcvPj46vu24NQH/0D2rsP+SFMOg/wTM/kR495V50YXTVeTZJZaF/IacC3X+aN19fjyOTpLIG/dE/rLH/6cVqxv5VPvHZvev7"
    "nl+pJakiln0Wex5w4ROjD/xqY62F/ugfkv75MwD0H//st1KaaX/D/Lvr4tjKGPRf9HlAmuny8+N/fFG01hy2TIf+6O+l/jsK"
    "APpPttc30tE19+Zrokt+ziYp6/57INbIOb3tZY2zD5lWImPQH/1D0b+79mPRv5Kz30itjp70ePPyX4gzpyhC1z2QbmeIRs28"
    "4vJ4o+2sQX/0D2XsP+QmMPqPfPZHkR5bd//kwujQsrKMxZ+9tBBkjP7Fs2sHV2yS9k0C0B/9fdXfbCsAbrSew+g/6COlmQ4s"
    "68qn2F4jfrJ3JgFZpn1L5lmH7fq2SQD6o7/3+ufOANB/tP7+UifRzxw0l55rJR793GPJnOJIzz0v6mzOANAf/UPQf3ABQP9R"
    "f7Qo0omme/FFkZGSlPWfvbcKJOn6C+OfPmTbnfw9AeiP/n7pP6AAoP94P5oxOrDEkz97OMt1LdfzrmX0R38P9R/eCwj9y77X"
    "t9XRzx4yL7kk7s4GiPbabYAk1VLdvPhZ8amWG1DF0R/9fdS/rwCg/yQ/mjVairF0b5eBejzoikZ/9PdU/60CgP6a+CNlYb+A"
    "RV68OQD90T8c/XsFAP0n15/4+VIx9Ed/f/XvNYNDf/Qn6I/+oemfvxMY/VXpRUvQH/3Rf8H0N4MLAPqP9Hs0Mi70N7CjP/qj"
    "/57Tf9AMAP2ncyER9Ed/9F8o/SXF6I/+ZPebktAf/b3Xv38GgP7jXUgs/3sX9Ef/EPTfNgNAf8b+RDJG1iib/BXBporzf/NQ"
    "1TyG4GTKfaYR9DdVUOvyO3Cg/zT13ywA6D+J/k7cApYvbUGTtPeHsf8sx/71uNeHNc0k1/fN0H96+kuK0Z+xP+lmqaZDK+bA"
    "skmy3JPSlLhmqxqw79LfzE9/Mz39M6cfHc0yJ2u0umR6PTnUfbES+k9R/76bwOg/1oVENfAhcSRJL7+i/pLLasbwrzrTdFL9"
    "2b3tdqI005/d22529OPHsjjSviVFVmlWuECE/uMvV8boj/6km3qsesw9/Tnkldc0ev/h6vpGW39+f/tr/ye55xudVkf7V0w9"
    "VpYNvtjQf8KbVTH6oz8puvbJdJNmvTvwyw2z3NArr2m88prG/d/uPPC99K4H2v/34ezgqunOBtC/Qv0lxeiP/mT7U0BEc1qC"
    "O81J5mStLr2gdukFtVde0/if97Ruv6t1fM2dsd90kv5rFv0n0F+5vYDQf0T9cYOQSgqwMYqsjJRlSlIdXDU3Xbf0ztevPvtI"
    "/KOjrvuc7lRaeIWnvylTANAf/QmZfaxVHMlJSapLnhK/5+Z9b/lnS8ao1VZk+7Zto/+4b/Z1Fv0n1591A0Kmtys7jpRlck6v"
    "uX7pba9Z2bdi1ptuyPu30b+k/gVLQOhfRn9rlKRKM+YBhExxNmCtklTPPlL78/+y/8qn1x494Wox+k+k/7ACgP4l9W9nMsa9"
    "62X1lboyRxkgRNO7V5xm2rds3varq9deUvvJY+703WP0H0P/3AKA/qVWfqTUKUvdh25qXHWedSp7e4oQMl4iq8zJGL39davX"
    "XlI7drJXAwz6j67/4AKA/iXv+lqrtab74E2NK59ikxT9CZlF7GaDiLf/2uqlR+LjazvnAehfUv8BBQD9S+ofR3r0lHvRhdHz"
    "zrNJqpKnICGkmhqQyVq9/oVL9cikafGDGOg/8INa9B9D/8jq2Jq76rzotn9ZT1NF6E/IbBNFSjM9/UnxO//1ylrTof8Y+m8V"
    "AIP+ozzvnzntXzJvvS6Obdl27YSQyu8HpKmefaR27SX1jZbyHgxF/yGQ2vK9UdC/m1qsh4+7N/1ifPE5NkkVWa5EQjSvx0Od"
    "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"
    "DKtFuu97qTE8kU3IwhUASd99qPPjo2kc7yYE/Qfv97LoX0Z/SWmq/Uvms99I7v9eYi2TAEK0aPvsPvTx9XZn9/gM/XN3+1r0"
    "L6N/r1patTvuvu+mRf+yhJCZDv+t1XrTfef7ycqy6b820X9YrweL/iX17z4LdGDFfOIryfF1N2pLL0KIpnbv1zl94vMbx09l"
    "Ud+Fif4FnX4s+pfUv/ufGzX93cPZR+/tWMMqECGLMvxvddyffqa5tGTRf6QO/xb9RzpUmumMfeb3P9X++kNpHFEDCJl/ATBG"
    "b3//qUeOZfWt27/oX6rLp0X/kQ7Vfdrs1IZ711+0N1qu+3ZDQojmtPhjjL78v9ufu7+1smw2n/5E/7I9nu1YZAeqvzYfBzpr"
    "v/nM3yQf+kKHSQAh8138aSfulveebDQMKz9jvN3LSm7Id0P/gV/TSXT2IfPf/rL9xW8nEY+EEjIP/bNMzZa75b0nT627Wm/x"
    "B/1He7+LZew/xqGcZIyaHb3lD1rtxEVWGTWAkBkmTRVF+pPPbHzyC83Vle7iD/qP+nav/AKA/qZo8XG1rlMb7i1/0OouRGbc"
    "DCBkVvrHsb7yrfZH7tw4+6woTdF/HP0LewGh/9CzMNNKQ594oPPG92+4zf+FEDLVdBJFkb7yrfZv/O6J7is6nEP/cfQfXADQ"
    "v/xHSjOdfcj8xVeTN75vwxpxP4AQTXPd3znVYj3wzfZv/O6JyJp6Df3H119S9LjL/j36j6e/NteC9i+bb/4g+/pD2RPOtP/g"
    "cba7FsQb5AmpMGkma5U5feTO9ds+suacqdWUZeg/vv55vYDQf7SPlKQ6c5+577vJTb+3cfe3Emtk2CdMSKUD/8jq1Lr7rdtO"
    "vOu/rzkpjtF/Uv0lmfP+7Rr6V/CRpNgqSbXWdNddVPutlzUOrJjuiWusmAwQMvaznlEkSX/9N+3fed/Jk2tudcWkiRx3fSfW"
    "f6sAoP+E+nePZoyMtNHWwRVzy8sbVz413pq9GhaFCCnnvuQymc1L5uSae8cdJ+/+X+1GTbUaT3xWpn+vAKB/Jfqf/prIqtVx"
    "SapLz4tuvLr+9HOi1SVzerHodCWgHhCyA4ksk4yizZXpYyeyT93T/Phnm48cy5aXzOZXon81+ksy528uAaF/Jfr3vt44I53Y"
    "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"
    "TkSuQmCC"
))
MANIFEST = json.dumps({
    "name": "Phone Share", "short_name": "Phone Share", "start_url": "/", "scope": "/",
    "display": "standalone", "background_color": "#0b0b0f", "theme_color": "#0b0b0f",
    "icons": [{"src": "/icon.png", "sizes": "512x512", "type": "image/png", "purpose": "any"}],
}).encode()

LOGIN_HTML = r"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0b0b0f"><title>Phone Share</title>
<link rel="apple-touch-icon" href="/apple-touch-icon.png"><link rel="manifest" href="/manifest.webmanifest">
<style>
:root{--bg:#0b0b0f;--card:#1c1c22;--txt:#f2f2f7;--mut:#8e8e99}
@media (prefers-color-scheme:light){:root{--bg:#f2f2f7;--card:#fff;--txt:#111;--mut:#6b6b76}}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:var(--bg);color:var(--txt);font:16px -apple-system,system-ui,sans-serif}
form{background:var(--card);padding:28px 24px;border-radius:22px;text-align:center;width:min(86vw,320px)}
img{width:64px;height:64px;border-radius:15px}h1{font-size:20px;margin:10px 0 4px}p{color:var(--mut);margin:0 0 18px;font-size:14px}
input{width:100%;box-sizing:border-box;font-size:28px;letter-spacing:10px;text-align:center;padding:12px;
border-radius:12px;border:0;background:var(--bg);color:var(--txt)}
button{margin-top:14px;width:100%;font:600 17px -apple-system,system-ui;padding:13px;border:0;border-radius:12px;
background:#0a84ff;color:#fff}.err{color:#ff453a;min-height:20px;margin-top:10px;font-size:14px}
</style></head><body>
<form method="post" action="/login"><img src="/icon.png" alt=""><h1>Phone Share</h1>
<p>Enter the PIN shown in Termux</p>
<input name="pin" inputmode="numeric" autocomplete="one-time-code" autofocus>
<button>Open</button><div class="err">__MSG__</div></form></body></html>"""

APP_HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0b0b0f"><meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent"><meta name="apple-mobile-web-app-title" content="Phone Share">
<link rel="apple-touch-icon" href="/apple-touch-icon.png"><link rel="manifest" href="/manifest.webmanifest">
<title>Phone Share</title>
<style>
:root{--bg:#0b0b0f;--card:#16161c;--card2:#22222a;--line:#24242c;--txt:#f2f2f7;--mut:#8e8e99;--acc:#0a84ff;--sel:#0a84ff2e;--ok:#30d158;--bad:#ff453a}
@media (prefers-color-scheme:light){:root{--bg:#f2f2f7;--card:#fff;--card2:#e5e5ea;--line:#dcdce2;--txt:#111;--mut:#6b6b76;--sel:#0a84ff1f}}
[hidden]{display:none!important}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.35 -apple-system,BlinkMacSystemFont,system-ui,sans-serif}
body.noscroll{overflow:hidden}
header{position:sticky;top:0;z-index:5;padding:calc(env(safe-area-inset-top) + 10px) 12px 10px;
background:color-mix(in srgb,var(--bg) 80%,transparent);-webkit-backdrop-filter:blur(20px);backdrop-filter:blur(20px);border-bottom:1px solid var(--line)}
.row{display:flex;gap:8px;align-items:center}.row+.row{margin-top:10px}
#crumbs{flex:1;min-width:0;display:flex;gap:6px;align-items:center;overflow-x:auto;white-space:nowrap;scrollbar-width:none;font-weight:700;font-size:18px}
#crumbs::-webkit-scrollbar{display:none}#crumbs a{color:var(--acc);text-decoration:none}
#crumbs .sep{color:var(--mut);font-weight:400}#crumbs .tag{font-size:12px;font-weight:600;background:var(--acc);color:#fff;border-radius:6px;padding:2px 6px}
button,select,.btn{font:inherit;border:0;border-radius:10px;padding:8px 12px;background:var(--card2);color:var(--txt);text-decoration:none;cursor:pointer;white-space:nowrap}
button:disabled{opacity:.4}.primary{background:var(--acc);color:#fff;font-weight:600}
.ghost{background:transparent;color:var(--acc);font-weight:600;padding:8px 6px}
.icon{width:38px;height:38px;padding:0;display:inline-flex;align-items:center;justify-content:center;font-size:17px}
input[type=search]{flex:1;min-width:0;font:inherit;font-size:16px;padding:8px 12px;border-radius:10px;border:0;background:var(--card2);color:var(--txt);outline:none;height:38px}
main{padding:8px 8px calc(110px + env(safe-area-inset-bottom))}
.it{-webkit-touch-callout:none;-webkit-user-select:none;user-select:none;cursor:pointer}
.th{position:relative;display:flex;align-items:center;justify-content:center;background:var(--card2);overflow:hidden;flex:none}
.th img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.nm{flex:1;min-width:0}.t1{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.t2{color:var(--mut);font-size:12.5px;margin-top:2px}
.list .it{display:flex;align-items:center;gap:12px;padding:8px;border-radius:12px}
.list .it+.it{border-top:1px solid var(--line)}
.list .th{width:46px;height:46px;border-radius:9px;font-size:24px}.list .chev{color:var(--mut);font-size:20px}
.list .badge{display:none}
.grid,.tl{display:grid;grid-template-columns:repeat(auto-fill,minmax(105px,1fr));gap:6px}
.tl{grid-template-columns:repeat(auto-fill,minmax(88px,1fr));gap:3px}
.grid .it,.tl .it{position:relative;display:flex;flex-direction:column;gap:4px}
.grid .it{padding-bottom:4px}.grid .th{width:100%;aspect-ratio:1;border-radius:10px;font-size:40px}
.tl .th{width:100%;aspect-ratio:1;border-radius:4px;font-size:30px}.tl .nm,.tl .chev{display:none}
.grid .t1{font-size:12px;white-space:normal;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;padding:0 2px}
.grid .t2,.grid .chev{display:none}
.sec{grid-column:1/-1;position:sticky;top:var(--hh,110px);z-index:2;padding:14px 4px 6px;font-weight:700;font-size:17px;
background:linear-gradient(var(--bg) 70%,transparent)}.sec span{color:var(--mut);font-weight:500;font-size:13px;margin-left:6px}
.badge{position:absolute;right:5px;bottom:5px;background:#000b;color:#fff;font-size:10.5px;font-weight:600;border-radius:6px;padding:2px 5px;z-index:1}
.ck{display:none;width:24px;height:24px;border-radius:50%;border:2px solid var(--mut);flex:none;align-items:center;justify-content:center;color:#fff;font-size:13px;font-weight:700}
.selecting .ck{display:flex}
.grid .ck,.tl .ck{position:absolute;top:6px;left:6px;z-index:2;border-color:#fff;background:#0005}
.it.on .ck{background:var(--acc);border-color:var(--acc)}.it.on .ck::after{content:"✓"}
.list .it.on{background:var(--sel)}.grid .it.on .th,.tl .it.on .th{outline:3px solid var(--acc);outline-offset:-3px}
.empty{grid-column:1/-1;text-align:center;color:var(--mut);padding:70px 20px;font-size:15px}.empty div{font-size:48px;margin-bottom:8px}
.more{grid-column:1/-1;height:40px}
.bar{position:fixed;left:0;right:0;bottom:0;z-index:6;display:flex;gap:8px;align-items:center;
padding:10px 12px calc(10px + env(safe-area-inset-bottom));background:color-mix(in srgb,var(--bg) 82%,transparent);
-webkit-backdrop-filter:blur(20px);backdrop-filter:blur(20px);border-top:1px solid var(--line)}
.bar[hidden]{display:none}#selInfo{flex:1;min-width:0;font-size:13.5px;color:var(--mut)}
#up{flex-direction:column;align-items:stretch;gap:6px}#up .top{display:flex;gap:8px;align-items:center}
#upTxt{flex:1;min-width:0;font-size:13.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.prog{height:6px;border-radius:3px;background:var(--card2);overflow:hidden}.prog div{height:100%;width:0;background:var(--acc);transition:width .2s}
#upSub{font-size:12px;color:var(--mut)}
#menu{position:fixed;z-index:30;right:10px;min-width:230px;background:var(--card);border-radius:14px;box-shadow:0 10px 40px #0008;padding:6px;border:1px solid var(--line)}
#menu[hidden]{display:none}#menu button{display:flex;width:100%;gap:10px;background:transparent;text-align:left;padding:10px 12px;border-radius:9px}
#menu button:active{background:var(--card2)}#menu .lbl{font-size:12px;color:var(--mut);padding:8px 12px 2px}
#menu .on::after{content:"✓";margin-left:auto;color:var(--acc);font-weight:700}#menu hr{border:0;border-top:1px solid var(--line);margin:4px 6px}
#scrim{position:fixed;inset:0;z-index:29}#scrim[hidden]{display:none}
#toast{position:fixed;left:50%;bottom:calc(110px + env(safe-area-inset-bottom));transform:translateX(-50%);background:#2c2c34;color:#fff;
padding:10px 16px;border-radius:14px;opacity:0;transition:opacity .2s;pointer-events:none;z-index:40;font-size:14px;max-width:90vw;text-align:center}
#toast.show{opacity:1}
#viewer{position:fixed;inset:0;z-index:20;background:#000;color:#fff;display:flex;flex-direction:column}
#viewer[hidden]{display:none}
.vtop{display:flex;align-items:center;gap:8px;padding:calc(env(safe-area-inset-top) + 8px) 10px 8px}
#vTitle{flex:1;min-width:0;text-align:center;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#viewer button,#viewer .btn{background:#ffffff24;color:#fff}
#vStage{flex:1;min-height:0;position:relative;display:flex}
#vBody{flex:1;min-width:0;display:flex;align-items:center;justify-content:center;overflow:hidden}
#vBody img,#vBody video{max-width:100%;max-height:100%;object-fit:contain}#vBody video{width:100%;height:100%;background:#000}
#vBody pre{align-self:stretch;flex:1;margin:0;padding:14px;overflow:auto;white-space:pre-wrap;word-break:break-word;font:13px/1.5 ui-monospace,Menlo,monospace;background:#0e0e12;color:#ddd;-webkit-user-select:text;user-select:text}
.nav{position:absolute;top:50%;transform:translateY(-50%);width:42px;height:64px;padding:0!important;font-size:30px;z-index:3;border-radius:12px}
#vPrev{left:6px}#vNext{right:6px}.nav[hidden]{display:none}
.vbot{display:flex;gap:8px;justify-content:center;align-items:center;flex-wrap:wrap;padding:10px 10px calc(12px + env(safe-area-inset-bottom))}
.vinfo{color:#999;font-size:13px;width:100%;text-align:center}
.msg{text-align:center;color:#bbb;padding:24px;line-height:1.5;max-width:420px}.msg .big{font-size:72px;margin-bottom:6px}
.msg .prog{margin:14px auto 0;width:220px}
#tList{padding:8px 8px calc(40px + env(safe-area-inset-bottom))}
.tcard{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:12px;margin-bottom:10px}
.tname{font-weight:600;word-break:break-word}.tsub{color:var(--mut);font-size:12.5px;margin-top:6px}
.tcard .prog{margin-top:10px}.tcard.ok .prog div{background:var(--ok)}.tcard.err .prog div{background:var(--bad)}
.tact{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}.tact button{padding:7px 11px;font-size:14px}
#tUri{flex:1;min-width:0;height:42px;font:inherit;font-size:16px;padding:10px 12px;border-radius:10px;border:0;background:var(--card2);color:var(--txt);outline:none;resize:none}
#tTitle{flex:1;text-align:center;font-weight:700;font-size:18px}
.tnote{color:var(--mut);font-size:12.5px;padding:4px 6px;text-align:center}.tnote a{color:var(--acc)}
#selInfo{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#sheet{position:fixed;inset:0;z-index:50;background:#0009;display:flex;align-items:center;justify-content:center;padding:16px}
.sh{width:100%;max-width:440px;background:var(--card);border-radius:18px;padding:18px 16px 16px;display:flex;flex-direction:column;gap:14px;box-shadow:0 20px 60px #000a}
.shT{font-weight:700;font-size:17px;text-align:center}
.shN{display:flex;align-items:center;background:var(--card2);border-radius:10px;padding:0 12px}
#shName{flex:1;min-width:0;font:inherit;font-size:16px;border:0;background:transparent;color:var(--txt);outline:none;padding:11px 0}
#shExt{color:var(--mut);padding-left:2px}
.tg{display:flex;gap:10px;align-items:flex-start;font-size:14.5px;cursor:pointer}
.tg input{width:20px;height:20px;margin:1px 0 0;accent-color:var(--bad);flex:none}
.tg small{display:block;color:var(--mut);font-size:12.5px;margin-top:2px}
.shB{display:flex;gap:10px}.shB button{flex:1;padding:12px}
</style></head><body>
<header id="hdr">
  <div class="row"><div id="crumbs"></div><button id="torBtn" class="icon" aria-label="Torrents" hidden>🧲</button><button id="upBtn" class="icon" aria-label="Upload here">⬆︎</button><button id="selBtn" class="ghost">Select</button></div>
  <div class="row"><input id="q" type="search" placeholder="Search" autocomplete="off"><button id="viewBtn" class="icon" aria-label="Toggle view">☰</button><button id="menuBtn" class="icon" aria-label="More">⋯</button></div>
</header>
<main id="list"></main>
<footer id="selbar" class="bar" hidden><span id="selInfo"></span><button id="selAll">All</button><button id="renBtn" class="icon" aria-label="Rename">✏️</button><button id="delBtn" class="icon" aria-label="Delete">🗑</button><button id="zipBtn" class="primary">Download</button></footer>
<footer id="up" class="bar" hidden><div class="top"><span id="upTxt"></span><button id="upCancel">Cancel</button></div><div class="prog"><div id="upBar"></div></div><div id="upSub"></div></footer>
<section id="tor" hidden>
  <header><div class="row"><button id="tBack" class="ghost">‹ Files</button><div id="tTitle">Torrents</div><button id="tFileBtn" class="icon" aria-label="Add a .torrent file">📄</button></div>
  <div class="row"><textarea id="tUri" rows="1" placeholder="Paste a magnet link or URL" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false"></textarea><button id="tAdd" class="primary">Add</button></div></header>
  <div id="tList"></div>
</section>
<input id="tFileIn" type="file" hidden>
<div id="scrim" hidden></div><div id="menu" hidden></div>
<div id="viewer" hidden>
  <div class="vtop"><button id="vClose" aria-label="Close">✕</button><div id="vTitle"></div><button id="vDl" aria-label="Download">⬇︎</button></div>
  <div id="vStage"><div id="vBody"></div><button id="vPrev" class="nav">‹</button><button id="vNext" class="nav">›</button></div>
  <div class="vbot" id="vBot"></div>
</div>
<form id="zipForm" method="post" action="/zip" hidden></form>
<div id="sheet" hidden><div class="sh">
  <div class="shT" id="shTitle"></div>
  <div class="shN"><input id="shName" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" enterkeyhint="done"><span id="shExt"></span></div>
  <label class="tg" id="shMoveRow"><input type="checkbox" id="shMove"><span>Move instead of copy<small>Deletes it from __DEV__ once it has fully downloaded to the iPhone</small></span></label>
  <div class="shB"><button id="shCancel">Cancel</button><button id="shGo" class="primary"></button></div>
</div></div>
<input id="fileIn" type="file" multiple hidden>
<div id="toast"></div>
<script>
const DEV="__DEV__",TOKEN="__TOKEN__",READONLY=!!"__RO__",TOR=!!"__TOR__",ED=!!"__ED__";
const $=s=>document.querySelector(s);
const store={get(k,d){try{const v=localStorage.getItem(k);return v===null?d:v}catch(e){return d}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};
const S={canUp:!READONLY,path:'',mode:'files',items:[],view:store.get('view','grid'),sort:store.get('sort','name'),q:'',selecting:false,sel:new Set()};
const ICON={dir:'📁',image:'🖼️',video:'🎬',audio:'🎵',pdf:'📕',text:'📝',archive:'🗜️',other:'📄'};
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const enc=p=>p.split('/').map(encodeURIComponent).join('/');
const join=(a,b)=>a?a+'/'+b:b;
const relOf=it=>it.r||join(S.path,it.n);
const rawUrl=(rel,dl)=>'/raw/'+enc(rel)+(dl?'?dl=1':'');
const absUrl=rel=>location.origin+'/raw/'+enc(rel)+(TOKEN?'?k='+TOKEN:'');
const extOf=n=>n.includes('.')?n.split('.').pop().toLowerCase():'';
function human(n){const u=['B','KB','MB','GB','TB'];let i=0;while(n>=1024&&i<u.length-1){n/=1024;i++}return (i?n.toFixed(n<10?1:0):n)+' '+u[i]}
const fmtDate=t=>new Date(t*1000).toLocaleDateString(undefined,{year:'numeric',month:'short',day:'numeric'});
function toast(m,ms){const t=$('#toast');t.textContent=m;t.classList.add('show');clearTimeout(toast.h);toast.h=setTimeout(()=>t.classList.remove('show'),ms||2400)}
$('#upBtn').hidden=READONLY;
if(TOR)$('#torBtn').hidden=false;
$('#renBtn').hidden=$('#delBtn').hidden=!ED;

/* ---------- loading & routing:  #/path   or  #/path?photos ---------- */
let loadSeq=0;
async function load(path,mode){
  const seq=++loadSeq;
  if(mode==='photos'){$('#list').className='';$('#list').innerHTML='<div class="empty"><div>⏳</div>Collecting photos & videos…</div>'}
  let r;
  try{r=await fetch((mode==='photos'?'/api/media':'/api/list')+'?p='+encodeURIComponent(path),{cache:'no-store'})}
  catch(e){toast('Phone not reachable – is the server running?');return}
  if(seq!==loadSeq)return;
  if(r.status===401){location.href='/';return}
  if(!r.ok){toast(r.status===403?'No permission for this folder':'Folder not found');return}
  const d=await r.json();
  S.path=d.path;S.mode=mode;S.items=d.items;S.canUp=!READONLY&&!!d.up;$('#upBtn').hidden=!S.canUp;S.sel.clear();S.q='';$('#q').value='';
  if(d.truncated)toast('Showing the first '+d.items.length+' items');
  render();scrollTo(0,0);
}
function hashFor(path,mode){return '#/'+enc(path)+(mode==='photos'?'?photos':'')}
function go(path,mode){const h=hashFor(path,mode||'files');if(location.hash===h)load(path,mode||'files');else location.hash=h}
function route(){
  if(location.hash.startsWith('#torrents')){const m=location.hash.match(/[?&]add=([^&]*)/);let pre='';
    if(m)try{pre=decodeURIComponent(m[1])}catch(e){}openTor(pre);return}
  closeTor();let h=location.hash.replace(/^#\/?/,''),mode='files';
  if(h.endsWith('?photos')){mode='photos';h=h.slice(0,-7)}
  try{h=decodeURIComponent(h)}catch(e){}load(h,mode)}
addEventListener('hashchange',route);

/* ---------- rendering (incremental, so huge folders stay fast) ---------- */
function visible(){
  const q=S.q.trim().toLowerCase();
  let a=S.items.filter(it=>!q||it.n.toLowerCase().includes(q));
  if(S.mode==='photos')return a;  // already newest first
  const nat=(x,y)=>x.n.localeCompare(y.n,undefined,{numeric:true,sensitivity:'base'});
  const cmp={name:nat,new:(x,y)=>y.m-x.m||nat(x,y),old:(x,y)=>x.m-y.m||nat(x,y),
    big:(x,y)=>y.s-x.s||nat(x,y),type:(x,y)=>(x.k||'').localeCompare(y.k||'')||nat(x,y)}[S.sort]||nat;
  return a.sort((x,y)=>(y.d-x.d)||cmp(x,y));
}
let VIS=[],shown=0,io=null;const BATCH=240;
const monthKey=t=>{const d=new Date(t*1000);return d.getFullYear()*12+d.getMonth()};
const monthName=t=>new Date(t*1000).toLocaleDateString(undefined,{month:'long',year:'numeric'});
function itemHTML(it,i){
  const kind=it.d?'dir':it.k;
  const img=(!it.d&&it.t)?`<img loading="lazy" decoding="async" src="/thumb/${enc(relOf(it))}?v=${it.m}" onerror="this.remove()">`:'';
  const badge=it.d?'':it.k==='video'?'<span class="badge">▶</span>':(it.k!=='image'&&extOf(it.n)&&extOf(it.n).length<6)?`<span class="badge">${esc(extOf(it.n).toUpperCase())}</span>`:'';
  const meta=it.d?'Folder':`${human(it.s)} · ${fmtDate(it.m)}`;
  return `<div class="it${S.sel.has(relOf(it))?' on':''}" data-i="${i}"><span class="ck"></span><div class="th">${ICON[kind]||'📄'}${img}${badge}</div><div class="nm"><div class="t1">${esc(it.n)}</div><div class="t2">${meta}</div></div><span class="chev">${it.d?'›':''}</span></div>`;
}
let counts={};
function renderMore(){
  const L=$('#list'),end=Math.min(VIS.length,shown+BATCH);let h='';
  for(let i=shown;i<end;i++){const it=VIS[i];
    if(S.mode==='photos'&&(i===0||monthKey(VIS[i-1].m)!==monthKey(it.m)))
      h+=`<div class="sec">${esc(monthName(it.m))}<span>${counts[monthKey(it.m)]}</span></div>`;
    h+=itemHTML(it,i)}
  const old=L.querySelector('.more');if(old)old.remove();
  L.insertAdjacentHTML('beforeend',h+(end<VIS.length?'<div class="more"></div>':''));
  shown=end;const m=L.querySelector('.more');if(m)io.observe(m);
}
function render(){
  const parts=S.path?S.path.split('/'):[];
  let c=[parts.length?'<a href="#/">Home</a>':'<span>Home</span>'];
  parts.forEach((p,i)=>{c.push('<span class="sep">›</span>');
    c.push(i===parts.length-1&&S.mode!=='photos'?`<span>${esc(p)}</span>`:`<a href="${hashFor(parts.slice(0,i+1).join('/'),'files')}">${esc(p)}</a>`)});
  if(S.mode==='photos')c.push('<span class="tag">Photos</span>');
  const cr=$('#crumbs');cr.innerHTML=c.join('');cr.scrollLeft=1e6;
  document.title=(parts[parts.length-1]||'Home')+' · Phone Share';
  $('#viewBtn').textContent=S.view==='grid'?'☰':'▦';$('#viewBtn').hidden=S.mode==='photos';
  $('#q').placeholder=S.mode==='photos'?'Search photos & videos':'Search this folder';
  document.documentElement.style.setProperty('--hh',$('#hdr').offsetHeight+'px');
  VIS=visible();counts={};if(S.mode==='photos')for(const it of VIS){const k=monthKey(it.m);counts[k]=(counts[k]||0)+1}
  const L=$('#list');L.className=(S.mode==='photos'?'tl':S.view==='grid'?'grid':'list')+(S.selecting?' selecting':'');
  if(io)io.disconnect();io=new IntersectionObserver(es=>{if(es.some(e=>e.isIntersecting))renderMore()},{rootMargin:'800px'});
  shown=0;L.innerHTML='';
  if(!VIS.length){L.innerHTML=`<div class="empty"><div>${S.q?'🔍':S.mode==='photos'?'🖼️':'📭'}</div>${S.q?'No matches':S.mode==='photos'?'No photos or videos here':'This folder is empty'}</div>`}
  else renderMore();
  updateBar();
}
function updateBar(){
  $('#selBtn').textContent=S.selecting?'Done':'Select';$('#selbar').hidden=!S.selecting||!$('#up').hidden;
  if(!S.selecting)return;
  let n=0,sz=0,dirs=0;for(const it of S.items)if(S.sel.has(relOf(it))){n++;if(it.d)dirs++;else sz+=it.s}
  $('#selInfo').textContent=n?`${n} selected · ${human(sz)}${dirs?` + ${dirs} folder${dirs>1?'s':''}`:''}`:'Tap items to select';
  $('#zipBtn').disabled=$('#delBtn').disabled=!n;$('#renBtn').disabled=n!==1;$('#selAll').textContent=(n&&n>=VIS.length)?'None':'All';
}
function setSelecting(on){S.selecting=on;if(!on)S.sel.clear();render()}

/* ---------- menu ---------- */
function openMenu(){
  const sorts=[['name','Name (A–Z)'],['new','Newest first'],['old','Oldest first'],['big','Largest first'],['type','Type']];
  let h='';
  if(S.mode==='files'){h+='<div class="lbl">Sort by</div>'+sorts.map(([k,l])=>`<button data-sort="${k}" class="${S.sort===k?'on':''}">${l}</button>`).join('')+'<hr>'}
  h+=S.mode==='photos'?'<button data-act="files">📁  Back to folders</button>':'<button data-act="photos">📅  Photos timeline</button>';
  h+='<button data-act="zip">🗜  Download this folder (ZIP)</button>';
  if(S.canUp)h+='<button data-act="upload">⬆︎  Upload files here</button>';
  h+='<button data-act="torrents">🧲  Torrents</button>';
  h+='<button data-act="refresh">↻  Refresh</button>';
  const m=$('#menu');m.innerHTML=h;m.style.top=($('#hdr').offsetHeight+4)+'px';m.hidden=false;$('#scrim').hidden=false;
}
function closeMenu(){$('#menu').hidden=true;$('#scrim').hidden=true}
$('#menuBtn').onclick=openMenu;$('#scrim').onclick=closeMenu;
$('#menu').addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;closeMenu();
  if(b.dataset.sort){S.sort=b.dataset.sort;store.set('sort',S.sort);render();return}
  const a=b.dataset.act;
  if(a==='photos')go(S.path,'photos');else if(a==='files')go(S.path,'files');
  else if(a==='zip')download([{rel:S.path||'.',name:S.path?S.path.split('/').pop():'all-files',dir:true}]);else if(a==='upload')$('#fileIn').click();else if(a==='refresh')load(S.path,S.mode);
  else if(a==='torrents')location.hash='#torrents'});

/* ---------- interactions ---------- */
$('#q').addEventListener('input',e=>{S.q=e.target.value;render()});
$('#viewBtn').onclick=()=>{S.view=S.view==='grid'?'list':'grid';store.set('view',S.view);render()};
$('#selBtn').onclick=()=>setSelecting(!S.selecting);
$('#selAll').onclick=()=>{const all=S.sel.size>=VIS.length;S.sel.clear();if(!all)VIS.forEach(it=>S.sel.add(relOf(it)));render()};
/* ---------- download (choose a name, optionally move) · rename · delete ---------- */
const parentOf=r=>r.includes('/')?r.slice(0,r.lastIndexOf('/')):'';
function splitName(n,isDir){if(isDir)return[n,''];const i=n.lastIndexOf('.');return i>0?[n.slice(0,i),n.slice(i)]:[n,'']}
function sheet({title,value,ext='',button,move=false,selectTo=-1}){return new Promise(res=>{
  const sh=$('#sheet'),inp=$('#shName');
  $('#shTitle').textContent=title;inp.value=value;$('#shExt').textContent=ext;
  $('#shMoveRow').hidden=!move;$('#shMove').checked=false;$('#shGo').textContent=button;$('#shGo').classList.remove('danger');
  $('#shMove').onchange=()=>{$('#shGo').textContent=$('#shMove').checked?'Move to iPhone':button};
  sh.hidden=false;
  if(selectTo>=0)setTimeout(()=>{inp.focus();inp.setSelectionRange(0,selectTo)},60);
  const done=v=>{sh.hidden=true;inp.blur();$('#shGo').onclick=$('#shCancel').onclick=sh.onclick=inp.onkeydown=null;res(v)};
  $('#shGo').onclick=()=>{const n=inp.value.trim();if(!n){inp.focus();return}done({name:n+ext,move:move&&$('#shMove').checked})};
  $('#shCancel').onclick=()=>done(null);sh.onclick=e=>{if(e.target===sh)done(null)};
  inp.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();$('#shGo').click()}};
})}
async function post(url,data){
  const body=new URLSearchParams();for(const[k,v]of Object.entries(data))[].concat(v).forEach(x=>body.append(k,x));
  try{const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body});
    if(r.status===401){location.href='/';return null}
    const j=await r.json().catch(()=>({error:'Error '+r.status}));if(j.error){toast(j.error,4500);return null}return j}
  catch(e){toast('Phone not reachable');return null}}
/* list: [{rel,name,dir}] — one file downloads as itself, anything else as one ZIP */
async function download(list){
  if(!list.length)return;const one=list.length===1&&!list[0].dir;let stem,ext;
  if(one)[stem,ext]=splitName(list[0].name);else{ext='.zip';stem=list.length===1?list[0].name:`${list.length} items`}
  const r=await sheet({title:one?'Download file':'Download as ZIP',value:stem,ext,button:'Download',move:ED});
  if(!r)return;
  if(one)location.href=rawUrl(list[0].rel,1)+'&name='+encodeURIComponent(r.name)+(r.move?'&move=1':'');
  else{const q=new URLSearchParams();list.forEach(x=>q.append('p',x.rel));q.append('name',r.name);
    if(r.move)q.append('move','1');location.href='/zip?'+q}   /* a link (not a form) so Safari can resume it */
  toast(r.move?'Confirm the download in Safari · it leaves '+DEV+' once fully downloaded'
    :one?'Confirm the download in Safari':'Preparing ZIP… confirm the download in Safari',r.move?5000:2600);
  if(r.move){if(S.selecting)setSelecting(false);watchMove(list.map(x=>x.rel))}
}
/* after a "move", watch until the items are gone from the Android phone, then refresh */
let mv=null;
function watchMove(rels){
  clearInterval(mv);const t0=Date.now(),left=new Set(rels.map(r=>r==='.'?'':r));
  async function gone(rel){
    const name=rel.split('/').pop();
    if(rel){const r=await fetch('/api/list?p='+encodeURIComponent(parentOf(rel)),{cache:'no-store'});
      if(r.status===404)return true;if(!r.ok)return false;
      const it=(await r.json()).items.find(i=>i.n===name);if(!it)return true;if(!it.d)return false}
    const r=await fetch('/api/list?p='+encodeURIComponent(rel),{cache:'no-store'});
    return r.status===404||(r.ok&&!(await r.json()).items.length)}
  mv=setInterval(async()=>{
    if(Date.now()-t0>30*60e3){clearInterval(mv);return}
    try{for(const r of[...left])if(await gone(r))left.delete(r)}catch(e){return}
    if(left.size)return;clearInterval(mv);toast('✓ Moved to iPhone · removed from '+DEV,3500);
    if(T.open)return;
    const here=S.path;if(rels.some(r=>r&&r!=='.'&&(here===r||here.startsWith(r+'/'))))go(parentOf(rels[0]));else load(here,S.mode)},4000)}
async function renameItem(rel,name,isDir){
  const [stem]=splitName(name,isDir);
  const r=await sheet({title:'Rename',value:name,button:'Rename',selectTo:stem.length});
  if(!r||r.name===name)return null;
  const j=await post('/api/rename',{p:rel,name:r.name});if(j)toast('✓ Renamed');return j}
async function deleteItems(rels,label){
  if(!confirm(`Delete ${label} from ${DEV}?\n\nThis can't be undone.`))return false;
  const j=await post('/api/delete',{p:rels});if(!j)return false;
  toast(j.failed&&j.failed.length?`Deleted ${j.deleted}, ${j.failed.length} couldn't be deleted`:'🗑 Deleted',3000);return true}
const selected=()=>S.items.filter(it=>S.sel.has(relOf(it)));
$('#zipBtn').onclick=()=>download(selected().map(it=>({rel:relOf(it),name:it.n,dir:!!it.d})));
$('#renBtn').onclick=async()=>{const it=selected()[0];if(!it)return;
  if(await renameItem(relOf(it),it.n,!!it.d)){setSelecting(false);load(S.path,S.mode)}};
$('#delBtn').onclick=async()=>{const its=selected();if(!its.length)return;
  const label=its.length===1?`“${its[0].n}”${its[0].d?' and everything in it':''}`:`${its.length} items`;
  if(await deleteItems(its.map(relOf),label)){setSelecting(false);load(S.path,S.mode)}};
let lp=null,lpFired=false;const L=$('#list');
L.addEventListener('touchstart',e=>{const el=e.target.closest('.it');if(!el)return;lpFired=false;
  lp=setTimeout(()=>{lpFired=true;const it=VIS[+el.dataset.i];S.selecting=true;S.sel.add(relOf(it));
    el.classList.add('on');L.classList.add('selecting');updateBar();if(navigator.vibrate)navigator.vibrate(10)},480)},{passive:true});
['touchend','touchmove','touchcancel'].forEach(t=>L.addEventListener(t,()=>clearTimeout(lp),{passive:true}));
L.addEventListener('contextmenu',e=>{if(e.target.closest('.it'))e.preventDefault()});
L.addEventListener('click',e=>{
  if(lpFired){lpFired=false;return}
  const el=e.target.closest('.it');if(!el)return;const it=VIS[+el.dataset.i];
  if(S.selecting){const r=relOf(it);S.sel.has(r)?S.sel.delete(r):S.sel.add(r);el.classList.toggle('on');updateBar();return}
  if(it.d)go(join(S.path,it.n));else openViewer(it);
});

/* ---------- upload (iPhone -> phone) ---------- */
const U={active:false,x:null,cancel:false};
$('#upBtn').onclick=()=>$('#fileIn').click();
$('#fileIn').addEventListener('change',e=>{const files=[...e.target.files];e.target.value='';if(files.length)upload(files)});
$('#upCancel').onclick=()=>{U.cancel=true;if(U.x)U.x.abort()};
addEventListener('beforeunload',e=>{if(U.active){e.preventDefault();e.returnValue=''}});
function upload(files){
  if(U.active){toast('An upload is already running');return}
  const dir=S.path,total=files.reduce((a,f)=>a+f.size,0);let i=0,done=0,okN=0,fail=0;const t0=Date.now();
  U.active=true;U.cancel=false;$('#up').hidden=false;updateBar();
  const ui=(f,loaded)=>{const all=done+loaded,sec=(Date.now()-t0)/1000,sp=all/Math.max(sec,.1);
    $('#upTxt').textContent=`Uploading ${Math.min(i,files.length)} of ${files.length} · ${f.name}`;
    $('#upBar').style.width=(total?all*100/total:100)+'%';
    $('#upSub').textContent=`${human(all)} of ${human(total)} · ${human(sp)}/s`+(sp>0&&total>all?` · ${Math.ceil((total-all)/sp)}s left`:'')};
  const finish=()=>{U.active=false;U.x=null;$('#up').hidden=true;updateBar();
    toast(U.cancel?`Upload cancelled (${okN} done)`:fail?`${okN} uploaded, ${fail} failed`:`✓ ${okN} file${okN>1?'s':''} uploaded`,3500);
    if(S.path===dir&&S.mode==='files')load(dir,'files')};
  const next=()=>{
    if(U.cancel||i>=files.length)return finish();
    const f=files[i++],x=new XMLHttpRequest();U.x=x;
    x.open('POST','/upload?dir='+encodeURIComponent(dir));
    x.setRequestHeader('X-Filename',encodeURIComponent(f.name));x.setRequestHeader('X-Mtime',String(f.lastModified||0));
    x.upload.onprogress=e=>ui(f,e.loaded);
    x.onload=()=>{if(x.status<300)okN++;else{fail++;try{toast(JSON.parse(x.responseText).error)}catch(e){}}done+=f.size;next()};
    x.onerror=x.onabort=()=>{if(!U.cancel)fail++;done+=f.size;next()};
    ui(f,0);x.send(f);
  };
  next();
}

/* ---------- viewer ---------- */
const V={list:[],i:0,open:false,seq:0};
function openViewer(it){V.list=VIS.filter(x=>!x.d);V.i=V.list.indexOf(it);
  if(!V.open){history.pushState({viewer:1},'');V.open=true}
  $('#viewer').hidden=false;document.body.classList.add('noscroll');show()}
function stopMedia(){$('#vBody').querySelectorAll('video,audio').forEach(m=>{try{m.pause();m.removeAttribute('src');m.load()}catch(e){}})}
function closeViewer(fromPop){if(!V.open)return;V.open=false;V.seq++;stopMedia();$('#vBody').innerHTML='';$('#vBot').innerHTML='';
  $('#viewer').hidden=true;document.body.classList.remove('noscroll');if(!fromPop)history.back()}
addEventListener('popstate',()=>{if(V.open)closeViewer(true)});
const msg=(icon,html)=>`<div class="msg"><div class="big">${icon}</div>${html}</div>`;
const videoTag=src=>`<video src="${src}" controls playsinline autoplay preload="metadata"></video>`;
function show(){
  const it=V.list[V.i];if(!it)return;const rel=relOf(it),B=$('#vBody'),seq=++V.seq,ext=esc(extOf(it.n));
  stopMedia();$('#vTitle').textContent=it.n;
  $('#vPrev').hidden=V.i<=0;$('#vNext').hidden=V.i>=V.list.length-1;
  const vlc=`<a class="btn" href="vlc-x-callback://x-callback-url/stream?url=${encodeURIComponent(absUrl(rel))}">Open in VLC</a>`;
  const copyBtn='<button data-copy>Copy link</button>';let extra='';
  switch(it.k){
    case 'image':B.innerHTML=it.w?`<img src="${rawUrl(rel)}" alt="">`:msg('🖼️',`Safari can't display .${ext} images.<br>Download it to open in another app.`);break;
    case 'video':
      if(it.w)B.innerHTML=videoTag(rawUrl(rel));
      else if(it.x){B.innerHTML=msg('🎬',`.${ext} doesn't play in Safari directly.<br><br><button data-remux class="primary">▶ Play in Safari</button><br><br><small>The phone repackages it as MP4 (no quality loss).</small>`)}
      else B.innerHTML=msg('🎬',`Safari can't play .${ext} videos.<br>Tap <b>Open in VLC</b> to stream it without downloading.`);
      extra=vlc+copyBtn;break;
    case 'audio':B.innerHTML=it.w?msg('🎵',`<audio src="${rawUrl(rel)}" controls autoplay style="width:min(86vw,460px)"></audio>`)
        :msg('🎵',`Safari can't play .${ext} audio.`);extra=vlc+copyBtn;break;
    case 'pdf':B.innerHTML=msg('📕',`PDF · ${human(it.s)}`);extra=`<a class="btn" href="${rawUrl(rel)}" target="_blank">Open PDF</a>`;break;
    case 'text':B.innerHTML='<pre>Loading…</pre>';loadText(rel,seq);break;
    default:B.innerHTML=msg(ICON[it.k]||'📄',`${(ext||'File').toUpperCase()} · ${human(it.s)}<br>No preview for this type.`);
  }
  if(ED)extra+='<button data-ren>Rename</button><button data-del style="color:#ff6b61">Delete</button>';
  $('#vBot').innerHTML=extra+`<div class="vinfo">${V.i+1} of ${V.list.length} · ${human(it.s)} · ${fmtDate(it.m)}</div>`;
  const nx=V.list[V.i+1];if(nx&&nx.k==='image'&&nx.w){const im=new Image();im.src=rawUrl(relOf(nx))}
}
async function remux(){
  const it=V.list[V.i],rel=relOf(it),seq=V.seq,B=$('#vBody');
  B.innerHTML=msg('⚙️','<div id="rxTxt">Preparing video…</div><div class="prog"><div id="rxBar"></div></div>');
  while(seq===V.seq){
    let d;try{d=await (await fetch('/api/remux?p='+encodeURIComponent(rel),{cache:'no-store'})).json()}catch(e){d={state:'error',reason:'Lost connection to the phone'}}
    if(seq!==V.seq)return;
    if(d.state==='done'){B.innerHTML=videoTag('/remuxed/'+enc(rel));return}
    if(d.state==='error'){B.innerHTML=msg('🎬',esc(d.reason||'Could not convert this video'));return}
    $('#rxTxt').textContent=`Preparing video… ${d.pct}%`;$('#rxBar').style.width=d.pct+'%';
    await new Promise(r=>setTimeout(r,1000));
  }
}
async function loadText(rel,seq){
  try{const r=await fetch(rawUrl(rel),{headers:{Range:'bytes=0-524287'}});const t=await r.text();
    if(seq===V.seq)$('#vBody').innerHTML=`<pre>${esc(t)}${r.status===206?'\n\n… preview shows the first 512 KB':''}</pre>`}
  catch(e){if(seq===V.seq)$('#vBody').innerHTML=msg('📝','Could not load preview')}
}
function step(d){const j=V.i+d;if(j>=0&&j<V.list.length){V.i=j;show()}}
$('#vPrev').onclick=()=>step(-1);$('#vNext').onclick=()=>step(1);$('#vClose').onclick=()=>closeViewer(false);
$('#vBody').addEventListener('click',e=>{if(e.target.matches('[data-remux]'))remux()});
$('#vBot').addEventListener('click',async e=>{const it=V.list[V.i];if(!it)return;
  if(e.target.matches('[data-copy]'))copy(absUrl(relOf(it)));
  else if(e.target.matches('[data-ren]')){const j=await renameItem(relOf(it),it.n,false);
    if(j){const n=j.name;if(it.r)it.r=j.path;it.n=n;show();load(S.path,S.mode)}}
  else if(e.target.matches('[data-del]')){if(!await deleteItems([relOf(it)],`“${it.n}”`))return;
    V.list.splice(V.i,1);load(S.path,S.mode);if(!V.list.length)closeViewer();else{V.i=Math.min(V.i,V.list.length-1);show()}}});
$('#vDl').onclick=()=>{const it=V.list[V.i];if(it)download([{rel:relOf(it),name:it.n,dir:false}])};
addEventListener('keydown',e=>{if(!V.open)return;if(e.key==='ArrowLeft')step(-1);else if(e.key==='ArrowRight')step(1);else if(e.key==='Escape')closeViewer(false)});
let sx=0,sy=0,multi=false;const stage=$('#vStage');
stage.addEventListener('touchstart',e=>{multi=e.touches.length>1;sx=e.touches[0].clientX;sy=e.touches[0].clientY},{passive:true});
stage.addEventListener('touchend',e=>{const it=V.list[V.i];if(multi||!it||it.k==='video'||it.k==='text')return;
  const t=e.changedTouches[0],dx=t.clientX-sx,dy=t.clientY-sy;
  if(Math.abs(dx)>60&&Math.abs(dx)>Math.abs(dy)*1.5)step(dx<0?1:-1);
  else if(dy>110&&Math.abs(dy)>Math.abs(dx)*1.5)closeViewer(false)},{passive:true});
/* ---------- torrents: the Android phone downloads, the iPhone saves the result ---------- */
const T={open:false,timer:null,items:[]};
$('#torBtn').onclick=()=>{location.hash='#torrents'};
function openTor(prefill){
  T.open=true;$('#hdr').hidden=$('#list').hidden=$('#selbar').hidden=true;$('#tor').hidden=false;
  document.title='Torrents · Phone Share';if(prefill)$('#tUri').value=prefill;scrollTo(0,0);pollTor()}
function closeTor(){if(!T.open)return;T.open=false;clearTimeout(T.timer);
  $('#tor').hidden=true;$('#hdr').hidden=$('#list').hidden=false;updateBar()}
async function pollTor(){
  clearTimeout(T.timer);if(!T.open)return;let d;
  try{const r=await fetch('/api/torrents',{cache:'no-store'});if(r.status===401){location.href='/';return}d=await r.json()}
  catch(e){d={enabled:true,error:'Phone not reachable – is the server running?',items:T.items}}
  if(!T.open)return;renderTor(d);T.timer=setTimeout(pollTor,document.hidden?6000:1500)}
document.addEventListener('visibilitychange',()=>{if(T.open&&!document.hidden)pollTor()});
const fmtEta=s=>s<60?s+'s left':s<3600?Math.round(s/60)+' min left':(s/3600).toFixed(1)+' h left';
const plural=(n,w)=>n+' '+w+(n===1?'':'s');
function torCard(t,inFiles){
  const pct=t.size?Math.floor(t.done*1000/t.size)/10:0,fin=t.state==='done'||t.state==='seeding';let sub,cls='',b='';
  if(t.state==='gone')return `<div class="tcard ok" data-id="${esc(t.id)}"><div class="tname">${esc(t.name)}</div><div class="prog"><div style="width:100%"></div></div><div class="tsub">✓ Moved to the iPhone · ${human(t.size)}</div><div class="tact"><button class="ghost" data-t="clear">Clear</button></div></div>`;
  if(fin){cls='ok';sub='✓ Done · '+human(t.size)+(t.state==='seeding'?` · seeding ↑ ${human(t.up)}/s`:'')}
  else if(t.state==='error'){cls='err';sub='⚠️ '+esc(t.err||'Download failed')}
  else if(t.state==='meta')sub='Getting torrent info… · '+(t.peers?plural(t.peers,'peer'):'looking for peers…');
  else if(t.state==='paused')sub=`Paused · ${pct}% of ${human(t.size)}`;
  else if(t.state==='waiting')sub=`Queued · ${pct}% of ${human(t.size)}`;
  else sub=`${pct}% · ${human(t.done)} of ${human(t.size)} · ↓ ${human(t.down)}/s · `+(t.peers?plural(t.peers,'peer'):'looking for peers…')+(t.eta!=null?' · '+fmtEta(t.eta):'');
  if(fin&&inFiles){sub='✓ Saved in the Files app · '+human(t.size)+(t.state==='seeding'?` · seeding ↑ ${human(t.up)}/s`:'');
    if(t.rel)b+='<button data-t="open">Open</button>'}
  else if(fin&&t.rel)b+='<button class="primary" data-t="save">⬇︎ Save to iPhone</button><button data-t="open">Open</button>';
  if(!fin&&t.state!=='error')b+=t.state==='paused'?'<button data-t="resume">▶ Resume</button>':'<button data-t="pause">⏸ Pause</button>';
  if(fin)b+='<button class="ghost" data-t="clear">Clear</button>';
  b+=`<button data-t="delete" style="color:var(--bad)">${fin?'🗑 Delete':'✕ Cancel'}</button>`;
  return `<div class="tcard ${cls}" data-id="${esc(t.id)}"><div class="tname">${t.dir?'📁 ':''}${esc(t.name)}</div><div class="prog"><div style="width:${fin?100:pct}%"></div></div><div class="tsub">${sub}</div><div class="tact">${b}</div></div>`}
function renderTor(d){
  T.items=d.items||[];T.inFiles=!!d.inFiles;$('#tAdd').disabled=$('#tFileBtn').disabled=!d.enabled;let h='';
  if(!d.enabled)h=`<div class="empty"><div>🧲</div>${esc(d.reason||'Torrents are off')}</div>`;
  else{
    if(d.error)h+=`<div class="tnote" style="color:var(--bad)">${esc(d.error)}</div>`;
    if(!T.items.length&&!d.error)h+='<div class="empty"><div>🧲</div>No torrents yet.<br><br><small>Paste a magnet link above, or tap 📄 to add a .torrent file.<br>'+(d.inFiles?'Finished downloads appear straight in the Files app.':'The phone downloads it, then tap <b>Save to iPhone</b>.')+'</small></div>';
    for(const t of T.items)h+=torCard(t,d.inFiles);
    if(d.folder)h+=`<div class="tnote">${d.inFiles?'Saved on the iPhone (Files app) in':'Downloads are kept on '+DEV+' in'} <a href="${hashFor(d.folder,'files')}">${esc(d.folder)}</a></div>`}
  $('#tList').innerHTML=h}
async function torPost(url,data){
  try{const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:new URLSearchParams(data)});
    const j=await r.json().catch(()=>({error:'Error '+r.status}));if(j.error){toast(j.error,4500);return null}return j}
  catch(e){toast('Phone not reachable');return null}}
$('#tAdd').onclick=async()=>{const v=$('#tUri').value.trim();if(!v){$('#tUri').focus();return}
  $('#tAdd').disabled=true;const j=await torPost('/api/torrents/add',{uri:v});$('#tAdd').disabled=false;
  if(j){$('#tUri').value='';$('#tUri').blur();toast(j.added>1?`✓ ${j.added} added`:'✓ Added – the phone is downloading it',3000);pollTor()}};
$('#tFileBtn').onclick=()=>$('#tFileIn').click();
$('#tFileIn').addEventListener('change',async e=>{const f=e.target.files[0];e.target.value='';if(!f)return;
  try{const r=await fetch('/api/torrents/file',{method:'POST',body:f});const j=await r.json().catch(()=>({error:'Error '+r.status}));
    toast(j.error||'✓ Added – the phone is downloading it',3500)}catch(err){toast('Phone not reachable')}pollTor()});
$('#tBack').onclick=()=>go(S.path||'','files');
$('#tList').addEventListener('click',async e=>{const b=e.target.closest('[data-t]');if(!b)return;
  const id=b.closest('.tcard').dataset.id,t=T.items.find(x=>x.id===id),a=b.dataset.t;if(!t)return;
  if(a==='save'){download([{rel:t.rel,name:t.name,dir:t.dir}]);return}
  if(a==='open'){go(t.dir?t.rel:t.rel.split('/').slice(0,-1).join('/'));return}
  if(a==='delete'&&!confirm(t.state==='done'||t.state==='seeding'
      ?`Delete “${t.name}” from ${DEV}?`+(T.inFiles?'':'\n\nSave it to your iPhone first if you want to keep it.')
      :`Cancel “${t.name}” and delete what was downloaded so far?`))return;
  b.disabled=true;if(await torPost('/api/torrents/act',{id,act:a})&&a==='delete')toast('Deleted');pollTor()});

function copy(text){
  if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(text).then(()=>toast('Link copied'),()=>toast('Copy failed'));return}
  const ta=document.createElement('textarea');ta.value=text;ta.setAttribute('readonly','');ta.style.cssText='position:fixed;top:0;opacity:0';
  document.body.appendChild(ta);ta.select();ta.setSelectionRange(0,text.length);let ok=false;try{ok=document.execCommand('copy')}catch(e){}
  ta.remove();toast(ok?'Link copied – paste it in VLC › Network Stream':'Copy failed');
}
route();
</script></body></html>"""


# =========================================================================== main

def main(argv=None):
    default_root = os.path.expanduser("~/storage/shared")
    if not os.path.isdir(default_root):
        default_root = os.getcwd()

    ap = argparse.ArgumentParser(prog="phone-share",
                                 description="Share folders and files over Wi-Fi with a fast, mobile-friendly web UI.",
                                 epilog="examples:\n"
                                        "  phone-share                                  share internal storage\n"
                                        "  phone-share ~/storage/dcim                   share one folder\n"
                                        "  phone-share ~/storage/dcim ~/storage/downloads/CV.pdf\n"
                                        "                                               share only these items\n"
                                        "  phone-share --exclude '*.apk' --exclude Android",
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="*", metavar="path",
                    help="folders and/or files to share (default: internal storage in Termux, "
                         "else the current folder). Give several to share only those.")
    ap.add_argument("-x", "--exclude", action="append", default=[], metavar="PATTERN",
                    help="hide names matching PATTERN, e.g. '*.apk' or 'Android' (repeatable)")
    ap.add_argument("-p", "--port", type=int, default=8080)
    ap.add_argument("--pin", help="PIN for the page (default: random 4 digits)")
    ap.add_argument("--no-pin", action="store_true", help="no PIN (trusted networks only)")
    ap.add_argument("--read-only", action="store_true", help="disable uploads")
    ap.add_argument("--hidden", action="store_true", help="show hidden (dot) files")
    ap.add_argument("--no-wakelock", action="store_true", help="don't hold a Termux wake lock")
    ap.add_argument("--no-keepalive", action="store_true",
                    help="iSH: don't keep running in the background (location trick)")
    ap.add_argument("--no-edit", action="store_true", help="no renaming, deleting or moving from the web app")
    ap.add_argument("--torrent-dir", help="where torrents are saved (default: Download/Torrents in the shared folder)")
    ap.add_argument("--seed", action="store_true", help="keep seeding finished torrents up to ratio 1.0")
    ap.add_argument("--no-torrents", action="store_true", help="turn off the torrent downloader")
    ap.add_argument("-V", "--version", action="version", version=f"phone-share {__version__}")
    args = ap.parse_args(argv)

    paths = [os.path.abspath(os.path.expanduser(p)) for p in (args.paths or [default_root])]
    for p in paths:
        if not os.path.exists(p):
            sys.exit(f"Not found: {p}")
    CFG.exclude = args.exclude
    if len(paths) == 1 and os.path.isdir(paths[0]):
        CFG.root, CFG.shares = paths[0], {}
    else:
        CFG.root, CFG.shares = "", {}
        for p in dict.fromkeys(paths):                     # keep order, drop duplicates
            name = os.path.basename(p.rstrip(os.sep)) or p
            n, stem = 2, name
            while name in CFG.shares:
                name = f"{stem} ({n})"
                n += 1
            CFG.shares[name] = p
    CFG.pin = None if args.no_pin else (args.pin or f"{secrets.randbelow(10**4):04d}")
    CFG.token = secrets.token_urlsafe(18)
    CFG.hidden = args.hidden
    CFG.read_only = args.read_only
    CFG.edit = not (args.read_only or args.no_edit)
    if args.torrent_dir:
        tdir = os.path.abspath(os.path.expanduser(args.torrent_dir))
    else:
        base = CFG.root or default_root
        tdir = os.path.join(base, "Download", "Torrents") if os.path.isdir(os.path.join(base, "Download")) \
            else os.path.join(base, "Torrents")
    if not (args.no_torrents or args.read_only):
        TORRENTS.setup(tdir, seed=args.seed)
        if TORRENTS.enabled and CFG.shares and share_rel(tdir) is None:
            os.makedirs(tdir, exist_ok=True)               # sharing chosen items: add the torrent folder
            name, n = "Torrents", 2
            while name in CFG.shares:
                name, n = f"Torrents ({n})", n + 1
            CFG.shares[name] = tdir

    try:
        httpd = Server(("0.0.0.0", args.port), Handler)
    except OSError as e:
        sys.exit(f"Can't use port {args.port} ({e.strerror}). Try: phone-share --port {args.port + 1}")

    url = f"http://{local_ip()}:{args.port}"
    print(f"\n  Phone Share {__version__}")
    if CFG.shares:
        print(f"  📂  Sharing   only these {len(CFG.shares)} items:")
        for p in CFG.shares.values():
            print(f"                {'📁' if os.path.isdir(p) else '📄'} {p}")
    else:
        print(f"  📂  Sharing   {CFG.root}")
    if CFG.exclude:
        print(f"  🙈  Hidden    {', '.join(CFG.exclude)}")
    print(f"  📱  Open      {url}   (same Wi-Fi or hotspot)")
    if CFG.pin:
        print(f"  🔑  PIN       {CFG.pin}")
    print(f"  ⬆️   Uploads   {'off (read-only)' if CFG.read_only else 'on'}")
    print(f"  ✏️   Editing   {'on (rename, delete, move)' if CFG.edit else 'off'}")
    if TORRENTS.enabled:
        print(f"  🧲  Torrents  on, saving to {tdir}")
        if ISH and in_files_app(tdir):
            print("      ✓  that's a Files app folder: finished torrents are already on the iPhone")
        elif ISH:
            print("      ✓  finished torrents appear in the Files app under Browse → iSH")
            print("         (first time: in Files tap Edit and turn on iSH)")
        if share_rel(tdir) is None and not TORRENTS.in_files:
            print("      ⚠️  that folder is outside the shared folder, so it can't be saved to the iPhone")
    if not HAVE_PIL:
        print(f"  💡  {install_hint('python-pillow', 'py3-pillow'):26}  for fast photo thumbnails")
    if not (FFMPEG and FFPROBE):
        print(f"  💡  {install_hint('ffmpeg', 'ffmpeg'):26}  for video thumbnails and MKV playback in Safari")
    if not (TORRENTS.enabled or args.no_torrents or args.read_only):
        print(f"  💡  {install_hint('aria2', 'aria2'):26}  to download torrents")
    qr = shutil.which("qrencode")
    if qr:
        target = url + (f"/?pin={CFG.pin}" if CFG.pin else "/")
        print("\n  Scan with your phone camera (logs in automatically):")
        subprocess.run([qr, "-t", "ANSIUTF8", "-m", "2", target])
    print("  Ctrl+C to stop.\n")

    if TTY:
        threading.Thread(target=status_loop, daemon=True).start()
    wakelock = not args.no_wakelock and shutil.which("termux-wake-lock")
    if wakelock:
        subprocess.run(["termux-wake-lock"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    keepalive = None
    if ISH and not args.no_keepalive and os.path.exists("/dev/location"):
        # iOS pauses apps in the background; reading the location keeps iSH running
        try:
            keepalive = subprocess.Popen(["cat", "/dev/location"], stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL)
            print("  📍  Keeping iSH running in the background (allow location if iOS asks;"
                  " --no-keepalive to turn off)\n")
        except OSError:
            keepalive = None
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        TORRENTS.stop()
        if keepalive:
            keepalive.terminate()
        if wakelock and shutil.which("termux-wake-unlock"):
            subprocess.run(["termux-wake-unlock"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        t = TRANSFERS
        emit(f"\n  Stopped. Sent {t.files_out} files ({human(t.sent)}), "
             f"received {t.files_in} files ({human(t.received)}).")


if __name__ == "__main__":
    main()
