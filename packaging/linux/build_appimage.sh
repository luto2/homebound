#!/usr/bin/env bash
# Wrap the PyInstaller folder (dist/homebound) into dist/Homebound-<version>-x86_64.AppImage.
# Run after the PyInstaller build. Uses $APPIMAGETOOL, else downloads appimagetool into build/.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
APPDIR=build/AppDir
TOOL="${APPIMAGETOOL:-build/appimagetool-x86_64.AppImage}"
TOOL_VERSION=1.9.1          # with its checksum: a new version changes both lines
RUNTIME_VERSION=20251108    # the part that starts the AppImage; appimagetool would fetch the newest build unchecked
RUNTIME_SHA256=2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d
TOOL_SHA256=ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0

[ -x dist/homebound/homebound ] || { echo "dist/homebound is missing: run PyInstaller first" >&2; exit 1; }
VERSION="$(dist/homebound/homebound --version | awk '{print $2}')"
if [ ! -x "$TOOL" ]; then
    mkdir -p build
    curl -fsSL -o "$TOOL.download" "https://github.com/AppImage/appimagetool/releases/download/$TOOL_VERSION/appimagetool-x86_64.AppImage"
    echo "$TOOL_SHA256  $TOOL.download" | sha256sum --check --quiet
    chmod +x "$TOOL.download"
    mv "$TOOL.download" "$TOOL"
fi

RUNTIME="build/runtime-x86_64-$RUNTIME_VERSION"
if [ ! -f "$RUNTIME" ]; then
    mkdir -p build
    curl -fsSL -o "$RUNTIME.download" "https://github.com/AppImage/type2-runtime/releases/download/$RUNTIME_VERSION/runtime-x86_64"
    echo "$RUNTIME_SHA256  $RUNTIME.download" | sha256sum --check --quiet
    mv "$RUNTIME.download" "$RUNTIME"
fi

rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/lib" "$APPDIR/usr/share/applications" \
         "$APPDIR/usr/share/icons/hicolor/256x256/apps" "$APPDIR/usr/share/icons/hicolor/scalable/apps"
cp -a dist/homebound "$APPDIR/usr/lib/homebound"
# GitHub's Python comes with 26 MB of debug symbols; nothing else in the folder has any
find "$APPDIR/usr/lib/homebound/_internal" -type f \( -name 'libpython*' -o -path '*/lib-dynload/*.so' \) \
    -exec strip --strip-debug {} +
cp packaging/linux/AppRun "$APPDIR/AppRun"
cp packaging/linux/homebound.desktop "$APPDIR/homebound.desktop"
cp packaging/linux/homebound.desktop "$APPDIR/usr/share/applications/"
cp packaging/icons/homebound.png "$APPDIR/homebound.png"
cp packaging/icons/homebound.png "$APPDIR/usr/share/icons/hicolor/256x256/apps/"
cp packaging/icons/homebound.svg "$APPDIR/usr/share/icons/hicolor/scalable/apps/"
ln -s homebound.png "$APPDIR/.DirIcon"

# CI runners have no FUSE; extract-and-run works everywhere
APPIMAGE_EXTRACT_AND_RUN=1 ARCH=x86_64 "$TOOL" --no-appstream --runtime-file "$RUNTIME" \
    --comp zstd --mksquashfs-opt -Xcompression-level --mksquashfs-opt 22 --mksquashfs-opt -b --mksquashfs-opt 512K \
    "$APPDIR" "dist/Homebound-$VERSION-x86_64.AppImage"
