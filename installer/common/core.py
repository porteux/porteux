import functools
import hashlib
import json
import os
import re
import ssl
import sys
import time
import urllib.request

from common.translations import TRANSLATIONS

FROZEN = getattr(sys, "frozen", False)
APP_COMMAND = [sys.executable] if FROZEN else [sys.executable, os.path.abspath(sys.argv[0])]
APP_DIR = os.path.dirname(os.path.abspath(APP_COMMAND[-1]))

MIB = 1024 * 1024
BOOT_SIZE_MIB = 500
BOOT_START_SECTOR = 2048
DATA_LABEL = "PorteuX"
BOOT_LABEL = "PORTEUXBOOT"
LANGUAGES = ("pt_BR", "es", "de", "fr", "it", "ru", "zh_CN", "ja")
TEXT = {}

GRUB = {
    "boot_dir": "boot/porteux",
    "files": ["boot/porteux/initrd.zst", "boot/porteux/porteux.cfg", "boot/grub/boot.img", "boot/grub/core.img"],
    "skip": {"boot/grub/eltorito.img", "boot/grub/efi.img", "boot/grub/boot_hybrid.img", "boot/grub/grub.cfg"},
}
SYSLINUX = {
    "boot_dir": "boot/syslinux",
    "files": ["boot/syslinux/initrd.zst", "boot/syslinux/porteux.cfg", "boot/porteux-installer-for-linux.run"],
    "skip": {"boot/syslinux/isolinux.boot"},
}
COMMON_FILES = ["EFI/BOOT/bootx64.efi", "porteux/porteux.cfg"]
COMMON_SKIP = {"porteux/create-iso.sh"}
OLD_FILES = "porteux-old"
OLD_BOOT_PATHS = ["boot", "EFI/BOOT", "porteux"]
OLD_DATA_PATHS = ["porteux"]
PORTEUX_BOOT_MARKERS = ["boot/porteux/porteux.cfg", "boot/syslinux/porteux.cfg"]
RELEASES_URL = "https://api.github.com/repos/porteux/porteux/releases/latest"
ISO_PATTERN = re.compile(r"porteux-([\d.]+)-current-([a-z]+)-.+-x86_64\.iso")
SPIN_NAMES = {"cinnamon": "Cinnamon", "cosmic": "COSMIC", "gnome": "GNOME", "kde": "KDE", "lxde": "LXDE",
              "lxqt": "LXQt", "mate": "MATE", "xfce": "Xfce"}
CA_FILES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/ca-bundle.pem",
            "/etc/ssl/cert.pem")

FILESYSTEMS = [
    {
        "id": "ext4",
        "title": "ext4",
        "recommended": True,
        "pros": "Saves changes automatically, fastest, survives unplugging",
        "cons": "Windows and macOS can't read it",
    },
    {
        "id": "exfat",
        "title": "exFAT",
        "pros": "Read/write on Windows, macOS and Linux, files over 4 GB",
        "cons": "No automatic saving of changes, may corrupt if unplugged",
    },
    {
        "id": "ntfs",
        "title": "NTFS",
        "pros": "Read/write on Windows, files over 4 GB, survives unplugging",
        "cons": "No automatic saving of changes, read-only on macOS, slower",
    },
    {
        "id": "vfat",
        "title": "FAT32",
        "pros": "Works on almost any device",
        "cons": "No automatic saving of changes, 4 GB file limit, may corrupt if unplugged",
    },
]


class InstallError(Exception):
    pass


def tr(text, **values):
    text = TEXT.get(text, text)
    return text.format(**values) if values else text


def environment_languages():
    return [value for variable in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG")
            for value in os.environ.get(variable, "").split(":")]


def set_language(codes):
    global TEXT
    for value in codes:
        code = value.split(".")[0].split("@")[0]
        language = code.split("_")[0]
        if not language or code in ("C", "POSIX"):
            continue
        if language == "en" or code in ("zh_TW", "zh_HK"):
            return
        choice = code if code in LANGUAGES else next((c for c in LANGUAGES if c.split("_")[0] == language), None)
        if choice:
            index = LANGUAGES.index(choice)
            TEXT = {key: values[index] for key, values in TRANSLATIONS.items()}
            return


def check_source(path):
    porteux_dir = os.path.isdir(os.path.join(path, "boot/porteux"))
    layout = SYSLINUX if os.path.isdir(os.path.join(path, "boot/syslinux")) and not porteux_dir else GRUB
    missing = [f for f in layout["files"] + COMMON_FILES if not os.path.isfile(os.path.join(path, f))]
    if not os.path.isdir(os.path.join(path, "porteux/base")):
        missing.append("porteux/base")
    return layout, missing


def copy_sizes(items):
    return [sum(size for _, dest, _, size in items if dest == d) for d in (0, 1)]


def space_checks(first, data, items):
    boot_bytes, data_bytes = (n + 16 * MIB for n in copy_sizes(items))
    if data is first:
        return [(first, OLD_BOOT_PATHS + PORTEUX_BOOT_MARKERS, boot_bytes + data_bytes)]
    return [(first, OLD_BOOT_PATHS + PORTEUX_BOOT_MARKERS, boot_bytes), (data, OLD_DATA_PATHS, data_bytes)]


def old_file_flags(found):
    foreign = any(n in found for n in ("boot", "EFI/BOOT")) and not any(n in found for n in PORTEUX_BOOT_MARKERS)
    return any(n in found for n in OLD_BOOT_PATHS + OLD_DATA_PATHS), foreign


def grub_boot_code(source, mbr):
    with open(os.path.join(source, "boot/grub/boot.img"), "rb") as f:
        boot = f.read(512)
    with open(os.path.join(source, "boot/grub/core.img"), "rb") as f:
        core = f.read()
    if len(core) > (BOOT_START_SECTOR - 1) * 512:
        raise InstallError(tr("core.img is too big to fit before the first partition."))
    mbr = bytearray(mbr)
    mbr[0:3] = boot[0:3]
    mbr[90:440] = boot[90:440]
    mbr[102:104] = b"\x90\x90"
    return bytes(mbr), core


def cpio_entries(data):
    entries, pos = [], 0
    while True:
        header = data[pos:pos + 110]
        if len(header) < 110 or header[:6] not in (b"070701", b"070702"):
            raise InstallError(tr("The initrd looks broken (no linuxrc)."))
        fields = [int(header[6 + 8 * i:14 + 8 * i], 16) for i in range(13)]
        name_end = pos + 110 + fields[11]
        name = data[pos + 110:name_end - 1]
        end = (((name_end + 3) & ~3) + fields[6] + 3) & ~3
        if name == b"TRAILER!!!":
            return entries
        entries.append((name.removeprefix(b"./"), fields[0], data[pos:end]))
        pos = end


def cpio_entry(name, ino, mode, body):
    name += b"\0"
    values = (ino, mode, 0, 0, 1, int(time.time()), len(body), 0, 0, 0, 0, len(name), 0)
    entry = b"070701" + b"".join(b"%08X" % v for v in values) + name
    entry += b"\0" * (-len(entry) % 4) + body
    return entry + b"\0" * (-len(entry) % 4)


def initrd_with_uuid(data, uuid):
    entries = [e for e in cpio_entries(data) if e[0] != b"uuid"]
    if not any(name == b"linuxrc" for name, _, _ in entries):
        raise InstallError(tr("The initrd looks broken (no linuxrc)."))
    archive = (b"".join(raw for _, _, raw in entries)
               + cpio_entry(b"uuid", max(ino for _, ino, _ in entries) + 1, 0o100644, (uuid + "\n").encode())
               + cpio_entry(b"TRAILER!!!", 0, 0, b""))
    return archive + b"\0" * (-len(archive) % 512)


def plan_copy(source, layout):
    skipped = layout["skip"] | COMMON_SKIP
    items = []
    for top, dest in (("boot", 0), ("EFI", 0), ("porteux", 1)):
        for root, dirs, files in os.walk(os.path.join(source, top)):
            dirs.sort()
            rel_root = os.path.relpath(root, source)
            items.append(("dir", dest, rel_root, 0))
            for name in sorted(files):
                rel = os.path.join(rel_root, name)
                if rel.replace(os.sep, "/") not in skipped:
                    items.append(("file", dest, rel, os.path.getsize(os.path.join(root, name))))
    return items


@functools.cache
def https_context():
    context = ssl.create_default_context()
    cafile = next((f for f in CA_FILES if os.path.isfile(f)), None)
    if cafile and not context.cert_store_stats()["x509_ca"]:
        context.load_verify_locations(cafile)
    return context


def open_url(url, headers=None, timeout=30):
    request = urllib.request.Request(url, headers={"User-Agent": "porteux-installer", **(headers or {})})
    return urllib.request.urlopen(request, timeout=timeout, context=https_context())


def fetch_spins():
    with open_url(RELEASES_URL, {"Accept": "application/vnd.github+json"}, 15) as r:
        release = json.load(r)
    spins = []
    for asset in release.get("assets", []):
        match = ISO_PATTERN.fullmatch(asset["name"])
        if match:
            spins.append({"title": f"PorteuX {match[1]} {SPIN_NAMES.get(match[2], match[2].capitalize())}",
                          "key": asset["name"], "desktop": match[2], "name": asset["name"], "url": asset["browser_download_url"],
                          "size": asset["size"], "sha256": (asset.get("digest") or "").removeprefix("sha256:")})
    return sorted(spins, key=lambda spin: spin["title"].lower())


def iso_path(spin):
    return os.path.join(APP_DIR, spin["name"])


def downloaded_iso(spin):
    path = iso_path(spin)
    return path if not spin.get("broken") and os.path.isfile(path) and os.path.getsize(path) == spin["size"] else None


def hash_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(MIB):
            digest.update(chunk)
    return digest
