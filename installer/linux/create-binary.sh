#!/bin/bash

SLACKWARE_MIRROR="https://mirrors.slackware.com/slackware/slackware64-15.0"
PACKAGES="aaa_base aaa_libraries glibc bash coreutils sed grep binutils elfutils nghttp2 libunistring e2fsprogs
	cyrus-sasl patchelf expat openssl-solibs python3 python-pip glib2 gobject-introspection pygobject3 gtk+3
	gdk-pixbuf2 pango cairo harfbuzz fontconfig freetype fribidi graphite2 brotli pixman libxml2 libwebp atk
	at-spi2-atk at-spi2-core dbus elogind libepoxy libglvnd libxkbcommon wayland util-linux libX11 libxcb libXau
	libXdmcp libXext libXi libXfixes libXrender libXcursor libXdamage libXcomposite libXrandr libXinerama
	adwaita-icon-theme hicolor-icon-theme"

SCRIPT_PATH="$(dirname "$(readlink -f "$0")")"
INSTALLER_PATH="$(dirname "$SCRIPT_PATH")"
export PATH="$PATH:/sbin:/usr/sbin"

for tool in curl installpkg unshare python3; do
	command -v $tool > /dev/null 2>&1 || { echo "Required tool not found: $tool"; exit 1; }
done

[ "$INSIDE_NAMESPACE" ] || INSIDE_NAMESPACE=1 exec unshare -rm "$(readlink -f "$0")" "$@"

BUILD_PATH="$(mktemp -d -p "$INSTALLER_PATH")"
ROOT_PATH="$BUILD_PATH/root"
trap 'rm -rf --one-file-system "$BUILD_PATH"' EXIT
mkdir -p "$ROOT_PATH/build/common" "$ROOT_PATH/build/linux" "$BUILD_PATH/packages"
mount -t tmpfs none /run/lock || exit 1

cd "$BUILD_PATH" || exit 1

curl -fsSL --retry 5 --retry-all-errors -o patches.txt "$SLACKWARE_MIRROR/patches/PACKAGES.TXT" && curl -fsSL --retry 5 --retry-all-errors -o main.txt "$SLACKWARE_MIRROR/PACKAGES.TXT" || { echo "Failed to download the Slackware package lists."; exit 1; }

echo "Installing Slackware 15.0 packages..."
total=$(echo $PACKAGES | wc -w)
count=0
for package in $PACKAGES; do
	file=$(awk -v name="$package" '/^PACKAGE NAME:/ { file = $3 } /^PACKAGE LOCATION:/ { short = file; sub(/-[^-]+-[^-]+-[^-]+$/, "", short); if (short == name) { print substr($3, 3) "/" file; exit } }' patches.txt main.txt)
	[ "$file" ] || { echo; echo "Package not found: $package"; exit 1; }
	curl -fsSL --retry 5 --retry-all-errors -o "packages/${file##*/}" "$SLACKWARE_MIRROR/$file" || { echo; echo "Failed to download $package."; exit 1; }
	count=$((count + 1))
	printf "\r%d/%d downloaded" $count $total
	installpkg --terse --root "$ROOT_PATH" "packages/${file##*/}" > /dev/null 2>&1 || { echo; echo "Failed to install $package."; exit 1; }
done
echo

cp /etc/resolv.conf "$ROOT_PATH/etc/" || exit 1
cp "$INSTALLER_PATH"/common/*.py "$ROOT_PATH/build/common/" || exit 1
cp "$SCRIPT_PATH"/*.py "$ROOT_PATH/build/linux/" || exit 1
python3 -c 'import sys, gi; gi.require_version("GdkPixbuf", "2.0"); from gi.repository import GdkPixbuf; GdkPixbuf.Pixbuf.new_from_file_at_size(sys.argv[1], 256, 256).savev(sys.argv[2], "png", [], [])' "$INSTALLER_PATH/common/icon.svg" "$ROOT_PATH/build/common/icon.png" || { echo "Failed to create the icon."; exit 1; }

cat > "$ROOT_PATH/build/porteux-installer.spec" <<EOF
a = Analysis(
    ["/build/linux/startup.py"],
    pathex=["/build"],
    datas=[("/build/common/icon.png", "common")],
    excludes=["windows"],
    hooksconfig={"gi": {"icons": ["Adwaita"], "themes": ["Adwaita"], "languages": ["en_US", "pt_BR", "es", "de", "fr", "it", "ru", "zh_CN", "ja"], "module-versions": {"Gtk": "3.0"}}},
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, name="linux-installer", strip=True, upx=False, console=False)
EOF

cat > "$ROOT_PATH/build/build.sh" <<EOF
ldconfig
patchelf --remove-needed libcrypt.so.1 /usr/lib64/libpython3.9.so.1.0 || exit 1
cd /build || exit 1
python3 -m pip install -qq --target /build/pyinstaller pyinstaller || { echo "Failed to install PyInstaller."; exit 1; }
PYTHONPATH=/build/pyinstaller python3 -m PyInstaller -y --log-level ERROR --distpath /build/dist --workpath /build/work porteux-installer.spec || { echo "Failed to create binary."; exit 1; }
EOF

echo "Creating binary..."
unshare -m sh -c 'mount --rbind /dev "$1/dev" && mount --rbind /proc "$1/proc" && exec chroot "$1" /usr/bin/env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin HOME=/tmp LANG=C.UTF-8 /bin/bash /build/build.sh' sh "$ROOT_PATH" || exit 1

cp "$ROOT_PATH/build/dist/linux-installer" "$INSTALLER_PATH/" || exit 1
chmod 755 "$INSTALLER_PATH/linux-installer"

echo "Finished successfully: $INSTALLER_PATH/linux-installer"
