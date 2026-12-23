#!/usr/bin/env bash
set -euo pipefail
APP="${1:?usage: build_dmg.sh APP.app VERSION OUTPUT.dmg}"
VERSION="${2:-0.1.0}"
OUTPUT="${3:-Skydive-${VERSION}-universal.dmg}"
cd "$(dirname "$0")/.."
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
cp -R "$APP" "$STAGE/Skydive.app"
ln -s /Applications "$STAGE/Applications"
hdiutil create -volname "Skydive" -srcfolder "$STAGE" -ov -format UDZO "$OUTPUT"
hdiutil verify "$OUTPUT"
ls -lh "$OUTPUT"
