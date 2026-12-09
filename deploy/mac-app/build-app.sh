#!/usr/bin/env bash
# build-app.sh: build build/ZebraWork.app (#350).
#
#   deploy/mac-app/build-app.sh
#
# Release build with SwiftPM, then the bundle: Info.plist (LSUIElement, com.zebra.work.app), the
# binary, and the scripts the app drives under Contents/Resources/src/deploy/mac-container/ (the
# repo layout, so zebra-work.sh finds pg/roles.sql and the egress Containerfile with no repo
# checkout). Signed ad-hoc by default.
#
# Environment:
#   CODESIGN_IDENTITY   signing identity ("Developer ID Application: …"); default "-" (ad-hoc,
#                       runs on this Mac only)
#   NOTARY_PROFILE      notarytool keychain profile (xcrun notarytool store-credentials …); when
#                       set with a Developer ID identity, the app is notarised and stapled
#   ZEBRA_APP_VERSION   CFBundleShortVersionString [git describe, else 0.0.0]
#   ZEBRA_APP_ALLOW_MISSING=1  build even if a bundled script is missing (development only)
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
MC="$REPO/deploy/mac-container"
OUT="$HERE/build"
APP="$OUT/ZebraWork.app"
IDENTITY="${CODESIGN_IDENTITY:--}"
VERSION="${ZEBRA_APP_VERSION:-$(git -C "$REPO" describe --tags --always 2>/dev/null || echo 0.0.0)}"
BUILD_NUMBER="$(git -C "$REPO" rev-list --count HEAD 2>/dev/null || echo 1)"

log() { printf '== %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

log "swift build -c release"
(cd "$HERE" && swift build -c release)
BIN="$(cd "$HERE" && swift build -c release --show-bin-path)/ZebraWork"
[ -x "$BIN" ] || die "no binary at $BIN"

log "Assembling $APP"
mkdir -p "$OUT"
if [ -e "$APP" ]; then mv "$APP" "$OUT/.old-$$" && /bin/rm -r "$OUT/.old-$$"; fi
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN" "$APP/Contents/MacOS/ZebraWork"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleIdentifier</key><string>com.zebra.work.app</string>
  <key>CFBundleName</key><string>Zebra Work</string>
  <key>CFBundleDisplayName</key><string>Zebra Work</string>
  <key>CFBundleExecutable</key><string>ZebraWork</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>${VERSION}</string>
  <key>CFBundleVersion</key><string>${BUILD_NUMBER}</string>
  <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>LSUIElement</key><true/>
  <key>LSApplicationCategoryType</key><string>public.app-category.developer-tools</string>
  <key>NSHumanReadableCopyright</key><string>Zebra Work: the sandboxed work Zebra.</string>
</dict>
</plist>
PLIST

# Bundled scripts, in the repo layout.
DEST="$APP/Contents/Resources/src/deploy/mac-container"
mkdir -p "$DEST"
need() {  # need SRC DEST-RELATIVE
  if [ -e "$MC/$1" ]; then
    mkdir -p "$(dirname "$DEST/$1")"
    cp -R "$MC/$1" "$DEST/$1"
  elif [ "${ZEBRA_APP_ALLOW_MISSING:-0}" = 1 ]; then
    echo "WARNING: $MC/$1 missing; the app will not work without it" >&2
  else
    die "$MC/$1 is missing (ZEBRA_APP_ALLOW_MISSING=1 to build anyway)"
  fi
}
need zebra-work.sh
need pg
need egress
need work.env.example
need hostproxy
need bedrock-token/bedrock_token.py
chmod +x "$DEST/zebra-work.sh"
find "$DEST" -name '__pycache__' -prune -exec /bin/rm -r {} +

log "Signing ($( [ "$IDENTITY" = - ] && echo ad-hoc || echo "$IDENTITY"))"
SIGN=(codesign --force --sign "$IDENTITY")
if [ "$IDENTITY" != - ]; then SIGN+=(--options runtime --timestamp); fi
"${SIGN[@]}" "$APP"
codesign --verify --strict --verbose=1 "$APP"
log "Launch check"
"$APP/Contents/MacOS/ZebraWork" --check-bundle

if [ -n "${NOTARY_PROFILE:-}" ]; then
  [ "$IDENTITY" != - ] || die "notarisation needs a Developer ID identity (CODESIGN_IDENTITY)"
  log "Notarising with profile $NOTARY_PROFILE"
  ditto -c -k --keepParent "$APP" "$OUT/ZebraWork-notarize.zip"
  xcrun notarytool submit "$OUT/ZebraWork-notarize.zip" --keychain-profile "$NOTARY_PROFILE" --wait
  xcrun stapler staple "$APP"
  /bin/rm "$OUT/ZebraWork-notarize.zip"
fi

log "Built $APP ($VERSION)"
