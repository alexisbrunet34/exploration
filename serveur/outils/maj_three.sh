#!/usr/bin/env bash
# Régénère la copie locale de three.js utilisée par le viewer 3D.
# Le site n'appelle aucun serveur externe : three.js et le décodeur Draco
# sont servis par le serveur de validation lui-même.
#
# Usage : serveur/outils/maj_three.sh [version]   (nécessite Node.js / npx)
set -euo pipefail

VERSION="${1:-0.186.1}"
ICI="$(cd "$(dirname "$0")" && pwd)"
DEST="$ICI/../static/vendor/three"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

cd "$TMP"
npm init -y >/dev/null
npm install --silent "three@$VERSION" esbuild@0.25.12
cp "$ICI/three-entree.js" entree.js

mkdir -p "$DEST/draco"
npx esbuild entree.js --bundle --format=esm --minify --legal-comments=eof \
    --outfile="$DEST/three-viewer.min.js"
cp node_modules/three/examples/jsm/libs/draco/draco_wasm_wrapper.js \
   node_modules/three/examples/jsm/libs/draco/draco_decoder.wasm "$DEST/draco/"
cp node_modules/three/LICENSE "$DEST/LICENSE"
echo "three.js $VERSION" > "$DEST/VERSION"
ls -la "$DEST" "$DEST/draco"
