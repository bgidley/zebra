#!/usr/bin/env bash
# build-pkg.sh: build build/ZebraWork.pkg, installing Zebra Work.app into /Applications (#350).
#
#   deploy/mac-app/build-pkg.sh            (runs build-app.sh first unless SKIP_APP_BUILD=1)
#
# The postinstall (pkg-scripts/postinstall) retires the old com.zebra.* launchd jobs of the
# console user and opens the app.
#
# Environment:
#   PKG_SIGN_IDENTITY   "Developer ID Installer: …" to sign the product archive; unset = unsigned
#   NOTARY_PROFILE      notarytool keychain profile; with PKG_SIGN_IDENTITY, notarise and staple
#   SKIP_APP_BUILD=1    package the existing build/ZebraWork.app
#   plus build-app.sh's CODESIGN_IDENTITY / ZEBRA_APP_VERSION
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="$HERE/build"
APP="$OUT/ZebraWork.app"

log() { printf '== %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[ "${SKIP_APP_BUILD:-0}" = 1 ] || "$HERE/build-app.sh"
[ -d "$APP" ] || die "no $APP: run build-app.sh"
VERSION="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$APP/Contents/Info.plist")"

STAGE="$(mktemp -d "${TMPDIR:-/tmp}/zebrawork-pkg.XXXXXX")"
trap '/bin/rm -r "$STAGE"' EXIT
mkdir -p "$STAGE/root"
ditto "$APP" "$STAGE/root/ZebraWork.app"

# Not relocatable: otherwise Installer "upgrades" whatever copy it finds (e.g. this build folder)
# instead of installing into /Applications.
pkgbuild --analyze --root "$STAGE/root" "$STAGE/component.plist" >/dev/null
plutil -replace 0.BundleIsRelocatable -bool false "$STAGE/component.plist"

chmod +x "$HERE/pkg-scripts/postinstall"
log "pkgbuild"
pkgbuild --root "$STAGE/root" --component-plist "$STAGE/component.plist" \
  --install-location /Applications --scripts "$HERE/pkg-scripts" \
  --identifier com.zebra.work.pkg --version "$VERSION" "$STAGE/ZebraWork-component.pkg"

log "productbuild"
PB=(productbuild --package "$STAGE/ZebraWork-component.pkg")
if [ -n "${PKG_SIGN_IDENTITY:-}" ]; then PB+=(--sign "$PKG_SIGN_IDENTITY"); fi
"${PB[@]}" "$OUT/ZebraWork.pkg"

if [ -n "${NOTARY_PROFILE:-}" ] && [ -n "${PKG_SIGN_IDENTITY:-}" ]; then
  log "Notarising the package"
  xcrun notarytool submit "$OUT/ZebraWork.pkg" --keychain-profile "$NOTARY_PROFILE" --wait
  xcrun stapler staple "$OUT/ZebraWork.pkg"
fi

log "Built $OUT/ZebraWork.pkg ($VERSION)"
