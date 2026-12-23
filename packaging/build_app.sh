#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
ARCH="${1:-$(uname -m)}"
VERSION="${SKYDIVE_VERSION:-0.1.0}"
mkdir -p packaging
.venv/bin/python packaging/make_icon.py packaging/Skydive.icns
.venv/bin/python -m PyInstaller --noconfirm --clean \
  --distpath "dist/${ARCH}" --workpath "build/${ARCH}" \
  --log-level WARN packaging/Skydive.spec
APP="dist/${ARCH}/Skydive.app"
codesign --force --deep --sign - "$APP"
codesign --verify --deep --strict "$APP" || true
lipo -archs "$APP/Contents/MacOS/Skydive"
echo "Built $APP"
