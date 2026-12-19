#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
if [[ $(uname -m) != x86_64 ]]; then
    echo 'Build the AppImage on x86-64.' >&2
    exit 1
fi
: "${APPIMAGETOOL:?Set APPIMAGETOOL to the official appimagetool AppImage}"
python3 packaging/icon.py
version=$(python3 -c 'from homenetlens import APP_VERSION; print(APP_VERSION)')
python3 -m PyInstaller --noconfirm --clean --onedir --name HomeNetLens \
    --distpath build/appimage --workpath build/pyinstaller-linux --specpath build homenetlens.py
appdir=build/HomeNetLens.AppDir
mkdir -p "$appdir/usr/lib/homenetlens" dist
cp -a build/appimage/HomeNetLens/. "$appdir/usr/lib/homenetlens/"
install -m 644 packaging/HomeNetLens.desktop "$appdir/HomeNetLens.desktop"
install -m 644 packaging/homenetlens.png "$appdir/homenetlens.png"
ln -sf homenetlens.png "$appdir/.DirIcon"
ln -sf usr/lib/homenetlens/HomeNetLens "$appdir/AppRun"
args=()
if [[ -n ${APPIMAGE_RUNTIME_FILE:-} ]]; then
    args+=(--runtime-file "$APPIMAGE_RUNTIME_FILE")
fi
ARCH=x86_64 APPIMAGE_EXTRACT_AND_RUN=1 "$APPIMAGETOOL" "${args[@]}" "$appdir" \
    "dist/HomeNetLens-${version}-linux-x86_64.AppImage"
(
    cd dist
    sha256sum "HomeNetLens-${version}-linux-x86_64.AppImage" > SHA256SUMS-linux.txt
)
