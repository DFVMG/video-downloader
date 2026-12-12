#!/bin/bash
# Builds "#1 Video App" on this Mac and installs it in Applications.
#
#   In Terminal:   bash build_mac.sh
#
# Takes about 5-10 minutes the first time (it installs Python and the build
# tools through Homebrew), and a few minutes after that. An app built on your
# own Mac opens without the Privacy & Security "Open Anyway" step.
set -euo pipefail
cd "$(dirname "$0")"

APP_NAME="#1 Video App"
PYVER="3.12"
LOCAL_BUILD=32          # newer than the last GitHub release, older than the next one
if [ "$(uname -m)" = arm64 ]; then ARCH=arm64; else ARCH=amd64; fi

say()  { printf "\n\033[1;33m==> %s\033[0m\n" "$1"; }
fail() { printf "\n\033[1;31mStopped: %s\033[0m\n" "$1"; exit 1; }

# --- Homebrew -----------------------------------------------------------------
if ! command -v brew >/dev/null 2>&1; then
  for b in /opt/homebrew/bin/brew /usr/local/bin/brew; do
    [ -x "$b" ] && eval "$("$b" shellenv)"
  done
fi
if ! command -v brew >/dev/null 2>&1; then
  echo "Homebrew is needed. Paste this into Terminal, then run this script again:"
  echo '  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
  exit 1
fi

say "Checking Python and its window toolkit (first run can take a few minutes)…"
for pkg in "python@$PYVER" "python-tk@$PYVER"; do
  brew list "$pkg" >/dev/null 2>&1 || brew install "$pkg"
done
PY="$(brew --prefix "python@$PYVER")/bin/python$PYVER"
"$PY" -c "import tkinter; tkinter.Tcl()" || fail "Python's window toolkit isn't working."

# --- Build tools --------------------------------------------------------------
say "Setting up build tools…"
[ -d .venv ] || "$PY" -m venv .venv
V=".venv/bin/python"
"$V" -m pip install -q -U pip
"$V" -m pip install -q -U pyinstaller "yt-dlp[default,curl-cffi]" pillow certifi libtorrent
echo "yt-dlp $("$V" -m yt_dlp --version)"
"$V" torrent_tab.py || fail "the torrent engine didn't pass its self-test."
"$V" make_icon.py

# --- ffmpeg (self-contained build, bundled inside the app) --------------------
say "Getting ffmpeg ($ARCH)…"
if [ ! -x ffmpeg ] || [ ! -x ffprobe ] || [ ! -x ffplay ]; then
  for t in ffmpeg ffprobe ffplay; do
    curl -fsSL --retry 3 -o "$t.zip" \
      "https://ffmpeg.martin-riedl.de/redirect/latest/macos/$ARCH/release/$t.zip"
    rm -rf "x_$t" && mkdir "x_$t" && unzip -o -q "$t.zip" -d "x_$t"
    find "x_$t" -type f -name "$t" -exec mv {} . \;
    chmod +x "$t"; rm -rf "x_$t" "$t.zip"
  done
fi
./ffmpeg -hide_banner -version | head -1

# --- Codec test (so the Convert tab only offers combinations that work) -------
say "Test-encoding every format/codec combination (2-3 minutes)…"
"$V" convert_tab.py --matrix "$PWD/ffmpeg" codec_support.json codec-test-results.txt >/dev/null \
  || fail "core codecs failed - see codec-test-results.txt"
sed -n 2p codec-test-results.txt

say "Building the on-device recognition helper…"
if [ "$ARCH" = arm64 ]; then T=arm64-apple-macos11; else T=x86_64-apple-macos11; fi
swiftc -O -target "$T" -o clip_vision clip_vision.swift && ./clip_vision version || rm -f clip_vision

echo "{\"build\": $LOCAL_BUILD, \"repo\": \"DFVMG/video-downloader\"}" > build_info.json

# --- Build the app --------------------------------------------------------------
say "Building $APP_NAME.app…"
rm -rf build dist
.venv/bin/pyinstaller --noconfirm --clean --log-level WARN \
  --windowed \
  --name "$APP_NAME" \
  --icon app_icon.icns \
  --osx-bundle-identifier com.dfvmg.videodownloader \
  --add-binary "ffmpeg:." \
  --add-binary "ffprobe:." \
  --add-binary "ffplay:." \
  $( [ -x deno/deno ] && echo --add-binary deno/deno:deno ) \
  --collect-submodules yt_dlp \
  --collect-all yt_dlp_ejs \
  --collect-all libtorrent \
  --collect-all curl_cffi \
  --hidden-import torrent_tab \
  --hidden-import convert_tab \
  --hidden-import app_update \
  --hidden-import pdf_export \
  --hidden-import clips_tab \
  --hidden-import inline_player \
  --hidden-import audio_meter \
  --hidden-import upscale_tab \
  --hidden-import cleanup \
  --hidden-import sort_tab \
  --hidden-import music \
  --hidden-import scene_lookup \
  $( [ -x clip_vision ] && echo --add-binary clip_vision:. ) \
  --add-data "codec_support.json:." \
  --add-data "build_info.json:." \
  --collect-data certifi \
  video_downloader.py
codesign --force --deep --sign - "dist/$APP_NAME.app"

say "Self-test of the finished app…"
"dist/$APP_NAME.app/Contents/MacOS/$APP_NAME" --selftest || fail "the app didn't pass its self-test."

# --- Install ----------------------------------------------------------------------
say "Installing…"
osascript -e 'quit app "Video Downloader"' >/dev/null 2>&1 || true
osascript -e "quit app \"$APP_NAME\"" >/dev/null 2>&1 || true
sleep 2

DEST="/Applications"
[ -w "$DEST" ] || { DEST="$HOME/Applications"; mkdir -p "$DEST"; }

# The old "Video Downloader" goes to the Trash (recoverable), not deleted
if [ -d "$DEST/Video Downloader.app" ]; then
  osascript -e "tell application \"Finder\" to delete POSIX file \"$DEST/Video Downloader.app\"" \
    >/dev/null 2>&1 && echo "Moved the old 'Video Downloader' to the Trash."
fi
rm -rf "$DEST/$APP_NAME.app"
ditto "dist/$APP_NAME.app" "$DEST/$APP_NAME.app"
rm -rf build "$APP_NAME.spec"

say "Done! $APP_NAME is in $DEST and is opening now."
echo "Your settings, saved torrents and download engine carry over."
open "$DEST/$APP_NAME.app"
