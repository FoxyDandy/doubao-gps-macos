#!/bin/bash
# Build a standalone macOS app bundle AND a .dmg installer.
# Run this ON the MacBook — a .app / .dmg can only be produced on macOS
# (PyInstaller, codesign and hdiutil are macOS-only; Windows cannot make them).
#
#   chmod +x build_macos.sh && ./build_macos.sh
#
# Output:
#   dist/Doubao GPS.app
#   dist/Doubao GPS.dmg      <- drag-and-drop installer
set -euo pipefail
cd "$(dirname "$0")"

echo "=== 1/4 dependencies"
if [ ! -d ".venv" ]; then python3 -m venv .venv; fi
./.venv/bin/python -m pip install -U pip >/dev/null
./.venv/bin/python -m pip install -U -r requirements.txt pyinstaller

META_FLAGS=""
for _d in apple-compress click flask itsdangerous markupsafe opentelemetry-api packaging pyimg4 werkzeug pymobiledevice3; do
  META_FLAGS="$META_FLAGS --copy-metadata $_d"
done

echo "=== 2/4 building worker (console binary)"
rm -rf build_worker dist_worker
./.venv/bin/pyinstaller --noconfirm --clean --console --onefile --name gps_worker \
  --collect-all pymobiledevice3 $META_FLAGS \
  --distpath dist_worker --workpath build_worker --specpath build_worker \
  location_worker.py

echo "=== 3/4 building app bundle"
rm -rf build dist
./.venv/bin/pyinstaller --noconfirm --clean --windowed --name "Doubao GPS" \
  --add-data "web:web" \
  --add-binary "dist_worker/gps_worker:." \
  --hidden-import location_worker \
  --collect-all pymobiledevice3 $META_FLAGS \
  --collect-all webview \
  app.py

APP="dist/Doubao GPS.app"
DMG="dist/Doubao GPS.dmg"

echo "=== ad-hoc signing (no Apple Developer account needed)"
codesign --force --deep --sign - "$APP" || echo "WARN: codesign failed, app may still run"

echo "=== 4/4 building dmg"
STAGE="dist/dmg-stage"
rm -rf "$STAGE" "$DMG"
mkdir -p "$STAGE"
cp -R "$APP" "$STAGE/"
ln -s /Applications "$STAGE/Applications"   # drag-and-drop target
hdiutil create -volname "Doubao GPS" -srcfolder "$STAGE" -ov -format UDZO "$DMG"
rm -rf "$STAGE"

echo
echo "OK"
echo "  app : $(pwd)/$APP"
echo "  dmg : $(pwd)/$DMG"
echo
echo "Install: double-click the dmg, drag 'Doubao GPS' into Applications."
echo "First launch of an unsigned app: right-click the app -> Open (or run"
echo "  xattr -dr com.apple.quarantine \"/Applications/Doubao GPS.app\""
echo "if macOS says it is damaged / from an unidentified developer)."
