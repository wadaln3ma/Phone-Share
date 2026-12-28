# Changelog

## 1.4.1 — 2026-12-28
- iSH: torrents saved in iSH's own storage count as "in the Files app" too (Browse → iSH),
  so no `mount` is needed — and Phone Share can start automatically when iSH opens
  (README: "Start automatically when iSH opens")

## 1.4.0 — 2026-12-28
- 📱 iSH mode: run Phone Share on the iPhone itself (iSH app) and download torrents straight
  into a Files app folder
  - keeps iSH running in the background automatically (location trick; `--no-keepalive` to turn off)
  - detects Files app folders (`mount -t ios`): finished torrents show "Saved in the Files app",
    no "Save to iPhone" step
  - install hints use `apk add …` on iSH
- The web app names the right device in messages (Android phone, iPhone, Mac or computer)

## 1.3.0 — 2026-12-24
- 📦 ZIP downloads can now resume: if Wi-Fi drops or Safari pauses, retry it in Safari's
  downloads and it continues where it stopped instead of starting over (Range + ETag)
- Move works across resumed ZIP downloads: files are deleted only once every byte arrived
- Clearer terminal messages: shows where a ZIP stopped; no more misleading "could not read"
  when it was the connection that dropped

## 1.2.3 — 2026-12-24
- Big files (over 2–4 GB): if the fast `sendfile` copy fails partway, the download now
  carries on with a normal copy instead of failing at the same spot on every retry
- `sendfile` is skipped on 32-bit systems and iSH, where large offsets break it
- Unexpected send errors are shown in the terminal instead of being reported as "interrupted"

## 1.2.2 — 2026-12-16
- Works on Python 3.9 (e.g. iSH on the iPhone); CI now tests 3.9 too
- No more tracebacks when a browser drops a connection it opened ahead of time
  (iSH reports these as "Socket not connected")

## 1.2.1 — 2026-12-15
- Torrents: wait up to 20 s for aria2 to start (slow cold starts no longer fail the first request)
- Tests: the fake aria2 runs with the test's own Python and starts before the first test (fixes macOS CI)

## 1.2.0 — 2026-12-15
- Choose the name of every download (single files keep their extension; ZIPs get `.zip`)
- 🚚 Move to iPhone: optionally delete files from the Android phone once they have been fully
  downloaded — resumed downloads count, interrupted or changed files are never deleted
- Rename and delete files and folders from the web app (Select → ✏️ / 🗑, or in the viewer)
- Selection *Download* sends a single file as itself instead of a one-file ZIP
- Torrents saved with *move* show as "Moved to the iPhone"
- New option `--no-edit` (rename/delete/move are also off with `--read-only`)

## 1.1.0 — 2026-12-09
- 🧲 Torrent downloader: add magnet links, download links or `.torrent` files from the iPhone;
  the Android phone downloads them with aria2 (`pkg install aria2`), then *Save to iPhone*
  downloads the file, or a ZIP of the folder
- Pause, resume, cancel, clear and delete torrents from the web app; unfinished torrents resume after a restart
- New options: `--torrent-dir`, `--seed`, `--no-torrents`
- Terminal shows when a torrent finishes
- Share only chosen items: `phone-share <folder> <file> ...` shows just those; everything else is unreachable
- `--exclude PATTERN` hides matching files and folders everywhere (e.g. `'*.apk'`)
- Photos timeline now includes `Android/media` (WhatsApp and other app media)
- Upload button hides where uploading isn't possible

## 1.0.0 — 2026-12-08
First public release.
- Grid/list browser with thumbnails, search and sorting
- Photos timeline grouped by month
- In-browser photo viewer, video/audio streaming with seeking, text and PDF preview
- MKV/FLV/M2TS playback in Safari via on-the-fly ffmpeg remux
- Resumable downloads (Range/If-Range), zero-copy sending
- Streaming ZIP64 downloads with exact size (files > 4 GB supported)
- Uploads from the browser to the phone
- PIN with lockout, QR-code login, Add-to-Home-Screen support
- Live transfer progress and speed in the terminal
