#!/bin/bash

PYINSTALLER_VERSION="6.22.3"

SCRIPT_PATH="$(dirname "$(readlink -f "$0")")"
BUILD_PATH="$(mktemp -d)"
trap 'rm -rf "$BUILD_PATH"' EXIT

python3 -c 'import gi; gi.require_version("Gtk", "3.0"); from gi.repository import Gtk' > /dev/null 2>&1 || { echo "Python 3 with PyGObject and GTK3 is required."; exit 1; }

cd "$BUILD_PATH" || exit 1

echo "Installing PyInstaller..."
python3 -m venv --system-site-packages venv || { echo "Failed to create the Python environment."; exit 1; }
venv/bin/pip install -q --no-cache-dir --disable-pip-version-check "pyinstaller==$PYINSTALLER_VERSION" || { echo "Failed to install PyInstaller."; exit 1; }

cat > porteux-installer.spec <<EOF
a = Analysis(
    ["$SCRIPT_PATH/porteux-installer.py"],
    hooksconfig={"gi": {"icons": ["Adwaita"], "themes": ["Adwaita"], "languages": ["en_US", "pt_BR", "es", "de", "fr", "it", "ru", "zh_CN", "ja"], "module-versions": {"Gtk": "3.0"}}},
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, name="porteux-installer", strip=True, upx=False, console=False)
EOF

echo "Creating binary..."
venv/bin/pyinstaller -y --log-level ERROR --distpath "$SCRIPT_PATH" --workpath work porteux-installer.spec || { echo "Failed to create binary."; exit 1; }
chmod 755 "$SCRIPT_PATH/porteux-installer"

echo "Finished successfully: $SCRIPT_PATH/porteux-installer"
