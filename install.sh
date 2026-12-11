#!/usr/bin/env bash
# Phone Share installer for Termux (also works on Linux/macOS).
set -e
URL="https://raw.githubusercontent.com/wadaln3ma/Phone-Share/main/phone_share.py"
BIN="${PREFIX:-$HOME/.local}/bin"

command -v python >/dev/null 2>&1 || command -v python3 >/dev/null 2>&1 || {
  if command -v pkg >/dev/null 2>&1; then pkg install -y python; else echo "Please install Python 3 first."; exit 1; fi
}
PY="$(command -v python || command -v python3)"

mkdir -p "$BIN"
echo "Downloading Phone Share..."
TMP="$BIN/.phone_share.py.tmp"
ok=0
for i in 1 2 3 4 5; do
  if curl -fSL --retry 3 --retry-delay 2 --connect-timeout 15 "$URL" -o "$TMP"; then ok=1; break; fi
  echo "Network hiccup, retrying ($i/5)..."; sleep 3
done
if [ "$ok" != 1 ] || ! grep -q "__version__" "$TMP"; then
  rm -f "$TMP"
  echo "❌ Download failed. Check your connection (try Wi-Fi instead of mobile data, or the other way round) and run the installer again."
  exit 1
fi
mv "$TMP" "$BIN/phone_share.py"
printf '#!/bin/sh\nexec "%s" "%s" "$@"\n' "$PY" "$BIN/phone_share.py" > "$BIN/phone-share"
chmod +x "$BIN/phone-share"

if [ -n "$TERMUX_VERSION" ] && [ ! -d "$HOME/storage/shared" ]; then
  echo "Allow storage access in the popup..."
  termux-setup-storage || true
fi

echo
echo "✅ Installed. Run:  phone-share"
echo "   Optional extras: pkg install python-pillow ffmpeg libqrencode aria2"
case ":$PATH:" in *":$BIN:"*) ;; *) echo "   (add $BIN to your PATH)";; esac
