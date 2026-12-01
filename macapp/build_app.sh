#!/bin/bash
# Lookout.app 빌드 (한 번만 실행하면 됨). 이후엔 더블클릭/Dock으로 실행.
set -euo pipefail
cd "$(dirname "$0")"
REPO_DIR="$(cd .. && pwd)"   # update.sh가 있는 lookout repo 경로 (앱에 기록)
APP="Lookout.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

echo "→ 아이콘 생성…"
swiftc -O gen_icon.swift -o gen_icon -framework Cocoa
./gen_icon
iconutil -c icns Lookout.iconset -o "$APP/Contents/Resources/Lookout.icns"
rm -rf gen_icon Lookout.iconset

echo "→ 알림음 생성…"
python3 gen_sound.py "$APP/Contents/Resources/Lookout.wav"

echo "→ swiftc 컴파일…"
swiftc -O main.swift -o "$APP/Contents/MacOS/Lookout" -framework Cocoa -framework WebKit \
  -framework UserNotifications

cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>Lookout</string>
  <key>CFBundleDisplayName</key><string>Lookout</string>
  <key>CFBundleIdentifier</key><string>io.lookout.app</string>
  <key>CFBundleExecutable</key><string>Lookout</string>
  <key>CFBundleIconFile</key><string>Lookout</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>NSPrincipalClass</key><string>NSApplication</string>
  <key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
  <!-- 백엔드 알림을 이 앱 이름·아이콘으로 띄운다(src/notify.py 가 이 키를 보고 앱에 맡긴다) -->
  <key>LookoutNotify</key><true/>
</dict></plist>
PLIST

# 앱이 update.sh를 찾을 수 있도록 repo 경로 기록
/usr/libexec/PlistBuddy -c "Add :LookoutRepoDir string $REPO_DIR" "$APP/Contents/Info.plist"

# 버전은 git 태그가 유일한 출처다. 플리스트에 손으로 적어 두면 코드와 따로 늙는다
# (실제로 1.1 이 박힌 채 수십 커밋을 갔다). CFBundleShortVersionString 은 숫자여야
# 하므로 태그만 쓰고, 태그 뒤 커밋까지 붙은 정확한 이름은 LookoutBuild 로 따로 둔다.
TAG=$(git describe --tags --abbrev=0 2>/dev/null || echo v0.0.0)
BUILD=$(git describe --tags --always --dirty 2>/dev/null || git rev-parse --short HEAD)
/usr/libexec/PlistBuddy -c "Add :CFBundleShortVersionString string ${TAG#v}" "$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Add :CFBundleVersion string ${TAG#v}" "$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Add :LookoutBuild string $BUILD" "$APP/Contents/Info.plist"
echo "  버전 $BUILD"

echo "→ ad-hoc 코드서명…"
codesign --force --deep --sign - "$APP" 2>/dev/null || echo "  (codesign 생략 — 실행엔 지장 없음)"

# 기존 Hermes.app 잔재 제거
rm -rf "/Applications/Hermes.app" "$HOME/Applications/Hermes.app" 2>/dev/null || true

# 설치: /Applications 시도, 실패하면 ~/Applications.
# 기존 설치본을 먼저 제거(cp -R 중첩 방지) 후 복사.
DEST="/Applications"
rm -rf "$DEST/$APP" 2>/dev/null
if cp -R "$APP" "$DEST/" 2>/dev/null; then
  echo "✅ 설치: $DEST/$APP"
else
  DEST="$HOME/Applications"; mkdir -p "$DEST"
  rm -rf "$DEST/$APP"
  cp -R "$APP" "$DEST/"
  echo "✅ 설치: $DEST/$APP (/Applications 권한 없어 사용자 폴더에 설치)"
fi
rm -rf "$APP"   # 로컬 빌드 산출물 제거 — Launchpad/Spotlight 중복 표시 방지
echo "→ 실행: open \"$DEST/$APP\"  (또는 Spotlight에서 'Lookout')"
