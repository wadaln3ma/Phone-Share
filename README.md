<p align="center">
  <img src="docs/icon.png" width="96" alt="Phone Share icon">
</p>

<h1 align="center">Phone Share</h1>

<p align="center">
  <b>Move files from your Android phone to your iPhone (or any device) over Wi-Fi — no app needed on the other side.</b><br>
  One Python file · no dependencies · runs in Termux
</p>

<p align="center">
  <a href="https://github.com/wadaln3ma/Phone-Share/actions/workflows/tests.yml"><img src="https://github.com/wadaln3ma/Phone-Share/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <a href="https://pypi.org/project/phone-share/"><img src="https://img.shields.io/pypi/v/phone-share" alt="PyPI version"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-blue" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/dependencies-none-brightgreen" alt="No dependencies">
  <img src="https://img.shields.io/badge/license-MIT-lightgrey" alt="MIT license">
</p>

<p align="center">
  <a href="#-quick-start-termux">Quick start</a> ·
  <a href="#-features">Features</a> ·
  <a href="#-iphone-tips">iPhone tips</a> ·
  <a href="https://pypi.org/project/phone-share/">PyPI</a>
</p>

<p align="center"><img src="docs/banner.png" alt="Grid view, photos timeline, photo viewer and video player on an iPhone" width="100%"></p>

---

Switching from Android to iPhone and need your files? Run one command in Termux, open the
link in Safari, and browse your whole phone: watch videos, look through photos, and download
exactly what you want — one file, a selection, or whole folders as a ZIP.

## ✨ Features

- **Browse beautifully** – grid with thumbnails, list view, search, sorting, dark & light mode
- **📅 Photos timeline** – every photo and video in a folder (and its subfolders), grouped by month
- **▶️ Stream, don't download** – watch videos and listen to music right in Safari, with seeking
- **🎞 MKV in Safari** – `.mkv`, `.flv`, `.m2ts` … are repackaged to MP4 on the phone, no quality loss *(needs ffmpeg)*
- **VLC button** – for anything Safari can't play, stream it in VLC without downloading
- **⬇️ Fast, resumable downloads** – zero-copy sending; interrupted downloads continue where they stopped
- **🗜 ZIP anything** – pick files and folders, get one ZIP with a real progress bar (files over 4 GB are fine, no temp files)
- **⬆️ Upload back** – send files from the iPhone to the Android phone (keeps photo dates)
- **🚚 Move, rename, delete** – name your downloads, *move* files to the iPhone (they're removed from the Android phone once fully downloaded), rename or delete right from the browser
- **🎯 Share only what you choose** – specific folders and files, everything else stays invisible; hide patterns like `*.apk`
- **🧲 Torrents from the iPhone** – paste a magnet link, the Android phone downloads it, then tap *Save to iPhone* *(needs aria2)*
- **🔑 PIN protected** – random PIN each run, lockout after 5 wrong tries, QR-code login
- **📱 Home Screen app** – *Share → Add to Home Screen* gives it an icon like a real app
- **📊 Live stats in Termux** – progress and speed of every transfer

## 🚀 Quick start (Termux)

```bash
pkg install python
termux-setup-storage          # allow access to your files (tap "Allow")
curl -fsSL https://raw.githubusercontent.com/wadaln3ma/Phone-Share/main/install.sh | bash
phone-share
```

You'll see something like:

```
  Phone Share 1.4.1
  📂  Sharing   /storage/emulated/0
  📱  Open      http://192.168.1.23:8080   (same Wi-Fi or hotspot)
  🔑  PIN       4827
```

Open the address on the iPhone (same Wi-Fi, **or** connect the iPhone to the Android phone's
hotspot), enter the PIN, done.

### Optional extras

```bash
pkg install python-pillow   # fast photo thumbnails
pkg install ffmpeg          # video thumbnails + MKV playback in Safari
pkg install libqrencode     # QR code in the terminal — scan it and you're logged in
pkg install aria2           # torrent downloader (🧲 button in the web app)
```

### Other ways to install

**With pip** — works on Windows, macOS, Linux and Termux:

```bash
pip install phone-share
phone-share
```

Upgrade later with `pip install -U phone-share`.

**Single file** — no install at all:

```bash
curl -O https://raw.githubusercontent.com/wadaln3ma/Phone-Share/main/phone_share.py
python phone_share.py
```

Or download `phone_share.py` from the [latest release](https://github.com/wadaln3ma/Phone-Share/releases/latest).

> Sharing from a computer works the same way: run `phone-share ~/Pictures` and open the link on your phone.

## 🛠 Usage

```text
phone-share [path ...] [options]

  path                folders and/or files to share. One folder = share it;
                      several items = only those are visible.
                      Default: internal storage in Termux, else the current folder.
  -x, --exclude PAT   hide names matching PAT, e.g. '*.apk' or Android (repeatable)
  -p, --port PORT     port to use (default 8080)
  --pin PIN           choose the PIN instead of a random one
  --no-pin            no PIN — only on a network you trust
  --read-only         disable uploads
  --hidden            show hidden (dot) files
  --no-wakelock       don't keep Termux awake
  --no-edit           no renaming, deleting or moving from the web app
  --torrent-dir DIR   where torrents are saved (default: Download/Torrents)
  --seed              keep seeding finished torrents up to ratio 1.0
  --no-torrents       turn off the torrent downloader
  -V, --version
```

Examples:

```bash
phone-share ~/storage/dcim                          # only the camera folder
phone-share ~/storage/dcim ~/storage/downloads/CV.pdf ~/storage/shared/Documents
                                                    # only these three items
phone-share --exclude '*.apk' --exclude Android     # everything except these
phone-share --pin 2468 --read-only                  # fixed PIN, downloads only
```

### Sharing only certain files or folders

Give the items you want after `phone-share`. The other device sees just those at the top
level; nothing outside them can be opened, even by typing an address by hand. Uploads go
into the shared folders you open. `--exclude` hides matching names everywhere (listings,
ZIPs, the Photos timeline and direct links).

## 🚚 Download, move, rename, delete

- **Resumable**: single files *and* ZIPs resume after a Wi-Fi drop — tap retry in Safari's downloads.
- **Choose the name**: every download asks for a name first. One file keeps its own
  extension; several files or a folder come as one `.zip`.
- **Move instead of copy**: tick it in the download box and the files are deleted from the
  Android phone *only after every byte has reached the iPhone*. An interrupted download
  deletes nothing (Safari can resume it, and the move still completes). Files that changed
  meanwhile are kept, and so are hidden files that weren't in the ZIP.
- **Rename / delete**: tap *Select*, pick items, then ✏️ or 🗑 — or use the buttons in the viewer.
  The shared folder itself (and each chosen item when sharing several) is never deleted.

`--read-only` or `--no-edit` turn all of this off.

## 📲 iPhone tips

- **Where do downloads go?** Files app → *Downloads*. Tap a ZIP there to unzip it.
  To keep downloads off iCloud: *Settings → Apps → Safari → Downloads → On My iPhone*.
- **Save to Photos:** open the photo/video in Files → Share → *Save Image / Save Video*.
- **Unsupported video format?** Install the free [VLC app](https://apps.apple.com/app/vlc-media-player/id650377962) and tap *Open in VLC*.
- **Make it an app:** in Safari tap Share → *Add to Home Screen*.

## 🧲 Torrents

iOS doesn't allow torrent apps, so Phone Share lets the Android phone do the torrenting
while the iPhone is the remote:

1. `pkg install aria2`, then start `phone-share` as usual.
2. On the iPhone, tap **🧲**, paste a magnet link (or a `https://` download link), tap **Add**.
   The 📄 button adds a `.torrent` file from the Files app.
3. Watch progress live. You can lock the iPhone — the Android phone keeps going.
4. When it's done, tap **Save to iPhone**: single files download as they are, folders as one ZIP.
   They land in Files → *Downloads* on the iPhone.
5. Tap **Delete** to free the space on the Android phone (or **Clear** to keep it there).

Unfinished torrents resume after a restart. By default seeding stops as soon as a download
finishes, to save battery and data; use `--seed` to give back up to ratio 1.0.
Only download what you have the right to.

## 📱 Torrents on the iPhone itself (iSH)

[iSH](https://ish.app) runs a small Linux on the iPhone, and Phone Share works inside it:

```sh
apk add python3 py3-pip aria2
pip install phone-share
mkdir -p /mnt/dl && mount -t ios . /mnt/dl     # pick a folder in the Files app
phone-share /mnt/dl --torrent-dir /mnt/dl --no-pin
```

Open `http://127.0.0.1:8080` in Safari and tap 🧲.

No mount needed: you can also save into iSH's own storage (e.g. `~/Downloads`) — the Files app
shows it under **Browse → iSH** (in Files, tap *Edit* and turn on iSH once).

**Start automatically when iSH opens.** iOS still closes iSH after a while in the background
(for example when the phone lies still). Unfinished torrents resume on the next start, so make
that start automatic — run this once in iSH:

```sh
cat >> ~/.profile <<'END'
if ! pgrep -f "phone.share" >/dev/null; then
  mkdir -p ~/Downloads
  phone-share ~/Downloads --torrent-dir ~/Downloads --no-pin
fi
END
```

Now opening iSH is all it takes to get going again. Finished torrents land straight in the
Files folder you picked. Phone Share keeps iSH running in the background on its own (allow
location access when iOS asks — that's what keeps it awake; it costs some battery).
iSH is slower than a real phone or computer, so expect a few MB/s.

## 🔒 Security notes

- Everything stays on your local network; nothing goes to the internet (except torrents
  you add, which the Android phone downloads itself).
- Traffic is plain HTTP (like most LAN file-sharing tools). Use it on your home Wi-Fi or
  your own hotspot, not on public Wi-Fi.
- The PIN changes every run unless you set `--pin`. After 5 wrong attempts a device is
  locked out for a minute.
- Shared `.html`/`.js` files are shown as plain text and never executed.

## ❓ Troubleshooting

| Problem | Fix |
|---|---|
| Page doesn't open | Both devices on the same network? Some routers isolate clients — use the phone's hotspot instead. |
| `Permission denied` for storage | Run `termux-setup-storage` again and allow access. |
| Transfer stops when the screen turns off | Phone Share takes a wake lock automatically; also exclude Termux from battery optimisation. |
| Port already in use | `phone-share --port 8081` |
| Torrent stuck on "looking for peers" | The torrent may have no seeders. Magnets without trackers rely on DHT, which can take a minute to warm up on first run. |
| `Android/data` is empty | Android blocks other apps from reading it — nothing a file server can do. |

## 🧪 Development

```bash
python -m unittest discover -s tests -v
```

The whole app — server, ZIP64 streaming, web UI — lives in [`phone_share.py`](phone_share.py)
on purpose, so it can be copied to a phone as one file.

## 🗺 Roadmap & feedback

Ideas, bugs and feature requests are welcome in [Issues](https://github.com/wadaln3ma/Phone-Share/issues).
See [CHANGELOG.md](CHANGELOG.md) for what changed in each version.

If Phone Share helped you move phones, a ⭐ on the repo helps others find it.

## 📄 License

[MIT](LICENSE) © 2026 Abdulrahman Hamad
