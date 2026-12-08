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
curl -fsSL "$URL" -o "$BIN/phone_share.py"
printf '#!/bin/sh\nexec "%s" "%s" "$@"\n' "$PY" "$BIN/phone_share.py" > "$BIN/phone-share"
chmod +x "$BIN/phone-share"

if [ -n "$TERMUX_VERSION" ] && [ ! -d "$HOME/storage/shared" ]; then
  echo "Allow storage access in the popup..."
  termux-setup-storage || true
fi

echo
echo "✅ Installed. Run:  phone-share"
echo "   Optional extras: pkg install python-pillow ffmpeg libqrencode"
case ":$PATH:" in *":$BIN:"*) ;; *) echo "   (add $BIN to your PATH)";; esac
