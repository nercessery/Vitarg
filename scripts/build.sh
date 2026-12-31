#!/bin/bash
# One-step Linux build script for Vitarg:
# venv -> dependencies -> fetch Linux ELF tools (FFmpeg, FFprobe, Pandoc) -> PyInstaller -> self-test -> tar.gz package
set -euo pipefail

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

ARCH="$(uname -m)"
PKG_NAME="Vitarg-linux-${ARCH}.tar.gz"

echo "=== [1/5] Preparing Python Virtual Environment ==="
if [ ! -d ".venv" ]; then
    python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
python3 -m pip install --upgrade pip --quiet
python3 -m pip install PySide6 pillow pillow_heif py7zr python-docx pymupdf pypdf requests pyinstaller --quiet

echo "=== [2/5] Fetching Standalone Linux ELF Conversion Tools (FFmpeg, FFprobe, Pandoc) ==="
python3 "$SCRIPT_DIR/fetch_tools.py" --platform linux --dest "$REPO_ROOT/tools"
chmod +x "$REPO_ROOT/tools/ffmpeg" "$REPO_ROOT/tools/ffprobe" "$REPO_ROOT/tools/pandoc"

echo "=== [3/5] Building Standalone Linux ELF Binary with PyInstaller ==="
rm -rf build dist
pyinstaller --noconfirm --clean --windowed --name Vitarg \
    --add-data "assets:assets" \
    --collect-submodules vitarg \
    --collect-all pillow_heif --collect-all py7zr --collect-all fitz --collect-all pymupdf \
    run_vitarg.py

mkdir -p dist/Vitarg/tools dist/Vitarg/installer dist/Vitarg/assets
cp -r "$REPO_ROOT/tools/." dist/Vitarg/tools/
cp install.sh uninstall.sh dist/Vitarg/
cp installer/setup_wizard.py dist/Vitarg/installer/
cp assets/vitarg.png dist/Vitarg/assets/ || true
find dist/Vitarg -type f \( -name "*.exe" -o -name "*.bat" -o -name "*.dll" \) -delete
chmod +x dist/Vitarg/tools/ffmpeg dist/Vitarg/tools/ffprobe dist/Vitarg/tools/pandoc
chmod +x dist/Vitarg/Vitarg dist/Vitarg/install.sh dist/Vitarg/uninstall.sh

echo "=== [4/5] Running Offscreen Self-Test ==="
QT_QPA_PLATFORM=offscreen ./dist/Vitarg/Vitarg --selftest
cat /tmp/vitarg-selftest.txt
echo ""

echo "=== [5/5] Packaging dist/${PKG_NAME} ==="
EXE_COUNT="$(find dist/Vitarg -type f -name "*.exe" | wc -l)"
if [ "$EXE_COUNT" -ne 0 ]; then
    echo "Error: Windows executable files detected in Linux distribution!" >&2
    find dist/Vitarg -type f -name "*.exe" >&2
    exit 1
fi
tar -czvf "dist/${PKG_NAME}" -C dist Vitarg
(cd dist && sha256sum "${PKG_NAME}" > "${PKG_NAME}.sha256")
echo "=== Build Completed Successfully: dist/${PKG_NAME} ==="
echo "=== SHA-256: $(cat "dist/${PKG_NAME}.sha256") ==="
