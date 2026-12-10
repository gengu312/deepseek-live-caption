#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
VERSION="${VERSION:-1.0.0}"
APP_NAME="DeepSeek 实时字幕.app"
INSTALL_DIR="${INSTALL_DIR:-/Applications}"
APP_PATH="$INSTALL_DIR/$APP_NAME"
MAKE_DMG=0

for arg in "$@"; do
  case "$arg" in
    --dmg) MAKE_DMG=1 ;;
  esac
done

echo "Building $APP_PATH (v$VERSION) from $ROOT_DIR ..."
pkill -x "DeepSeekLiveCaption" 2>/dev/null || true
sleep 0.3

rm -rf "$APP_PATH"
mkdir -p "$APP_PATH/Contents/MacOS" "$APP_PATH/Contents/Resources"

swiftc -O \
  "$ROOT_DIR/src/main.swift" \
  -framework AppKit \
  -framework WebKit \
  -framework CoreAudio \
  -framework AudioToolbox \
  -framework AVFoundation \
  -o "$APP_PATH/Contents/MacOS/DeepSeekLiveCaption"

cp "$ROOT_DIR/src/ui.html" "$APP_PATH/Contents/Resources/ui.html"
cp "$ROOT_DIR/src/worker.py" "$APP_PATH/Contents/Resources/worker.py"
chmod +x "$APP_PATH/Contents/Resources/worker.py"

ICON_PLIST_ENTRY=""
if [ -f "$ROOT_DIR/assets/AppIcon.icns" ]; then
  cp "$ROOT_DIR/assets/AppIcon.icns" "$APP_PATH/Contents/Resources/AppIcon.icns"
  ICON_PLIST_ENTRY="  <key>CFBundleIconFile</key>
  <string>AppIcon</string>"
fi

cat << EOF > "$APP_PATH/Contents/Info.plist"
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>DeepSeek 实时字幕</string>
  <key>CFBundleDisplayName</key>
  <string>DeepSeek 实时字幕</string>
  <key>CFBundleIdentifier</key>
  <string>com.local.deepseek-live-caption</string>
  <key>CFBundleVersion</key>
  <string>${VERSION}</string>
  <key>CFBundleShortVersionString</key>
  <string>${VERSION}</string>
  <key>CFBundleExecutable</key>
  <string>DeepSeekLiveCaption</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
${ICON_PLIST_ENTRY}
  <key>LSMinimumSystemVersion</key>
  <string>14.2</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAudioCaptureUsageDescription</key>
  <string>用于捕获 Zoom、Google Meet 等会议软件的系统声音以进行本地语音识别与 DeepSeek 实时翻译。</string>
  <key>NSMicrophoneUsageDescription</key>
  <string>当您开启“系统声音 + 麦克风”模式时，用于同步记录您的发言并写入双语逐字稿。</string>
</dict>
</plist>
EOF

codesign --force --deep --sign - "$APP_PATH"
echo "Built & signed: $APP_PATH"

if [ "$MAKE_DMG" -eq 1 ]; then
  DIST_DIR="$ROOT_DIR/dist"
  STAGE_DIR="$DIST_DIR/dmg_stage"
  DMG_PATH="$DIST_DIR/DeepSeek-Live-Caption-v${VERSION}-arm64.dmg"
  rm -rf "$STAGE_DIR" "$DMG_PATH"
  mkdir -p "$STAGE_DIR"
  ditto "$APP_PATH" "$STAGE_DIR/$APP_NAME"
  ln -s /Applications "$STAGE_DIR/Applications"
  hdiutil create -volname "DeepSeek 实时字幕 v${VERSION}" \
    -srcfolder "$STAGE_DIR" \
    -ov -format UDZO \
    "$DMG_PATH"
  rm -rf "$STAGE_DIR"
  echo "Created DMG: $DMG_PATH"
fi
