#!/bin/bash
# Builds "Kick Farmer.app" (macOS) into ./dist. Builds in a temp folder because macOS
# file tags in Documents break code signing.
set -euo pipefail
cd "$(dirname "$0")"
[ -x .venv/bin/python ] || ./setup.sh
.venv/bin/pip install -q -r requirements-app.txt
TMP="$(mktemp -d)"
.venv/bin/pyinstaller kickfarmer.spec --noconfirm --log-level ERROR --distpath "$TMP/dist" --workpath "$TMP/work"
xattr -cr "$TMP/dist/Kick Farmer.app"
codesign -s - --force --deep "$TMP/dist/Kick Farmer.app"
rm -rf "dist/Kick Farmer.app"; mkdir -p dist
ditto "$TMP/dist/Kick Farmer.app" "dist/Kick Farmer.app"
rm -rf "$TMP"
echo "Built dist/Kick Farmer.app"
