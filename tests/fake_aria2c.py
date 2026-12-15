#!/usr/bin/env python3
"""A tiny stand-in for aria2c used by the tests: same JSON-RPC calls, fake downloads.

Each status poll moves a download forward by half, so a torrent finishes after two polls.
Magnets with dn= produce a finished [METADATA] step followed by the real download,
like aria2 does. Names ending in "-folder" become a folder with two files.
"""
import base64
import json
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

import time
time.sleep(float(os.environ.get("FAKE_ARIA2_STARTUP", "0")))    # to test slow cold starts

opts = {}
for a in sys.argv[1:]:
    if a.startswith("--") and "=" in a:
        k, v = a[2:].split("=", 1)
        opts[k] = v
PORT, SECRET, DIR = int(opts["rpc-listen-port"]), opts["rpc-secret"], opts["dir"]
D, SEQ = {}, [0]
TOTAL = int(os.environ.get("FAKE_ARIA2_TOTAL", "1000"))   # bigger values = slow fake downloads


class Err(Exception):
    pass


def new(**kw):
    SEQ[0] += 1
    gid = f"{SEQ[0]:016x}"
    D[gid] = {"gid": gid, "status": "active", "total": TOTAL, "done": 0, "dir": DIR, **kw}
    return gid


def payload(name):
    return (name * 100).encode()[:1000]


def advance(d):
    if d["status"] != "active" or d.get("meta"):
        return
    d["done"] = min(d["total"], d["done"] + (500 if TOTAL == 1000 else TOTAL // 150))
    if d["done"] >= d["total"]:
        path = os.path.join(DIR, d["name"])
        if d["name"].endswith("-folder"):
            os.makedirs(path, exist_ok=True)
            for n in ("a.txt", "b.txt"):
                with open(os.path.join(path, n), "wb") as f:
                    f.write(payload(n))
        else:
            with open(path, "wb") as f:
                f.write(payload(d["name"]))
        d["status"] = "complete"


def status(d):
    out = {"gid": d["gid"], "status": d["status"], "totalLength": str(d["total"]),
           "completedLength": str(d["done"]), "downloadSpeed": str(500 if TOTAL == 1000 else 3_400_000) if d["status"] == "active" else "0",
           "uploadSpeed": "0", "connections": "3", "numSeeders": "2", "dir": d["dir"]}
    if d.get("meta"):
        out["files"] = [{"path": "[METADATA]abc"}]
        out["infoHash"] = "abc"
        out["bittorrent"] = {}
        out["followedBy"] = [d["child"]]
    elif d.get("bt"):
        out["infoHash"] = "def"
        out["bittorrent"] = {"info": {"name": d["name"]}}
        out["files"] = [{"path": os.path.join(DIR, d["name"])}]
    else:
        out["files"] = [{"path": os.path.join(DIR, d["name"])}]
    return out


def get(gid):
    if gid not in D:
        raise Err(f"GID {gid} is not found")
    return D[gid]


def call(method, p):
    if method == "getVersion":
        return {"version": "fake"}
    if method == "saveSession":
        return "OK"
    if method == "addUri":
        uri = p[0][0]
        if uri.startswith("magnet:"):
            dn = urllib.parse.parse_qs(urllib.parse.urlsplit(uri).query).get("dn", ["magnet-file"])[0]
            child = new(name=dn, bt=True)
            return new(meta=True, child=child, status="complete", done=TOTAL)
        return new(name=urllib.parse.urlsplit(uri).path.rsplit("/", 1)[-1] or "index.html")
    if method == "addTorrent":
        base64.b64decode(p[0])
        return new(name="from-file", bt=True)
    if method in ("tellActive", "tellWaiting", "tellStopped"):
        groups = {"tellActive": ("active",), "tellWaiting": ("waiting", "paused"),
                  "tellStopped": ("complete", "error", "removed")}[method]
        if method == "tellActive":
            for d in list(D.values()):
                advance(d)
        return [status(d) for d in D.values() if d["status"] in groups]
    if method == "tellStatus":
        return status(get(p[0]))
    if method == "forcePause":
        get(p[0])["status"] = "paused"
        return p[0]
    if method == "unpause":
        get(p[0])["status"] = "active"
        return p[0]
    if method == "forceRemove":
        get(p[0])["status"] = "removed"
        return p[0]
    if method == "removeDownloadResult":
        if get(p[0])["status"] in ("active", "waiting", "paused"):
            raise Err("still active")
        del D[p[0]]
        return "OK"
    raise Err("unknown method " + method)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        params = req.get("params", [])
        code, body = 200, None
        try:
            if not params or params[0] != "token:" + SECRET:
                raise Err("Unauthorized")
            body = {"jsonrpc": "2.0", "id": req.get("id"), "result": call(req["method"][6:], params[1:])}
        except Err as e:
            code, body = 400, {"jsonrpc": "2.0", "id": req.get("id"), "error": {"code": 1, "message": str(e)}}
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


HTTPServer(("127.0.0.1", PORT), H).serve_forever()
