#!/bin/bash

MSYS2_MIRROR="https://repo.msys2.org/mingw/ucrt64"
PACKAGE_PREFIX="mingw-w64-ucrt-x86_64-"
PACKAGES="python python-gobject gtk3 adwaita-icon-theme pyinstaller zstd"

SCRIPT_PATH="$(dirname "$(readlink -f "$0")")"
INSTALLER_PATH="$(dirname "$SCRIPT_PATH")"

for tool in curl tar zstd wine wineserver; do
	command -v $tool > /dev/null 2>&1 || { echo "Required tool not found: $tool"; exit 1; }
done

BUILD_PATH="$(mktemp -d -p "$INSTALLER_PATH")"
export WINEPREFIX="$BUILD_PATH/wine" WINEDEBUG=-all WINEDLLOVERRIDES="mscoree=;mshtml=" WINEPATH="Z:$BUILD_PATH/root/ucrt64/bin"
trap 'wineserver -k > /dev/null 2>&1; rm -rf "$BUILD_PATH"' EXIT
mkdir -p "$BUILD_PATH/db" "$BUILD_PATH/packages" "$BUILD_PATH/root"

cd "$BUILD_PATH" || exit 1

curl -fsSL --retry 5 --retry-all-errors -o ucrt64.db "$MSYS2_MIRROR/ucrt64.db" && tar -xf ucrt64.db -C db || { echo "Failed to download the MSYS2 package list."; exit 1; }
awk 'FNR == 1 { if (name) print name, file, depends, provides; name = file = section = ""; depends = provides = "-" }
	/^%/ { section = $0; next }
	/^$/ { next }
	section == "%NAME%" { name = $0 }
	section == "%FILENAME%" { file = $0 }
	section == "%DEPENDS%" { sub(/[<>=].*/, ""); depends = depends "," $0 }
	section == "%PROVIDES%" { sub(/[<>=].*/, ""); provides = provides "," $0 }
	END { print name, file, depends, provides }' db/*/desc > index.txt

queue=$(for package in $PACKAGES; do echo "$PACKAGE_PREFIX$package"; done)
seen=" "
files=""
while [ "$queue" ]; do
	set -- $queue
	name=$1
	shift
	queue="$*"
	case "$seen" in *" $name "*) continue ;; esac
	[ "$name" = "-" ] && continue
	line=$(awk -v name="$name" '$1 == name { print; found = 1; exit } !other { n = split($4, provides, ","); for (i = 2; i <= n; i++) if (provides[i] == name) other = $0 } END { if (!found && other) print other }' index.txt)
	[ "$line" ] || { echo "Package not found: $name"; exit 1; }
	set -- $line
	seen="$seen$name $1 "
	files="$files $2"
	queue="$queue ${3//,/ }"
done

echo "Installing MSYS2 packages..."
total=$(echo $files | wc -w)
count=0
for file in $files; do
	curl -fsSL --retry 5 --retry-all-errors -o "packages/$file" "$MSYS2_MIRROR/$file" || { echo; echo "Failed to download $file."; exit 1; }
	tar -xf "packages/$file" -C root --exclude='.*' || { echo; echo "Failed to extract $file."; exit 1; }
	count=$((count + 1))
	printf "\r%d/%d downloaded" $count $total
done
echo

cat > porteux-installer.spec <<EOF
a = Analysis(
    ["Z:$INSTALLER_PATH/windows/startup.py"],
    pathex=["Z:$INSTALLER_PATH"],
    binaries=[("Z:$BUILD_PATH/root/ucrt64/bin/zstd.exe", ".")],
    excludes=["linux"],
    hooksconfig={"gi": {"icons": ["Adwaita"], "themes": ["Adwaita"], "languages": ["en_US", "pt_BR", "es", "de", "fr", "it", "ru", "zh_CN", "ja"], "module-versions": {"Gtk": "3.0"}}},
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, name="windows-installer", upx=False, console=False, uac_admin=True)
EOF

echo "Creating binary..."
wine root/ucrt64/bin/python.exe -m PyInstaller -y --log-level ERROR --distpath dist --workpath work porteux-installer.spec 2>&1 | grep -v "Gdk-WARNING\|^$"
[ -f dist/windows-installer.exe ] || { echo "Failed to create binary."; exit 1; }

cp dist/windows-installer.exe "$INSTALLER_PATH/" || exit 1

echo "Finished successfully: $INSTALLER_PATH/windows-installer.exe"
