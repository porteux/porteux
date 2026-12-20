#!/usr/bin/env python3
import contextlib
import functools
import glob
import hashlib
import io
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request

FROZEN = getattr(sys, "frozen", False)
APP_COMMAND = [sys.executable] if FROZEN else [sys.executable, os.path.abspath(__file__)]
APP_DIR = os.path.dirname(os.path.abspath(APP_COMMAND[-1]))
MS_MOVE = 8192
CLONE_NEWNS = 0x20000
SESSION_VARIABLES = ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
                     "LANG", "LANGUAGE", "LC_ALL", "LC_MESSAGES")


def elevate():
    if os.geteuid() == 0 or sys.argv[1:2] == ["--choose"] or not shutil.which("pkexec"):
        return
    if "XAUTHORITY" not in os.environ and os.path.isfile(os.path.expanduser("~/.Xauthority")):
        os.environ["XAUTHORITY"] = os.path.expanduser("~/.Xauthority")
    env = [f"{k}={os.environ[k]}" for k in SESSION_VARIABLES if k in os.environ]
    args = [os.path.abspath(a) if os.path.exists(a) else a for a in sys.argv[1:]]
    os.execvp("pkexec", ["pkexec", "env", *env, *APP_COMMAND, *args])


def unescape(path):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), path)


def read_mounts(pid):
    mounts = {}
    with open(f"/proc/{pid}/mountinfo", errors="surrogateescape") as f:
        for x in (line.split() for line in f):
            end = x.index("-", 6)
            mounts[x[0]] = (x[1], unescape(x[4]), x[2], unescape(x[end + 2]),
                            any(o.startswith("shared:") for o in x[6:end]))
    return mounts


def unmount_in(pid, ids):
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)

    def call(name, *args):
        if getattr(libc, name)(*[os.fsencode(a) if isinstance(a, str) else a for a in args]):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), args[0])

    def move(source, target):
        call("mount", source, target, None, MS_MOVE, None)

    mounts = read_mounts(pid)
    root = os.open(f"/proc/{pid}/root", os.O_RDONLY)
    with open(f"/proc/{pid}/ns/mnt") as ns:
        call("setns", ns.fileno(), CLONE_NEWNS)
    os.fchdir(root)
    os.chroot(".")

    def chain(i):
        found = []
        while i in mounts and i not in found:
            found.append(i)
            i = mounts[i][0]
        return found

    def inside(path, base):
        return path == base or path.startswith(base.rstrip("/") + "/")

    def layers(i):
        count, top = 1, i
        while top := next((m for m, (parent, point, *_) in mounts.items()
                           if parent == top and point == mounts[i][1]), None):
            count += 1
        return count

    def holder(path):
        found = [m for m, (_, point, *_) in mounts.items() if inside(path, point)]
        deepest = max(len(mounts[m][1]) for m in found)
        found = [m for m in found if len(mounts[m][1]) == deepest]
        return next(m for m in found if not any(mounts[n][0] == m for n in found))

    def usable(path, covers):
        return (os.path.isdir(path) and os.access(path, os.W_OK) and not mounts[holder(path)][4]
                and not any(inside(path, mounts[m][1]) for m in covers))

    for below in sorted((chain(i) for i in ids if i in mounts), key=len, reverse=True):
        target = mounts[below[0]][1]
        covers = sorted((m for m, (parent, point, *_) in mounts.items()
                         if m not in below and parent in below and inside(target, point)),
                        key=lambda m: len(mounts[m][1]))
        spare = next((d for d in ("/tmp", "/run", "/dev", "/") if usable(d, covers)), None)
        if covers and not spare:
            raise OSError(f"no private writable folder to move the mounts over {target} aside")
        moved = []
        try:
            for cover in covers:
                for _ in range(layers(cover)):
                    moved.append((mounts[cover][1], tempfile.mkdtemp(prefix="porteux-move-", dir=spare)))
                    move(*moved[-1])
            call("umount2", target, 0)
            del mounts[below[0]]
        finally:
            for point, spot in reversed(moved):
                try:
                    move(spot, point)
                    os.rmdir(spot)
                except OSError as e:
                    print(f"couldn't put {point} back: {e}", file=sys.stderr)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--unmount-in"]:
        try:
            unmount_in(sys.argv[2], sys.argv[3:])
        except Exception as e:
            sys.exit(str(e))
        sys.exit(0)
    elevate()


def session_user():
    uid = int(os.environ.get("PKEXEC_UID") or os.environ.get("SUDO_UID") or 0)
    return pwd.getpwuid(uid) if uid else None


def parent_pid(pid):
    with open(f"/proc/{pid}/stat") as f:
        return int(f.read().rsplit(")", 1)[1].split()[1])


def user_session_env(uid, keys=("DBUS_SESSION_BUS_ADDRESS",)):
    pids = []
    pid = os.getppid()
    try:
        while pid > 1:
            pids.append(pid)
            pid = parent_pid(pid)
    except (OSError, ValueError, IndexError):
        pass
    pids += sorted(int(p) for p in os.listdir("/proc") if p.isdigit())
    for pid in pids:
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            with open(f"/proc/{pid}/environ", "rb") as f:
                env = dict(v.split(b"=", 1) for v in f.read().split(b"\0") if b"=" in v)
        except OSError:
            continue
        if any(k.encode() in env for k in keys):
            return {k.decode(errors="replace"): v.decode(errors="replace") for k, v in env.items()}
    return {}


def adopt_user_display():
    user = session_user()
    if os.geteuid() != 0 or not user:
        return
    session = user_session_env(user.pw_uid, ("WAYLAND_DISPLAY", "DISPLAY"))
    for key in ("WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DISPLAY", "XAUTHORITY"):
        if key not in os.environ and key in session:
            os.environ[key] = session[key]
    xauthority = os.path.join(user.pw_dir, ".Xauthority")
    if "XAUTHORITY" not in os.environ and os.path.isfile(xauthority):
        os.environ["XAUTHORITY"] = xauthority
    os.environ.setdefault("GSETTINGS_BACKEND", "memory")
    os.environ.setdefault("NO_AT_BRIDGE", "1")


adopt_user_display()

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, GLib, Gtk, Pango

try:
    gi.require_version("GLibUnix", "2.0")
    from gi.repository import GLibUnix
    signal_add = GLibUnix.signal_add
except (ValueError, ImportError):
    signal_add = GLib.unix_signal_add

MIB = 1024 * 1024
BOOT_SIZE_MIB = 500
BOOT_START_SECTOR = 2048
GUEST_UID = 1000
GUEST_GID = 100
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
REQUIRED_TOOLS = ["sfdisk", "lsblk", "losetup", "blkid", "findmnt", "blockdev", "mount", "umount", "zstd", "cpio"]
FAT32_MKFS = [["mkfs.fat", "-F", "32"], ["mkfs.vfat", "-F", "32"]]
DATA_FS_TYPES = {"ext2", "ext3", "ext4", "xfs", "vfat", "exfat", "ntfs"}
LINUX_FS_TYPES = {"ext2", "ext3", "ext4", "xfs"}
SYSTEM_PATHS = ("/", "/usr", "/home", "/boot", "/boot/efi")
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
        "type": "83",
        "mkfs": [["mkfs.ext4", "-F", "-q", "-L", DATA_LABEL]],
        "pros": "Saves changes automatically, fastest, survives unplugging",
        "cons": "Windows and macOS can't read it",
    },
    {
        "id": "exfat",
        "title": "exFAT",
        "type": "7",
        "mkfs": [["mkfs.exfat", "-L", DATA_LABEL]],
        "pros": "Read/write on Windows, macOS and Linux, files over 4 GB",
        "cons": "No automatic saving of changes, may corrupt if unplugged",
    },
    {
        "id": "ntfs",
        "title": "NTFS",
        "type": "7",
        "mkfs": [["mkfs.ntfs", "-Q", "-F", "-L", DATA_LABEL], ["mkntfs", "-Q", "-F", "-L", DATA_LABEL]],
        "pros": "Read/write on Windows, files over 4 GB, survives unplugging",
        "cons": "No automatic saving of changes, read-only on macOS, slower",
    },
    {
        "id": "vfat",
        "title": "FAT32",
        "type": "c",
        "mkfs": [cmd + ["-n", DATA_LABEL.upper()] for cmd in FAT32_MKFS],
        "pros": "Works on almost any device",
        "cons": "No automatic saving of changes, 4 GB file limit, may corrupt if unplugged",
    },
]


class InstallError(Exception):
    pass


def tr(text, **values):
    text = TEXT.get(text, text)
    return text.format(**values) if values else text


def set_language():
    global TEXT
    for variable in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        for value in os.environ.get(variable, "").split(":"):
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


def find_tool(candidates):
    return next((cmd for cmd in candidates if shutil.which(cmd[0])), None)


def external_env():
    bundle = getattr(sys, "_MEIPASS", None)
    if not bundle:
        return dict(os.environ)
    env = {}
    for key, value in os.environ.items():
        parts = [part for part in value.split(os.pathsep) if bundle not in part]
        if parts:
            env[key] = os.pathsep.join(parts)
    return env


def run(cmd, log=None, input=None, env=None):
    if log:
        log("$ " + shlex.join(cmd))
    r = subprocess.run(cmd, input=input, capture_output=True, text=True,
                       env=external_env() if env is None else env)
    output = (r.stdout + r.stderr).strip()
    if log and output:
        log(output)
    return r


def run_json(cmd, key):
    out = run(cmd).stdout
    return json.loads(out)[key] if out.strip() else []


def lsblk(dev, columns, *options):
    return run_json(["lsblk", "-J", "-l", "-p", *options, "-o", columns, *([dev] if dev else [])], "blockdevices")


def mount_targets(dev, writable=False):
    found = run_json(["findmnt", "-J", "-l", "-S", dev, "-o", "TARGET,OPTIONS"], "filesystems")
    return [m["target"] for m in found if not writable or "rw" in m["options"].split(",")]


def foreign_mounts(devices):
    own = os.readlink("/proc/self/ns/mnt")
    numbers = {d["maj:min"] for d in devices}
    names = {d["name"] for d in devices}
    seen, found = set(), []
    for info in glob.glob("/proc/[0-9]*/mountinfo"):
        pid = info.split("/")[2]
        with contextlib.suppress(OSError, ValueError):
            ns = os.readlink(f"/proc/{pid}/ns/mnt")
            root = os.stat(f"/proc/{pid}/root")
            if ns == own or (ns, root.st_dev, root.st_ino) in seen:
                continue
            seen.add((ns, root.st_dev, root.st_ino))
            targets = {i: point for i, (_, point, number, source, _) in read_mounts(pid).items()
                       if number in numbers or source in names}
            if targets:
                with open(f"/proc/{pid}/comm") as f:
                    found.append((pid, f.read().strip(), targets))
    return found


def swap_devices():
    with open("/proc/swaps") as f:
        return {line.split()[0] for line in f.readlines()[1:]}


def loop_devices():
    return run_json(["losetup", "-J", "-O", "NAME,BACK-FILE,BACK-MAJ:MIN"], "loopdevices")


def check_source(path):
    porteux_dir = os.path.isdir(os.path.join(path, "boot/porteux"))
    layout = SYSLINUX if os.path.isdir(os.path.join(path, "boot/syslinux")) and not porteux_dir else GRUB
    missing = [f for f in layout["files"] + COMMON_FILES if not os.path.isfile(os.path.join(path, f))]
    if not os.path.isdir(os.path.join(path, "porteux/base")):
        missing.append("porteux/base")
    return layout, missing


def extract_makeself(run_path, names, target):
    with open(run_path, "rb") as f:
        data = f.read()
    skip = re.search(rb'^skip="(\d+)"', data, re.M)
    size = re.search(rb'^filesizes="(\d+)"', data, re.M)
    if not skip or not size:
        raise InstallError(tr("{file} isn't a makeself archive.", file=run_path))
    offset = 0
    for _ in range(int(skip.group(1))):
        offset = data.index(b"\n", offset) + 1
    payload = data[offset:offset + int(size.group(1))]
    if payload.startswith(b"\x28\xb5\x2f\xfd"):
        payload = subprocess.run(["zstd", "-dc"], input=payload, capture_output=True, check=True).stdout
    paths = {}
    with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
        for member in tar.getmembers():
            name = os.path.basename(member.name)
            if name in names and member.isfile():
                paths[name] = os.path.join(target, name)
                with open(paths[name], "wb") as out:
                    out.write(tar.extractfile(member).read())
    return paths


def disk_of(dev):
    name = os.path.basename(os.path.realpath(dev))
    node = os.path.realpath(f"/sys/class/block/{name}")
    if not os.path.exists(node):
        return set()
    if os.path.exists(os.path.join(node, "partition")):
        return {"/dev/" + os.path.basename(os.path.dirname(node))}
    slaves = os.listdir(os.path.join(node, "slaves")) if os.path.isdir(os.path.join(node, "slaves")) else []
    if slaves:
        return set().union(*(disk_of("/dev/" + slave) for slave in slaves))
    return {"/dev/" + name}


def device_of_path(path):
    return run(["findmnt", "-no", "SOURCE", "-T", path]).stdout.strip().split("[")[0]


def devices_of_paths(paths):
    by_id = {}
    for path in paths:
        with contextlib.suppress(OSError):
            by_id.setdefault(os.stat(path).st_dev, path)
    devices = set()
    for st_dev, path in by_id.items():
        block = f"/sys/dev/block/{os.major(st_dev)}:{os.minor(st_dev)}"
        if os.path.exists(block):
            devices.add("/dev/" + os.path.basename(os.path.realpath(block)))
        else:
            devices.add(device_of_path(path))
    return devices


def system_disks(source):
    paths = [p for p in SYSTEM_PATHS if os.path.exists(p)] + ([source] if source else [])
    devices = swap_devices()
    with open("/proc/mounts") as f:
        for line in f:
            dev, target = line.split()[:2]
            if target.startswith("/mnt/live/"):
                devices.add(dev)
    for branch in glob.glob("/sys/fs/aufs/si_*/br[0-9]*"):
        with contextlib.suppress(OSError), open(branch) as f:
            paths.append(f.read().strip().rsplit("=", 1)[0])
    for loop in loop_devices():
        block = f"/sys/dev/block/{loop.get('back-maj:min')}"
        if os.path.exists(block):
            devices.add("/dev/" + os.path.basename(os.path.realpath(block)))
        elif loop.get("back-file"):
            paths.append(loop["back-file"].removesuffix(" (deleted)"))
    devices.update(devices_of_paths(paths))
    return set().union(*(disk_of(d) for d in devices if d.startswith("/dev/")))


def list_disks(excluded):
    disks = []
    for d in lsblk(None, "NAME,TYPE,SIZE,VENDOR,MODEL,TRAN,RO,LOG-SEC", "-b", "-d"):
        size = int(d.get("size") or 0)
        if d["type"] != "disk" or str(d.get("ro")).lower() in ("1", "true") or size == 0:
            continue
        if d["name"] in excluded or d["name"].startswith("/dev/zram"):
            continue
        model = " ".join(" ".join(x for x in (d.get("vendor"), d.get("model")) if x).split())
        tran = f" ({d['tran'].upper()})" if d.get("tran") else ""
        disks.append({"path": d["name"], "size": size, "sector": int(d.get("log-sec") or 512),
                      "label": f"{model or d['name']} {GLib.format_size(size)}{tran}"})
    return disks


def partition_geometry(dev):
    values = []
    for field in ("start", "size"):
        with open(f"/sys/class/block/{os.path.basename(dev)}/{field}") as f:
            values.append(int(f.read()))
    return values


def probe(dev):
    r = run(["blkid", "-p", "-o", "export", dev])
    info = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    return info.get("TYPE", ""), info.get("VERSION", "")


def mount_dev(dev, fstype, target, readonly=False, log=None):
    options = ["-o", "ro"] if readonly else []
    attempts = [["mount", *options, dev, target]]
    if fstype == "ntfs":
        attempts.append(["mount", "-t", "ntfs3", *options, dev, target])
        if shutil.which("ntfs-3g"):
            attempts.append(["ntfs-3g", *options, dev, target])
    for cmd in attempts:
        if run(cmd, log).returncode:
            continue
        if readonly or target in mount_targets(dev, writable=True):
            return True
        run(["umount", target], log)
    return False


def inspect(dev, fstype, names):
    targets = mount_targets(dev)
    temp = None
    if not targets:
        temp = tempfile.mkdtemp(prefix="porteux-check-")
        if not mount_dev(dev, fstype, temp, readonly=True):
            os.rmdir(temp)
            return None, []
        targets = [temp]
    try:
        st = os.statvfs(targets[0])
        return st.f_bavail * st.f_frsize, [n for n in names if os.path.lexists(os.path.join(targets[0], n))]
    finally:
        if temp and not run(["umount", temp]).returncode:
            os.rmdir(temp)


def copy_sizes(items):
    return [sum(size for _, dest, _, size in items if dest == d) for d in (0, 1)]


def analyze_disk(path, source, layout, items):
    r = run(["sfdisk", "-J", path])
    if r.returncode or not r.stdout.strip():
        return None, tr("it has no partition table")
    table = json.loads(r.stdout)["partitiontable"]
    if table["label"] != "dos":
        return None, tr("it uses a {table} partition table, which can't boot on BIOS computers",
                        table=table["label"].upper())
    if table.get("sectorsize", 512) != 512:
        return None, tr("only drives with 512-byte sectors can boot on BIOS computers")
    parts = sorted(table.get("partitions", []), key=lambda p: p["start"])
    if not parts:
        return None, tr("it has no partitions")
    first = parts[0]
    number = int(re.search(r"(\d+)$", first["node"]).group(1))
    core_sectors = 0
    if layout is GRUB:
        core_sectors = (os.path.getsize(os.path.join(source, "boot/grub/core.img")) + 511) // 512
    if number > 4:
        return None, tr("the first partition is a logical partition")
    if first["start"] <= core_sectors:
        return None, tr("the first partition starts too early to fit the BIOS bootloader")
    if probe(first["node"]) != ("vfat", "FAT32"):
        return None, tr("the first partition isn't FAT32, which UEFI computers need")
    data, data_fs = first, "vfat"
    for p in parts[1:]:
        fstype = probe(p["node"])[0]
        if fstype in DATA_FS_TYPES:
            data, data_fs = p, fstype
            break
    for node in {first["node"], data["node"]}:
        if mount_targets(node) and not mount_targets(node, writable=True):
            return None, tr("{dev} is mounted read-only", dev=node)
    boot_bytes, data_bytes = (n + 16 * MIB for n in copy_sizes(items))
    if data is first:
        checks = [(first["node"], "vfat", OLD_BOOT_PATHS + PORTEUX_BOOT_MARKERS, boot_bytes + data_bytes)]
    else:
        checks = [(first["node"], "vfat", OLD_BOOT_PATHS + PORTEUX_BOOT_MARKERS, boot_bytes),
                  (data["node"], data_fs, OLD_DATA_PATHS, data_bytes)]
    found = []
    for node, fstype, names, needed in checks:
        free, present = inspect(node, fstype, names)
        if free is None:
            return None, tr("{dev} can't be mounted", dev=node)
        if free < needed:
            return None, tr("{dev} has {free} free, {needed} needed", dev=node,
                            free=GLib.format_size(free), needed=GLib.format_size(needed))
        found += present
    foreign = any(n in found for n in ("boot", "EFI/BOOT")) and not any(n in found for n in PORTEUX_BOOT_MARKERS)
    old = any(n in found for n in OLD_BOOT_PATHS + OLD_DATA_PATHS)
    return {"boot": first["node"], "number": number, "data": data["node"], "data_fs": data_fs,
            "old": old, "foreign": foreign}, None


def safe_analyze_disk(*args):
    try:
        return analyze_disk(*args)
    except Exception as e:
        return None, tr("the drive couldn't be checked ({error})", error=e)


def disk_contents(path):
    parts = [d for d in lsblk(path, "NAME,TYPE,SIZE,FSTYPE,LABEL") if d["type"] == "part"]
    if parts:
        return [" ".join(filter(None, (p["name"], p["size"], p.get("fstype"), p.get("label")))) for p in parts]
    if run(["blkid", "-p", path]).stdout.strip():
        return [tr("{path} has data", path=path)]
    return []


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
                if rel not in skipped:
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


def write_disk(disk, *chunks):
    with open(disk, "r+b") as dev:
        for offset, data in chunks:
            dev.seek(offset)
            dev.write(data)
        dev.flush()
        os.fsync(dev.fileno())


class IsoMount:
    def __init__(self, iso):
        self.path = tempfile.mkdtemp(prefix="porteux-iso-")
        script = ('trap "" INT TERM HUP; mount -o loop,ro "$1" "$2" || exit 1; echo; cat > /dev/null; '
                  'umount "$2" || umount -l "$2"; rmdir "$2"')
        self.helper = subprocess.Popen(["sh", "-c", script, "sh", iso, self.path], stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                       start_new_session=True)
        if self.helper.stdout.readline() != "\n":
            self.helper.wait()
            with contextlib.suppress(OSError):
                os.rmdir(self.path)
            raise OSError(self.helper.stderr.read().strip() or tr("mount failed"))

    def close(self):
        self.helper.stdin.close()
        self.helper.wait()


def choose_iso(parent=None, folder=None):
    dialog = Gtk.FileChooserDialog(title=tr("PorteuX ISO file"), parent=parent, action=Gtk.FileChooserAction.OPEN)
    if folder:
        dialog.set_current_folder(folder)
    dialog.add_buttons(tr("Cancel"), Gtk.ResponseType.CANCEL, tr("Open"), Gtk.ResponseType.OK)
    iso_filter = Gtk.FileFilter()
    iso_filter.set_name(tr("ISO images"))
    iso_filter.add_pattern("*.iso")
    iso_filter.add_pattern("*.ISO")
    dialog.add_filter(iso_filter)
    if not parent:
        dialog.set_keep_above(True)
    path = dialog.get_filename() if dialog.run() == Gtk.ResponseType.OK else None
    dialog.destroy()
    return path


def iso_file_of(path):
    dev = device_of_path(path)
    return next((loop.get("back-file") for loop in loop_devices() if loop["name"] == dev), None)


def user_env(user):
    env = {k: os.environ[k] for k in SESSION_VARIABLES if k in os.environ}
    session = user_session_env(user.pw_uid)
    for k in SESSION_VARIABLES:
        if k not in env and k in session:
            env[k] = session[k]
    bus = f"/run/user/{user.pw_uid}/bus"
    if "DBUS_SESSION_BUS_ADDRESS" not in env and os.path.exists(bus):
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    env.update(HOME=user.pw_dir, USER=user.pw_name, LOGNAME=user.pw_name, PATH=os.environ.get("PATH", "/usr/bin:/bin"))
    return {"env": env, "cwd": user.pw_dir, "user": user.pw_uid, "group": user.pw_gid,
            "extra_groups": os.getgrouplist(user.pw_name, user.pw_gid)}


def choose_as_user(user, folder):
    r = subprocess.run([*APP_COMMAND, "--choose", *([folder] if folder else [])], capture_output=True, text=True, **user_env(user))
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


PORTAL_THEME_SETTINGS = {
    "gtk-theme": "gtk-theme-name",
    "icon-theme": "gtk-icon-theme-name",
    "font-name": "gtk-font-name",
    "cursor-theme": "gtk-cursor-theme-name",
    "cursor-size": "gtk-cursor-theme-size",
}


def apply_user_theme():
    user = session_user()
    if not user:
        return
    cmd = ["gdbus", "call", "--session", "--timeout", "2", "--dest", "org.freedesktop.portal.Desktop",
           "--object-path", "/org/freedesktop/portal/desktop", "--method",
           "org.freedesktop.portal.Settings.ReadAll", "['org.gnome.desktop.interface']"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=5, **user_env(user))
        interface = GLib.Variant.parse(None, r.stdout.strip(), None, None).unpack()[0]["org.gnome.desktop.interface"]
    except (OSError, GLib.Error, KeyError, IndexError, subprocess.TimeoutExpired):
        return
    settings = Gtk.Settings.get_default()
    for key, name in PORTAL_THEME_SETTINGS.items():
        if key in interface:
            settings.set_property(name, interface[key])
    display = Gdk.Display.get_default()
    x11_dpi = display is not None and display.__gtype__.name == "GdkX11Display" and settings.props.gtk_xft_dpi > 0
    if "text-scaling-factor" in interface and not x11_dpi:
        settings.set_property("gtk-xft-dpi", int(interface["text-scaling-factor"] * 96 * 1024))


def open_as_user(path):
    user = session_user()
    subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, **(user_env(user) if user else {"env": external_env()}))


class Installer(Gtk.Window):
    def __init__(self, initial_source):
        super().__init__(title=tr("PorteuX Installer"))
        self.set_border_width(16)
        self.set_default_size(533, -1)
        self.source = None
        self.source_display = None
        self.iso_mount = None
        self.disks = {}
        self.analysis = None
        self.analysis_serial = 0
        self.analyzing = False
        self.busy = False
        self.mounts = []

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add(box)

        download = self.heading(tr("1. PorteuX ISO"))
        download.set_tooltip_text(tr("PorteuX ISO file downloaded"))
        box.pack_start(download, False, False, 0)
        row = Gtk.Box(spacing=6)
        self.spins = None
        self.local = None
        self.iso_error = None
        self.download_cancel = None
        self.iso_combo = Gtk.ComboBoxText(hexpand=True)
        cell = self.iso_combo.get_cells()[0]
        cell.set_property("ellipsize", Pango.EllipsizeMode.MIDDLE)
        self.iso_combo.set_cell_data_func(cell, lambda _layout, cell, model, it, *_: cell.set_property(
            "sensitive", model[it][1] != "info"))
        self.iso_combo.set_row_separator_func(lambda model, it, *_: model[it][1] == "separator")
        self.iso_changed = self.iso_combo.connect("changed", self.on_iso_changed)
        self.download_button = Gtk.Button(label=tr("Download"))
        self.download_button.connect("clicked", self.on_download)
        row.pack_start(self.iso_combo, True, True, 0)
        row.pack_start(self.download_button, False, False, 0)
        box.pack_start(row, False, False, 0)
        self.fill_iso_combo("info")

        destination = self.heading(tr("2. Destination"))
        destination.set_tooltip_text(tr("Storage unit where PorteuX will be installed"))
        box.pack_start(destination, False, False, 0)
        row = Gtk.Box(spacing=6)
        self.disk_combo = Gtk.ComboBoxText(hexpand=True)
        self.disk_combo.set_tooltip_text(tr("The drives running this system are not listed."))
        self.disk_changed = self.disk_combo.connect("changed", lambda *_: self.analyze())
        refresh_button = Gtk.Button(label=tr("Refresh"))
        refresh_button.connect("clicked", lambda *_: self.refresh_disks())
        row.pack_start(self.disk_combo, True, True, 0)
        row.pack_start(refresh_button, False, False, 0)
        css = Gtk.CssProvider()
        css.load_from_data(b"button { padding-left: 8px; padding-right: 8px; }")
        buttons = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        for button in (self.download_button, refresh_button):
            button.get_style_context().add_provider(css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            buttons.add_widget(button)
        box.pack_start(row, False, False, 0)
        self.controls = [self.iso_combo, refresh_button]
        self.drive_status = self.text("")
        self.drive_status.set_no_show_all(True)
        box.pack_start(self.drive_status, False, False, 0)
        self.keep_radio = Gtk.RadioButton.new_with_label(None, tr("Keep partitions and files (no formatting)"))
        self.erase_radio = Gtk.RadioButton.new_with_label_from_widget(
            self.keep_radio, tr("Erase the drive and create new partitions"))
        self.erase_radio.set_tooltip_text(tr("{size} MB FAT32 for booting, the rest for PorteuX", size=BOOT_SIZE_MIB))
        for button in (self.keep_radio, self.erase_radio):
            button.connect("toggled", lambda *_: self.update_state())
            box.pack_start(button, False, False, 0)

        self.fs_box = Gtk.Box(spacing=12, margin_start=26)
        box.pack_start(self.fs_box, False, False, 0)
        self.fs_buttons = []
        group = None
        for fs in FILESYSTEMS:
            tool = find_tool(fs["mkfs"])
            title = f"{fs['title']} {tr('(recommended)')}" if fs.get("recommended") else fs["title"]
            if not tool:
                title = tr("{title} (needs {tool})", title=title, tool=fs["mkfs"][0][0])
            button = Gtk.RadioButton.new_with_label_from_widget(group, title)
            group = group or button
            button.set_sensitive(tool is not None)
            button.set_tooltip_text(f"+ {tr(fs['pros'])}\n− {tr(fs['cons'])}")
            self.fs_box.pack_start(button, False, False, 0)
            self.fs_buttons.append((fs, button))
        next((b for _, b in self.fs_buttons if b.get_sensitive()), group).set_active(True)
        for _, button in self.fs_buttons:
            button.connect("toggled", lambda *_: self.update_state())

        self.progress = Gtk.ProgressBar(show_text=True)
        self.progress.set_text("")
        box.pack_start(self.progress, False, False, 6)

        row = Gtk.Box(spacing=6)
        self.tools_status = self.text("")
        self.install_button = Gtk.Button(label=tr("Install"))
        self.install_button.get_style_context().add_class("suggested-action")
        self.install_button.connect("clicked", self.on_install)
        row.pack_start(self.tools_status, True, True, 0)
        row.pack_end(self.install_button, False, False, 0)
        box.pack_start(row, False, False, 0)

        self.missing_tools = [t for t in REQUIRED_TOOLS if not shutil.which(t)]
        if not find_tool(FAT32_MKFS):
            self.missing_tools.append("mkfs.fat")
        if self.missing_tools:
            self.tools_status.set_markup(f"<b>{GLib.markup_escape_text(tr('Missing tools:'))}</b> "
                                         f"{', '.join(self.missing_tools)}")

        self.quit_requested = False
        self.connect("delete-event", self.on_delete)
        self.drag_dest_set(Gtk.DestDefaults.ALL, [], Gdk.DragAction.COPY)
        self.drag_dest_add_uri_targets()
        self.connect("drag-data-received", self.on_drop)
        self.connect("destroy", self.on_destroy)
        self.update_state()
        GLib.idle_add(self.load_initial_source, initial_source)
        threading.Thread(target=self.spins_thread, daemon=True).start()

    def on_delete(self, *_):
        if self.busy or self.analyzing:
            self.quit_requested = True
        return self.busy or self.analyzing

    def request_quit(self):
        self.quit_requested = True
        self.quit_if_requested()
        return GLib.SOURCE_CONTINUE

    def quit_if_requested(self):
        if self.quit_requested and not self.busy and not self.analyzing:
            self.destroy()
            return True
        return False

    def load_initial_source(self, initial_source):
        if initial_source:
            self.open_local(initial_source)
        else:
            self.detect_source()
        if not self.source:
            self.refresh_disks()
        return False

    def heading(self, text):
        label = Gtk.Label(xalign=0)
        label.set_markup(f"<big><b>{GLib.markup_escape_text(text)}</b></big>")
        return label

    def text(self, markup):
        label = Gtk.Label(xalign=0, wrap=True, max_width_chars=80)
        label.set_markup(markup)
        return label

    def detect_source(self):
        if not check_source(APP_DIR)[1]:
            self.open_local(APP_DIR, iso_file_of(APP_DIR) or APP_DIR)

    def set_source(self, path, display, on_valid=None):
        layout, missing = check_source(path)
        if missing:
            self.message(Gtk.MessageType.ERROR, tr("This is not a PorteuX ISO"),
                         tr("Missing:") + "\n" + "\n".join(missing))
            return False
        if on_valid:
            on_valid()
        self.source = os.path.abspath(path)
        self.source_display = display
        self.layout = layout
        self.items = plan_copy(self.source, layout)
        self.refresh_disks()
        return True

    def close_iso(self):
        if self.iso_mount:
            self.iso_mount.close()
            self.iso_mount = None

    def clear_source(self):
        if not self.source:
            return
        self.close_iso()
        self.source = self.source_display = None
        self.refresh_disks()

    def use_iso(self, path):
        try:
            iso = IsoMount(path)
        except OSError as e:
            self.message(Gtk.MessageType.ERROR, tr("Couldn't open the ISO"), str(e))
            return False
        if not self.set_source(iso.path, path, self.close_iso):
            iso.close()
            return False
        self.iso_mount = iso
        return True

    def fill_iso_combo(self, select):
        with self.iso_combo.handler_block(self.iso_changed):
            self.iso_combo.remove_all()
            if self.local:
                self.iso_combo.append("local", self.local[1])
            for spin in self.spins or []:
                self.iso_combo.append(spin["key"], spin["title"])
            if not self.spins:
                self.iso_combo.append("info", tr("Loading the ISO list…") if self.spins is None else
                                      tr("Couldn't get the ISO list"))
            self.iso_combo.append("separator", "")
            self.iso_combo.append("open", tr("Open…"))
            self.iso_combo.set_active_id(select)
        self.iso_id = select

    def load_source(self, path, display):
        return self.use_iso(path) if os.path.isfile(path) else self.set_source(path, display, self.close_iso)

    def open_local(self, path, display=None):
        display = display or path
        if self.load_source(path, display):
            self.local = (path, display)
            self.fill_iso_combo("local")
            self.update_state()

    def find_spin(self, key):
        return next((spin for spin in self.spins or [] if spin["key"] == key), None)

    def on_iso_changed(self, _):
        key = self.iso_combo.get_active_id()
        if key == "open":
            with self.iso_combo.handler_block(self.iso_changed):
                self.iso_combo.set_active_id(self.iso_id)
            self.on_choose_iso()
            return
        self.iso_id = key
        if key == "local":
            if self.source_display != self.local[1] and not self.load_source(*self.local):
                self.clear_source()
        else:
            spin = self.find_spin(key)
            path = spin and downloaded_iso(spin)
            if not path or (self.source_display != path and not self.use_iso(path)):
                if path:
                    spin["broken"] = True
                self.clear_source()
        self.update_state()

    def on_choose_iso(self):
        base = self.source_display or APP_DIR
        folder = base if os.path.isdir(base) else os.path.dirname(base)
        user = session_user()
        if not user:
            self.chosen(choose_iso(self, folder))
            return
        self.busy = True
        self.update_state()
        threading.Thread(target=self.choose_thread, args=(user, folder), daemon=True).start()

    def choose_thread(self, user, folder):
        try:
            GLib.idle_add(self.chosen, choose_as_user(user, folder))
        except Exception:
            GLib.idle_add(lambda: self.chosen(choose_iso(self, folder)))

    def on_drop(self, _widget, _context, _x, _y, data, _info, _time):
        paths = [GLib.filename_from_uri(uri)[0] for uri in data.get_uris() if uri.startswith("file://")]
        path = next((p for p in paths if p.lower().endswith(".iso")), None)
        if path and not self.busy:
            self.open_local(path)

    def chosen(self, path):
        self.busy = False
        if self.quit_if_requested():
            return
        if path:
            self.open_local(path)
        self.update_state()

    def spins_thread(self):
        try:
            GLib.idle_add(self.spins_loaded, fetch_spins(), None)
        except Exception as e:
            GLib.idle_add(self.spins_loaded, [], str(e))

    def spins_loaded(self, spins, error):
        self.spins = spins
        self.iso_error = error
        if self.iso_id == "local" or not spins:
            self.fill_iso_combo(self.iso_id)
        else:
            self.fill_iso_combo(next((s["key"] for s in spins if s["desktop"] == "xfce"), spins[0]["key"]))
            self.on_iso_changed(None)
        self.update_state()

    def on_download(self, _):
        if self.download_cancel:
            self.download_cancel.set()
            return
        spin = self.find_spin(self.iso_id)
        path = iso_path(spin)
        self.download_cancel = threading.Event()
        self.busy = True
        self.download_button.set_label(tr("Cancel"))
        self.update_state()
        threading.Thread(target=self.download_thread, args=(spin, path, self.download_cancel), daemon=True).start()

    def show_progress(self, fraction, text):
        def apply():
            self.progress.set_fraction(fraction)
            self.progress.set_text(text)
        GLib.idle_add(apply)

    def download_thread(self, spin, path, cancel):
        part = path + ".part"
        result = error = None
        try:
            done = os.path.getsize(part) if os.path.isfile(part) else 0
            if done > spin["size"]:
                done = 0
            self.show_progress(0, tr("Checking {name}…", name=spin["title"]))
            digest = hash_file(part) if done else hashlib.sha256()
            if done < spin["size"]:
                with open_url(spin["url"], {"Range": f"bytes={done}-"} if done else None) as r:
                    if r.status != 206:
                        digest = hashlib.sha256()
                        done = 0
                    with open(part, "ab" if done else "wb") as f:
                        total = GLib.format_size(spin["size"])
                        shown = 0
                        while chunk := r.read(MIB):
                            if cancel.is_set() or self.quit_requested:
                                GLib.idle_add(self.downloaded, None, None)
                                return
                            f.write(chunk)
                            digest.update(chunk)
                            done += len(chunk)
                            if time.monotonic() - shown > 0.2:
                                shown = time.monotonic()
                                self.show_progress(done / spin["size"], tr(
                                    "Downloading {name}: {done} of {total}", name=spin["title"],
                                    done=GLib.format_size(done), total=total))
            if done != spin["size"]:
                raise OSError(tr("The download was interrupted. Click Download to continue."))
            if spin["sha256"] and digest.hexdigest() != spin["sha256"]:
                os.remove(part)
                raise OSError(tr("The downloaded file is damaged. Try downloading again."))
            os.replace(part, path)
            folder = os.stat(APP_DIR)
            with contextlib.suppress(OSError):
                os.chown(path, folder.st_uid, folder.st_gid)
            result = path
        except Exception as e:
            error = str(e)
        GLib.idle_add(self.downloaded, result, error)

    def downloaded(self, path, error):
        self.download_cancel = None
        self.busy = False
        self.download_button.set_label(tr("Download"))
        self.show_progress(0, "")
        if self.quit_if_requested():
            return
        if error:
            self.message(Gtk.MessageType.ERROR, tr("Download failed"), error)
        elif path:
            spin = self.find_spin(self.iso_id)
            spin.pop("broken", None)
            if not self.use_iso(path):
                spin["broken"] = True
        self.update_state()

    def refresh_disks(self, keep_selection=True):
        current = self.disk_combo.get_active_id() if keep_selection else None
        disks = list_disks(system_disks(self.source))
        self.disks = {d["path"]: d for d in disks}
        with self.disk_combo.handler_block(self.disk_changed):
            self.disk_combo.remove_all()
            for d in disks:
                self.disk_combo.append(d["path"], f"{d['path']} {d['label']}")
            if current in self.disks:
                self.disk_combo.set_active_id(current)
            if not disks:
                self.disk_combo.append_text(tr("No drives available"))
                self.disk_combo.set_active(0)
        self.analyze()

    def analyze(self):
        path = self.disk_combo.get_active_id()
        self.analysis = None
        self.analysis_serial += 1
        self.drive_status.set_visible(False)
        if path and self.source:
            self.analyzing = True
            self.keep_radio.set_tooltip_text(tr("Checking the drive…"))
            serial = self.analysis_serial
            args = (path, self.source, self.layout, self.items)
            threading.Thread(target=lambda: GLib.idle_add(self.analyzed, serial, *safe_analyze_disk(*args)),
                             daemon=True).start()
        else:
            self.analyzing = False
            self.keep_radio.set_tooltip_text(tr("Choose the PorteuX ISO first.") if path else tr("Choose a drive first."))
            self.erase_radio.set_active(True)
        self.update_state()

    def analyzed(self, serial, analysis, reason):
        if serial != self.analysis_serial:
            return
        self.analyzing = False
        if self.quit_if_requested():
            return
        self.analysis = analysis
        if analysis:
            text = tr("No formatting needed: /boot and /EFI go to {boot}, /porteux to {data} ({fs}).",
                      boot=analysis["boot"], data=analysis["data"], fs=analysis["data_fs"])
            text += " " + self.old_files_note(analysis)
            self.drive_status.set_markup(GLib.markup_escape_text(text))
            self.drive_status.set_visible(True)
        self.keep_radio.set_tooltip_text(None if analysis else tr("Not available: {reason}.", reason=reason))
        (self.keep_radio if analysis else self.erase_radio).set_active(True)
        self.update_state()

    def old_files_note(self, analysis):
        if analysis["foreign"]:
            return tr("Your files are kept, but the existing /boot and /EFI/BOOT folders are moved to {folder}.",
                      folder=OLD_FILES)
        if analysis["old"]:
            return tr("Your files are kept, old PorteuX files are moved to {folder}.", folder=OLD_FILES)
        return tr("Your files are kept.")

    def selected_fs(self):
        return next((fs for fs, button in self.fs_buttons if button.get_active()), None)

    def update_state(self):
        idle = not self.busy
        for widget in self.controls:
            widget.set_sensitive(idle)
        self.disk_combo.set_sensitive(idle and bool(self.disks))
        spin = self.find_spin(self.iso_id)
        downloaded = spin and downloaded_iso(spin)
        if self.download_cancel:
            tooltip = None
        elif self.iso_id == "local":
            tooltip = tr("Local ISOs don't need to be downloaded.")
        elif not spin:
            tooltip = tr("The ISO list isn't available.")
        elif downloaded:
            tooltip = tr("Already downloaded to {folder}", folder=APP_DIR)
        else:
            tooltip = None
        self.download_button.set_tooltip_text(tooltip)
        self.download_button.set_sensitive(bool(self.download_cancel) or (
            idle and spin is not None and not downloaded))
        self.iso_combo.set_tooltip_text(self.local[1] if self.iso_id == "local" else
                                        self.iso_error if self.iso_id == "info" else None)
        self.keep_radio.set_sensitive(idle and self.analysis is not None)
        self.erase_radio.set_sensitive(idle and bool(self.disk_combo.get_active_id()))
        erase = self.erase_radio.get_active()
        self.fs_box.set_sensitive(idle and erase)
        ready = (idle and not self.analyzing and self.source and self.disk_combo.get_active_id()
                 and not self.missing_tools and (self.selected_fs() if erase else self.analysis))
        self.install_button.set_sensitive(bool(ready))

    def dialog(self, kind, title, text, buttons=Gtk.ButtonsType.NONE):
        return Gtk.MessageDialog(transient_for=self, modal=True, message_type=kind, buttons=buttons,
                                 text=title, secondary_text=text, title=self.get_title())

    def message(self, kind, title, text, icons=()):
        dialog = self.dialog(kind, title, text, Gtk.ButtonsType.CLOSE)
        icon = next((i for i in icons if Gtk.IconTheme.get_default().has_icon(i)), None)
        if icon:
            dialog.set_image(Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.DIALOG))
            dialog.get_image().show()
        dialog.run()
        dialog.destroy()

    def confirm(self, title, text, button, style=None, kind=Gtk.MessageType.WARNING, cancel=None):
        dialog = self.dialog(kind, title, text)
        dialog.add_button(cancel or tr("Cancel"), Gtk.ResponseType.CANCEL)
        ok = dialog.add_button(button, Gtk.ResponseType.OK)
        if style:
            ok.get_style_context().add_class(style)
        answer = dialog.run()
        dialog.destroy()
        return answer == Gtk.ResponseType.OK

    def on_install(self, _):
        disk = self.disks[self.disk_combo.get_active_id()]
        if self.keep_radio.get_active():
            text = tr("PorteuX will be installed on {drive}.", drive=disk["label"])
            text += " " + self.old_files_note(self.analysis) + " "
            if self.analysis["foreign"]:
                text += tr("Other systems on this drive may stop booting.")
            else:
                text += tr("The drive's boot code is replaced, so other systems on it may stop booting on BIOS computers.")
            if self.confirm(tr("Install without formatting"), text, tr("Install"), "suggested-action"):
                self.start(disk, None)
            return
        boot_bytes, data_bytes = copy_sizes(self.items)
        if boot_bytes > (BOOT_SIZE_MIB - 20) * MIB:
            self.message(Gtk.MessageType.ERROR, tr("The boot files don't fit in the boot partition"),
                         tr("They need {size}.", size=GLib.format_size(boot_bytes)))
            return
        if disk["size"] - (BOOT_SIZE_MIB + 2) * MIB < data_bytes + 100 * MIB:
            self.message(Gtk.MessageType.ERROR, tr("The drive is too small"),
                         tr("It needs at least {size}.", size=GLib.format_size(data_bytes + (BOOT_SIZE_MIB + 102) * MIB)))
            return
        if disk["sector"] != 512:
            self.message(Gtk.MessageType.ERROR, tr("This drive is not supported"),
                         tr("Only drives with 512-byte sectors can boot in BIOS mode."))
            return
        contents = disk_contents(disk["path"])
        if contents:
            confirmed = self.confirm_typed(disk, contents)
        else:
            confirmed = self.confirm(tr("Erase drive"), tr("Everything on {drive} will be erased.", drive=disk["label"]),
                                     tr("Erase and install"), "destructive-action")
        if confirmed:
            self.start(disk, self.selected_fs())

    def confirm_typed(self, disk, contents):
        dialog = Gtk.Dialog(title=self.get_title(), transient_for=self, modal=True)
        dialog.add_button(tr("Cancel"), Gtk.ResponseType.CANCEL)
        ok = dialog.add_button(tr("Erase and install"), Gtk.ResponseType.OK)
        ok.get_style_context().add_class("destructive-action")
        ok.set_sensitive(False)
        box = dialog.get_content_area()
        box.set_spacing(10)
        box.set_border_width(16)
        box.pack_start(self.heading(tr("Erase drive")), False, False, 0)
        warning = GLib.markup_escape_text(tr("All data on {drive} will be erased.", drive=disk["label"]))
        undone = GLib.markup_escape_text(tr("This can't be undone."))
        box.pack_start(self.text(f"<b>{warning}</b> {undone}"), False, False, 0)
        listing = self.text(GLib.markup_escape_text("\n".join(contents)))
        listing.get_style_context().add_class("monospace")
        box.pack_start(listing, False, False, 0)
        word = tr("erase")
        prompt = GLib.markup_escape_text(tr("Type {word} to confirm:"))
        box.pack_start(self.text(prompt.replace("{word}", f"<b>{GLib.markup_escape_text(word)}</b>")), False, False, 0)
        entry = Gtk.Entry(activates_default=True)
        box.pack_start(entry, False, False, 0)

        def matches():
            return entry.get_text().strip().lower() in (word.lower(), "erase")

        entry.connect("changed", lambda *_: ok.set_sensitive(matches()))
        entry.connect("activate", lambda *_: matches() and dialog.response(Gtk.ResponseType.OK))
        dialog.show_all()
        answer = dialog.run()
        confirmed = answer == Gtk.ResponseType.OK and matches()
        dialog.destroy()
        return confirmed

    def start(self, disk, fs):
        self.busy = True
        self.update_state()
        fd, self.log_path = tempfile.mkstemp(prefix="porteux-installer-", suffix=".log", dir="/tmp")
        os.fchmod(fd, 0o644)
        self.log_file = os.fdopen(fd, "w")
        self.log(f"system: {' '.join(os.uname())}")
        self.log(f"source: {self.source_display}")
        self.log(run(["lsblk", "-o", "NAME,SIZE,TYPE,FSTYPE,LABEL,MOUNTPOINT", disk["path"]]).stdout.rstrip())
        threading.Thread(target=self.worker, args=(disk, fs, self.analysis), daemon=True).start()

    def on_destroy(self, _):
        for target in self.mounts:
            run(["umount", "-l", target])
            with contextlib.suppress(OSError):
                os.rmdir(target)
        self.close_iso()
        Gtk.main_quit()

    def log(self, text):
        self.log_file.write(text + "\n")
        self.log_file.flush()

    def status(self, fraction, text):
        self.show_progress(fraction, text)
        self.log(f"== {text}")

    def run(self, cmd, input=None, check=True, env=None):
        r = run(cmd, self.log, input, env)
        if check and r.returncode:
            raise InstallError(tr("'{cmd}' failed with exit code {code}.", cmd=cmd[0], code=r.returncode))
        return r

    def settle(self):
        if shutil.which("udevadm"):
            self.run(["udevadm", "settle"], check=False)

    def unmount_disk(self, disk):
        swaps = swap_devices()
        devices = lsblk(disk, "NAME,MAJ:MIN")
        for d in devices:
            if d["name"] in swaps:
                self.run(["swapoff", d["name"]])
            for target in sorted(mount_targets(d["name"]), key=len, reverse=True):
                if self.run(["umount", target], check=False).returncode:
                    raise InstallError(tr("Couldn't unmount {target}. Close any program using it and try again.",
                                          target=target))
        for pid, program, targets in foreign_mounts(devices):
            self.log(f"Unmounting {' '.join(targets.values())} in PID {pid} ({program})")
            if self.run([*APP_COMMAND, "--unmount-in", pid, *targets], check=False, env={}).returncode:
                raise InstallError(tr("Couldn't unmount {target} used by {program} (PID {pid}). "
                                      "Close it and try again.", target=", ".join(targets.values()),
                                      program=program, pid=pid))
        self.settle()

    def wait_partitions(self, disk):
        self.settle()
        for _ in range(40):
            parts = [d["name"] for d in lsblk(disk, "NAME,TYPE") if d["type"] == "part"]
            if len(parts) == 2 and all(os.path.exists(p) for p in parts):
                boot_start, boot_size = partition_geometry(parts[0])
                data_start = partition_geometry(parts[1])[0]
                if (boot_start, boot_size) == (BOOT_START_SECTOR, BOOT_SIZE_MIB * 2048) \
                        and data_start >= boot_start + boot_size:
                    return parts
            time.sleep(0.5)
        raise InstallError(tr("The new partitions didn't show up. Unplug and plug the drive, then try again."))

    def mount(self, dev, fstype):
        existing = mount_targets(dev, writable=True)
        if existing:
            self.log(f"Using {dev} mounted at {existing[0]}")
            return existing[0]
        target = tempfile.mkdtemp(prefix="porteux-install-")
        if not mount_dev(dev, fstype, target, log=self.log):
            os.rmdir(target)
            raise InstallError(tr("Couldn't mount {dev} with write access.", dev=dev))
        self.mounts.append(target)
        return target

    def unmount_all(self, check):
        while self.mounts:
            target = self.mounts.pop()
            os.sync()
            if self.run(["umount", target], check=False).returncode:
                time.sleep(2)
                if self.run(["umount", target], check=False).returncode:
                    if check:
                        raise InstallError(tr("Couldn't unmount {target}.", target=target))
                    continue
            with contextlib.suppress(OSError):
                os.rmdir(target)

    def copy_files(self, roots, start, end):
        total = sum(copy_sizes(self.items)) or 1
        done = 0
        shown = 0
        for kind, dest, rel, _ in self.items:
            src = os.path.join(self.source, rel)
            dst = os.path.join(roots[dest], rel)
            if kind == "dir":
                os.makedirs(dst, exist_ok=True)
                continue
            with open(src, "rb") as fin, open(dst, "wb") as fout:
                while chunk := fin.read(4 * MIB):
                    fout.write(chunk)
                    done += len(chunk)
                    if done - shown > total / 200:
                        shown = done
                        self.status(start + (end - start) * done / total,
                                    tr("Copying files ({done} of {total})", done=GLib.format_size(done),
                                       total=GLib.format_size(total)))
                fout.flush()
                os.fsync(fout.fileno())

    def move_old_files(self, boot_mnt, data_mnt):
        roots = {boot_mnt: OLD_BOOT_PATHS}
        if data_mnt != boot_mnt:
            roots[data_mnt] = OLD_DATA_PATHS
        found = [(root, name) for root, names in roots.items() for name in names
                 if os.path.lexists(os.path.join(root, name))]
        if not found:
            return
        self.status(0.08, tr("Moving old PorteuX files"))
        folder = OLD_FILES
        if any(os.path.lexists(os.path.join(root, folder)) for root in roots):
            folder = f"{OLD_FILES}-{time.strftime('%Y%m%d%H%M%S')}"
        for root, name in found:
            destination = os.path.join(root, folder, name)
            self.log(f"Moving {name} to {folder}/{name}")
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            os.rename(os.path.join(root, name), destination)

    def set_guest_owner(self, path):
        for root, dirs, files in os.walk(path):
            os.chown(root, GUEST_UID, GUEST_GID)
            os.chmod(root, 0o755)
            for name in files:
                os.chown(os.path.join(root, name), GUEST_UID, GUEST_GID)

    def update_initrd(self, initrd, uuid):
        work = tempfile.mkdtemp(prefix="porteux-initrd-")
        try:
            tree = os.path.join(work, "tree")
            os.mkdir(tree)
            self.run(["sh", "-c", 'cd "$1" && zstd -dc "$2" | cpio -i --quiet', "sh", tree, initrd])
            if not os.path.exists(os.path.join(tree, "linuxrc")):
                raise InstallError(tr("The initrd looks broken (no linuxrc)."))
            with open(os.path.join(tree, "uuid"), "w") as f:
                f.write(uuid + "\n")
            new = os.path.join(work, "initrd.zst")
            self.run(["sh", "-c", 'cd "$1" && find . | cpio -H newc -o --quiet | zstd -19 -T0 -q --check > "$2"', "sh", tree, new])
            self.run(["zstd", "-t", "-q", new])
            shutil.copyfile(new, initrd + ".new")
            os.sync()
            os.replace(initrd + ".new", initrd)
            os.sync()
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def install_extlinux(self, boot_mnt, work):
        extlinux = "extlinux.x64" if os.uname().machine == "x86_64" else "extlinux.x32"
        tools = extract_makeself(os.path.join(self.source, "boot/porteux-installer-for-linux.run"),
                                 {extlinux, "mbr.bin"}, work)
        if len(tools) != 2:
            raise InstallError(tr("Couldn't find extlinux and mbr.bin in {file}.", file="porteux-installer-for-linux.run"))
        os.chmod(tools[extlinux], 0o755)
        self.run([tools[extlinux], "-i", os.path.join(boot_mnt, "boot/syslinux")])
        return tools["mbr.bin"]

    def write_mbr(self, disk, mbr_path):
        with open(mbr_path, "rb") as f:
            write_disk(disk, (0, f.read(440)))

    def write_grub(self, disk):
        with open(os.path.join(self.source, "boot/grub/boot.img"), "rb") as f:
            boot = f.read(512)
        with open(os.path.join(self.source, "boot/grub/core.img"), "rb") as f:
            core = f.read()
        if len(core) > (BOOT_START_SECTOR - 1) * 512:
            raise InstallError(tr("core.img is too big to fit before the first partition."))
        with open(disk, "rb") as dev:
            mbr = bytearray(dev.read(440))
        mbr[0:3] = boot[0:3]
        mbr[90:440] = boot[90:440]
        mbr[102:104] = b"\x90\x90"
        write_disk(disk, (512, core), (0, bytes(mbr)))

    def format_disk(self, path, fs):
        self.status(0.01, tr("Unmounting the drive"))
        self.unmount_disk(path)

        self.status(0.02, tr("Creating partitions"))
        table = f"label: dos\nstart={BOOT_START_SECTOR}, size={BOOT_SIZE_MIB}MiB, type=c, bootable\ntype={fs['type']}\n"
        self.run(["sfdisk", "--wipe", "always", "--wipe-partitions", "always", path], input=table)
        self.run(["blockdev", "--rereadpt", path], check=False)
        boot_dev, data_dev = self.wait_partitions(path)
        self.unmount_disk(path)

        self.status(0.04, tr("Formatting {dev} as {fs}", dev=boot_dev, fs="FAT32"))
        self.run(find_tool(FAT32_MKFS) + ["-n", BOOT_LABEL, boot_dev])
        self.status(0.06, tr("Formatting {dev} as {fs}", dev=data_dev, fs=fs["title"]))
        self.run(find_tool(fs["mkfs"]) + [data_dev])
        self.settle()
        self.unmount_disk(path)
        return {"boot": boot_dev, "number": 1, "data": data_dev, "data_fs": fs["id"]}

    def worker(self, disk, fs, plan):
        path = disk["path"]
        syslinux = self.layout is SYSLINUX
        work = tempfile.mkdtemp(prefix="porteux-tools-")
        error = None
        try:
            if fs:
                plan = self.format_disk(path, fs)

            uuid = self.run(["blkid", "-p", "-o", "value", "-s", "UUID", plan["data"]]).stdout.strip()
            if not uuid:
                raise InstallError(tr("Couldn't read the UUID of {dev}.", dev=plan["data"]))

            boot_mnt = self.mount(plan["boot"], "vfat")
            data_mnt = boot_mnt if plan["data"] == plan["boot"] else self.mount(plan["data"], plan["data_fs"])
            self.move_old_files(boot_mnt, data_mnt)

            self.copy_files([boot_mnt, data_mnt], 0.08, 0.9)
            if plan["data_fs"] in LINUX_FS_TYPES:
                self.status(0.9, tr("Setting permissions"))
                self.set_guest_owner(os.path.join(data_mnt, "porteux"))

            self.status(0.92, tr("Saving the PorteuX partition ID in the initrd"))
            self.update_initrd(os.path.join(boot_mnt, self.layout["boot_dir"], "initrd.zst"), uuid)

            if syslinux:
                self.status(0.94, tr("Installing extlinux"))
                mbr = self.install_extlinux(boot_mnt, work)

            self.status(0.96, tr("Writing remaining data to the drive"))
            os.sync()
            self.unmount_all(check=True)

            self.status(0.98, tr("Installing the BIOS bootloader"))
            self.run(["sfdisk", "--no-reread", "--no-tell-kernel", "-A", path, str(plan["number"])])
            if syslinux:
                self.write_mbr(path, mbr)
            else:
                self.write_grub(path)
            self.status(1.0, tr("Done"))
        except InstallError as e:
            error = str(e)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
        finally:
            try:
                self.unmount_all(check=False)
                shutil.rmtree(work, ignore_errors=True)
                if error:
                    self.log(f"ERROR: {error}")
            finally:
                GLib.idle_add(self.finished, error)

    def finished(self, error):
        self.busy = False
        self.log_file.close()
        if self.quit_requested:
            if not error:
                os.remove(self.log_path)
            self.destroy()
            return
        if error:
            self.progress.set_text(tr("Installation failed"))
            text = f"{error}\n\n" + tr("A log was saved to {log}. Do you want to open it?", log=self.log_path)
            if self.confirm(tr("Installation failed"), text, tr("Open log"), kind=Gtk.MessageType.ERROR,
                            cancel=tr("Close")):
                open_as_user(self.log_path)
        else:
            os.remove(self.log_path)
            self.message(Gtk.MessageType.OTHER, tr("Installation succeeded."),
                         tr("Set your computer to boot from this drive."),
                         ("emblem-ok-symbolic", "object-select-symbolic", "dialog-information"))
        self.refresh_disks(keep_selection=False)


TRANSLATIONS = {
    "(recommended)": (
        "(recomendado)", "(recomendado)", "(empfohlen)", "(recommandé)", "(consigliato)",
        "(рекомендуется)", "（推荐）", "（推奨）"),
    "{title} (needs {tool})": (
        "{title} (requer {tool})", "{title} (requiere {tool})", "{title} (benötigt {tool})",
        "{title} (nécessite {tool})", "{title} (richiede {tool})", "{title} (нужен {tool})",
        "{title}（需要 {tool}）", "{title}（{tool} が必要）"),
    "Saves changes automatically, fastest, survives unplugging": (
        "Salva as alterações automaticamente, é o mais rápido e tolera remoção acidental",
        "Guarda los cambios automáticamente, es el más rápido y tolera la desconexión accidental",
        "Speichert Änderungen automatisch, am schnellsten, übersteht versehentliches Abziehen",
        "Enregistre les modifications automatiquement, le plus rapide, résiste à un retrait accidentel",
        "Salva le modifiche automaticamente, il più veloce, resiste alla rimozione accidentale",
        "Изменения сохраняются автоматически, самый быстрый, устойчив к внезапному извлечению",
        "自动保存更改，速度最快，意外拔出也不易损坏",
        "変更を自動保存、最速、不意に抜いても壊れにくい"),
    "Windows and macOS can't read it": (
        "Windows e macOS não conseguem lê-lo", "Windows y macOS no pueden leerlo",
        "Windows und macOS können es nicht lesen", "Windows et macOS ne peuvent pas le lire",
        "Windows e macOS non possono leggerlo", "Windows и macOS не могут его прочитать",
        "Windows 和 macOS 无法读取", "Windows と macOS では読み取れない"),
    "Read/write on Windows, macOS and Linux, files over 4 GB": (
        "Leitura e gravação no Windows, macOS e Linux, arquivos acima de 4 GB",
        "Lectura y escritura en Windows, macOS y Linux, archivos de más de 4 GB",
        "Lesen und Schreiben unter Windows, macOS und Linux, Dateien über 4 GB",
        "Lecture et écriture sous Windows, macOS et Linux, fichiers de plus de 4 Go",
        "Lettura e scrittura su Windows, macOS e Linux, file oltre 4 GB",
        "Чтение и запись в Windows, macOS и Linux, файлы больше 4 ГБ",
        "可在 Windows、macOS 和 Linux 上读写，支持超过 4 GB 的文件",
        "Windows・macOS・Linux で読み書き可能、4 GB を超えるファイルに対応"),
    "No automatic saving of changes, may corrupt if unplugged": (
        "Não salva as alterações automaticamente, pode corromper se removido sem ejetar",
        "No guarda los cambios automáticamente, puede dañarse si se desconecta sin expulsar",
        "Speichert Änderungen nicht automatisch, kann beim Abziehen beschädigt werden",
        "Pas d'enregistrement automatique des modifications, peut être corrompu en cas de retrait",
        "Nessun salvataggio automatico delle modifiche, può corrompersi se rimosso",
        "Изменения не сохраняются автоматически, возможны повреждения при извлечении",
        "不会自动保存更改，拔出时可能损坏",
        "変更は自動保存されない、抜くと壊れることがある"),
    "Read/write on Windows, files over 4 GB, survives unplugging": (
        "Leitura e gravação no Windows, arquivos acima de 4 GB, tolera remoção acidental",
        "Lectura y escritura en Windows, archivos de más de 4 GB, tolera la desconexión accidental",
        "Lesen und Schreiben unter Windows, Dateien über 4 GB, übersteht versehentliches Abziehen",
        "Lecture et écriture sous Windows, fichiers de plus de 4 Go, résiste à un retrait accidentel",
        "Lettura e scrittura su Windows, file oltre 4 GB, resiste alla rimozione accidentale",
        "Чтение и запись в Windows, файлы больше 4 ГБ, устойчив к внезапному извлечению",
        "可在 Windows 上读写，支持超过 4 GB 的文件，意外拔出也不易损坏",
        "Windows で読み書き可能、4 GB を超えるファイルに対応、不意に抜いても壊れにくい"),
    "No automatic saving of changes, read-only on macOS, slower": (
        "Não salva as alterações automaticamente, somente leitura no macOS, mais lento",
        "No guarda los cambios automáticamente, solo lectura en macOS, más lento",
        "Speichert Änderungen nicht automatisch, unter macOS nur lesbar, langsamer",
        "Pas d'enregistrement automatique des modifications, lecture seule sous macOS, plus lent",
        "Nessun salvataggio automatico delle modifiche, sola lettura su macOS, più lento",
        "Изменения не сохраняются автоматически, в macOS только чтение, медленнее",
        "不会自动保存更改，在 macOS 上只读，速度较慢",
        "変更は自動保存されない、macOS では読み取り専用、低速"),
    "Works on almost any device": (
        "Funciona em quase qualquer dispositivo", "Funciona en casi cualquier dispositivo",
        "Funktioniert auf fast jedem Gerät", "Fonctionne sur presque tous les appareils",
        "Funziona su quasi tutti i dispositivi", "Работает почти на любом устройстве",
        "几乎所有设备都能使用", "ほぼすべての機器で使える"),
    "No automatic saving of changes, 4 GB file limit, may corrupt if unplugged": (
        "Não salva as alterações automaticamente, limite de 4 GB por arquivo, pode corromper se removido sem ejetar",
        "No guarda los cambios automáticamente, límite de 4 GB por archivo, puede dañarse si se desconecta sin expulsar",
        "Speichert Änderungen nicht automatisch, max. 4 GB pro Datei, kann beim Abziehen beschädigt werden",
        "Pas d'enregistrement automatique des modifications, fichiers limités à 4 Go, peut être corrompu en cas de retrait",
        "Nessun salvataggio automatico delle modifiche, limite di 4 GB per file, può corrompersi se rimosso",
        "Изменения не сохраняются автоматически, файлы не больше 4 ГБ, возможны повреждения при извлечении",
        "不会自动保存更改，单个文件最大 4 GB，拔出时可能损坏",
        "変更は自動保存されない、ファイルは 4 GB まで、抜くと壊れることがある"),
    "it has no partition table": (
        "não tem tabela de partições", "no tiene tabla de particiones", "es hat keine Partitionstabelle",
        "il n'a pas de table de partitions", "non ha una tabella delle partizioni", "на нём нет таблицы разделов",
        "没有分区表", "パーティションテーブルがない"),
    "it uses a {table} partition table, which can't boot on BIOS computers": (
        "usa uma tabela de partições {table}, que não inicia em computadores BIOS",
        "usa una tabla de particiones {table}, que no arranca en equipos BIOS",
        "es nutzt eine {table}-Partitionstabelle, die auf BIOS-Computern nicht startet",
        "il utilise une table de partitions {table}, qui ne démarre pas sur les ordinateurs BIOS",
        "usa una tabella delle partizioni {table}, che non si avvia sui computer BIOS",
        "используется таблица разделов {table}, с которой нельзя загрузиться на компьютерах с BIOS",
        "使用 {table} 分区表，无法在 BIOS 电脑上启动",
        "{table} パーティションテーブルのため BIOS のパソコンで起動できない"),
    "only drives with 512-byte sectors can boot on BIOS computers": (
        "só unidades com setores de 512 bytes iniciam em computadores BIOS",
        "solo las unidades con sectores de 512 bytes arrancan en equipos BIOS",
        "nur Laufwerke mit 512-Byte-Sektoren starten auf BIOS-Computern",
        "seuls les disques à secteurs de 512 octets démarrent sur les ordinateurs BIOS",
        "solo le unità con settori da 512 byte si avviano sui computer BIOS",
        "на компьютерах с BIOS загружаются только накопители с секторами по 512 байт",
        "只有 512 字节扇区的磁盘才能在 BIOS 电脑上启动",
        "BIOS のパソコンで起動できるのは 512 バイトセクターのドライブだけ"),
    "it has no partitions": (
        "não tem partições", "no tiene particiones", "es hat keine Partitionen", "il n'a pas de partitions",
        "non ha partizioni", "на нём нет разделов", "没有分区", "パーティションがない"),
    "the first partition is a logical partition": (
        "a primeira partição é lógica", "la primera partición es lógica",
        "die erste Partition ist eine logische Partition", "la première partition est une partition logique",
        "la prima partizione è logica", "первый раздел является логическим", "第一个分区是逻辑分区",
        "最初のパーティションが論理パーティション"),
    "the first partition starts too early to fit the BIOS bootloader": (
        "a primeira partição começa cedo demais para caber o carregador de inicialização BIOS",
        "la primera partición empieza demasiado pronto para el cargador de arranque BIOS",
        "die erste Partition beginnt zu früh für den BIOS-Bootloader",
        "la première partition commence trop tôt pour le chargeur d'amorçage BIOS",
        "la prima partizione inizia troppo presto per il bootloader BIOS",
        "первый раздел начинается слишком рано, загрузчик BIOS не помещается",
        "第一个分区起始位置太靠前，放不下 BIOS 引导程序",
        "最初のパーティションの開始位置が早すぎて BIOS ブートローダーが入らない"),
    "the first partition isn't FAT32, which UEFI computers need": (
        "a primeira partição não é FAT32, exigida por computadores UEFI",
        "la primera partición no es FAT32, que necesitan los equipos UEFI",
        "die erste Partition ist nicht FAT32, das UEFI-Computer brauchen",
        "la première partition n'est pas en FAT32, requis par les ordinateurs UEFI",
        "la prima partizione non è FAT32, richiesto dai computer UEFI",
        "первый раздел не FAT32, а он нужен компьютерам с UEFI",
        "第一个分区不是 UEFI 电脑所需的 FAT32",
        "最初のパーティションが UEFI のパソコンに必要な FAT32 ではない"),
    "{dev} can't be mounted": (
        "não foi possível montar {dev}", "no se puede montar {dev}", "{dev} kann nicht eingehängt werden",
        "{dev} ne peut pas être monté", "impossibile montare {dev}", "не удаётся смонтировать {dev}",
        "无法挂载 {dev}", "{dev} をマウントできない"),
    "{dev} has {free} free, {needed} needed": (
        "{dev} tem {free} livres, são necessários {needed}", "{dev} tiene {free} libres, se necesitan {needed}",
        "{dev} hat {free} frei, {needed} werden benötigt", "{dev} a {free} libres, {needed} nécessaires",
        "{dev} ha {free} liberi, ne servono {needed}", "на {dev} свободно {free}, нужно {needed}",
        "{dev} 可用 {free}，需要 {needed}", "{dev} の空きは {free}、必要なのは {needed}"),
    "the drive couldn't be checked ({error})": (
        "não foi possível verificar a unidade ({error})", "no se pudo comprobar la unidad ({error})",
        "das Laufwerk konnte nicht geprüft werden ({error})", "le disque n'a pas pu être vérifié ({error})",
        "impossibile controllare l'unità ({error})", "не удалось проверить накопитель ({error})",
        "无法检查该磁盘（{error}）", "ドライブを確認できなかった（{error}）"),
    "{dev} is mounted read-only": (
        "{dev} está montado como somente leitura", "{dev} está montado como solo lectura",
        "{dev} ist schreibgeschützt eingehängt", "{dev} est monté en lecture seule", "{dev} è montato in sola lettura",
        "{dev} смонтирован только для чтения", "{dev} 以只读方式挂载", "{dev} は読み取り専用でマウントされている"),
    "{path} has data": (
        "{path} contém dados", "{path} contiene datos", "{path} enthält Daten", "{path} contient des données",
        "{path} contiene dati", "на {path} есть данные", "{path} 上有数据", "{path} にデータがある"),
    "mount failed": (
        "falha ao montar", "error al montar", "Einhängen fehlgeschlagen", "échec du montage",
        "montaggio non riuscito", "не удалось смонтировать", "挂载失败", "マウントに失敗"),
    "PorteuX ISO file": (
        "Arquivo ISO do PorteuX", "Archivo ISO de PorteuX", "PorteuX-ISO-Datei", "Fichier ISO de PorteuX",
        "File ISO di PorteuX", "ISO-файл PorteuX", "PorteuX ISO 文件", "PorteuX の ISO ファイル"),
    "Cancel": ("Cancelar", "Cancelar", "Abbrechen", "Annuler", "Annulla", "Отмена", "取消", "キャンセル"),
    "Open": ("Abrir", "Abrir", "Öffnen", "Ouvrir", "Apri", "Открыть", "打开", "開く"),
    "ISO images": (
        "Imagens ISO", "Imágenes ISO", "ISO-Abbilder", "Images ISO", "Immagini ISO", "Образы ISO", "ISO 镜像",
        "ISO イメージ"),
    "The installer must run as root.": (
        "O instalador precisa ser executado como root.", "El instalador debe ejecutarse como root.",
        "Das Installationsprogramm muss als root laufen.", "L'installateur doit être lancé en tant que root.",
        "Il programma di installazione deve essere eseguito come root.", "Установщик нужно запускать от имени root.",
        "安装程序必须以 root 身份运行。", "インストーラーは root で実行する必要があります。"),
    "Run it with sudo or as root.": (
        "Execute com sudo ou como root.", "Ejecútelo con sudo o como root.", "Mit sudo oder als root starten.",
        "Lancez-le avec sudo ou en tant que root.", "Eseguilo con sudo o come root.",
        "Запустите его через sudo или от root.", "请使用 sudo 或以 root 身份运行。", "sudo を使うか root で実行してください。"),
    "PorteuX Installer": (
        "Instalador do PorteuX", "Instalador de PorteuX", "PorteuX-Installation", "Installateur de PorteuX",
        "Installazione di PorteuX", "Установщик PorteuX", "PorteuX 安装程序", "PorteuX インストーラー"),
    "1. PorteuX ISO": (
        "1. ISO do PorteuX", "1. ISO de PorteuX", "1. PorteuX-ISO", "1. ISO de PorteuX", "1. ISO di PorteuX",
        "1. ISO PorteuX", "1. PorteuX ISO", "1. PorteuX の ISO"),
    "PorteuX ISO file downloaded": (
        "Arquivo ISO do PorteuX baixado", "Archivo ISO de PorteuX descargado", "Heruntergeladene PorteuX-ISO-Datei",
        "Fichier ISO de PorteuX téléchargé", "File ISO di PorteuX scaricato", "Скачанный ISO-файл PorteuX",
        "下载的 PorteuX ISO 文件", "ダウンロードした PorteuX の ISO ファイル"),
    "Open…": ("Abrir…", "Abrir…", "Öffnen…", "Ouvrir…", "Apri…", "Открыть…", "打开…", "開く…"),
    "2. Destination": (
        "2. Destino", "2. Destino", "2. Ziel", "2. Destination", "2. Destinazione", "2. Куда установить",
        "2. 目标位置", "2. インストール先"),
    "Storage unit where PorteuX will be installed": (
        "Unidade de armazenamento onde o PorteuX será instalado", "Unidad de almacenamiento donde se instalará PorteuX",
        "Speichergerät, auf dem PorteuX installiert wird", "Périphérique de stockage où PorteuX sera installé",
        "Unità di archiviazione in cui verrà installato PorteuX", "Накопитель, на который будет установлен PorteuX",
        "将安装 PorteuX 的存储设备", "PorteuX をインストールする記憶装置"),
    "No drives available": (
        "Nenhuma unidade disponível", "No hay unidades disponibles", "Keine Laufwerke verfügbar",
        "Aucun disque disponible", "Nessuna unità disponibile", "Нет доступных накопителей", "没有可用的磁盘",
        "使用できるドライブがありません"),
    "The drives running this system are not listed.": (
        "As unidades usadas por este sistema não aparecem na lista.",
        "Las unidades que usa este sistema no aparecen en la lista.",
        "Laufwerke, auf denen dieses System läuft, werden nicht angezeigt.",
        "Les disques utilisés par ce système ne sont pas listés.",
        "Le unità usate da questo sistema non sono elencate.",
        "Накопители, с которых работает эта система, не показаны.",
        "未列出当前系统正在使用的磁盘。", "このシステムが動作しているドライブは表示されません。"),
    "Refresh": ("Atualizar", "Actualizar", "Aktualisieren", "Actualiser", "Aggiorna", "Обновить", "刷新", "更新"),
    "Keep partitions and files (no formatting)": (
        "Manter partições e arquivos (sem formatar)", "Conservar particiones y archivos (sin formatear)",
        "Partitionen und Dateien behalten (ohne Formatieren)", "Conserver les partitions et les fichiers (sans formatage)",
        "Mantieni partizioni e file (senza formattare)", "Сохранить разделы и файлы (без форматирования)",
        "保留分区和文件（不格式化）", "パーティションとファイルを残す（フォーマットしない）"),
    "Erase the drive and create new partitions": (
        "Apagar a unidade e criar novas partições", "Borrar la unidad y crear particiones nuevas",
        "Laufwerk löschen und neue Partitionen anlegen", "Effacer le disque et créer de nouvelles partitions",
        "Cancella l'unità e crea nuove partizioni", "Стереть накопитель и создать новые разделы",
        "清除磁盘并创建新分区", "ドライブを消去して新しいパーティションを作る"),
    "{size} MB FAT32 for booting, the rest for PorteuX": (
        "{size} MB em FAT32 para a inicialização, o resto para o PorteuX",
        "{size} MB en FAT32 para el arranque, el resto para PorteuX",
        "{size} MB FAT32 zum Starten, der Rest für PorteuX",
        "{size} Mo en FAT32 pour le démarrage, le reste pour PorteuX",
        "{size} MB FAT32 per l'avvio, il resto per PorteuX",
        "{size} МБ FAT32 для загрузки, остальное для PorteuX",
        "{size} MB FAT32 用于启动，其余空间给 PorteuX", "起動用に {size} MB の FAT32、残りは PorteuX 用"),
    "Install": ("Instalar", "Instalar", "Installieren", "Installer", "Installa", "Установить", "安装", "インストール"),
    "Missing tools:": (
        "Ferramentas ausentes:", "Faltan herramientas:", "Fehlende Programme:", "Outils manquants :",
        "Strumenti mancanti:", "Не хватает программ:", "缺少工具：", "不足しているツール："),
    "This is not a PorteuX ISO": (
        "Este não é um ISO do PorteuX", "Esto no es una ISO de PorteuX", "Das ist keine PorteuX-ISO",
        "Ce n'est pas une ISO de PorteuX", "Questa non è una ISO di PorteuX", "Это не ISO PorteuX",
        "这不是 PorteuX ISO", "PorteuX の ISO ではありません"),
    "Missing:": ("Faltando:", "Falta:", "Fehlt:", "Manquant :", "Mancante:", "Отсутствует:", "缺少：", "不足："),
    "Couldn't open the ISO": (
        "Não foi possível abrir o ISO", "No se pudo abrir la ISO", "Die ISO konnte nicht geöffnet werden",
        "Impossible d'ouvrir l'ISO", "Impossibile aprire la ISO", "Не удалось открыть ISO", "无法打开 ISO",
        "ISO を開けませんでした"),
    "Loading the ISO list…": (
        "Carregando a lista de ISOs…", "Cargando la lista de ISO…", "ISO-Liste wird geladen…",
        "Chargement de la liste des ISO…", "Caricamento dell'elenco delle ISO…", "Загрузка списка ISO…",
        "正在加载 ISO 列表…", "ISO 一覧を読み込み中…"),
    "Couldn't get the ISO list": (
        "Não foi possível obter a lista de ISOs", "No se pudo obtener la lista de ISO",
        "ISO-Liste konnte nicht abgerufen werden", "Impossible d'obtenir la liste des ISO",
        "Impossibile ottenere l'elenco delle ISO", "Не удалось получить список ISO", "无法获取 ISO 列表",
        "ISO 一覧を取得できませんでした"),
    "Download": ("Baixar", "Descargar", "Herunterladen", "Télécharger", "Scarica", "Скачать", "下载", "ダウンロード"),
    "Local ISOs don't need to be downloaded.": (
        "ISOs locais não precisam ser baixadas.", "Las ISO locales no necesitan descargarse.",
        "Lokale ISOs müssen nicht heruntergeladen werden.", "Les ISO locales n'ont pas besoin d'être téléchargées.",
        "Le ISO locali non devono essere scaricate.", "Локальные ISO не нужно скачивать.", "本地 ISO 无需下载。",
        "ローカルの ISO はダウンロード不要です。"),
    "The ISO list isn't available.": (
        "A lista de ISOs não está disponível.", "La lista de ISO no está disponible.",
        "Die ISO-Liste ist nicht verfügbar.", "La liste des ISO n'est pas disponible.",
        "L'elenco delle ISO non è disponibile.", "Список ISO недоступен.", "ISO 列表不可用。",
        "ISO 一覧を利用できません。"),
    "Already downloaded to {folder}": (
        "Já baixada em {folder}", "Ya descargada en {folder}", "Bereits in {folder} heruntergeladen",
        "Déjà téléchargée dans {folder}", "Già scaricata in {folder}", "Уже скачано в {folder}",
        "已下载到 {folder}", "{folder} にダウンロード済み"),
    "Checking {name}…": (
        "Verificando {name}…", "Comprobando {name}…", "{name} wird geprüft…", "Vérification de {name}…",
        "Controllo di {name}…", "Проверка {name}…", "正在检查 {name}…", "{name} を確認中…"),
    "Downloading {name}: {done} of {total}": (
        "Baixando {name}: {done} de {total}", "Descargando {name}: {done} de {total}",
        "{name} wird heruntergeladen: {done} von {total}", "Téléchargement de {name} : {done} sur {total}",
        "Download di {name}: {done} di {total}", "Загрузка {name}: {done} из {total}",
        "正在下载 {name}：{done} / {total}", "{name} をダウンロード中: {done} / {total}"),
    "The downloaded file is damaged. Try downloading again.": (
        "O arquivo baixado está corrompido. Tente baixar novamente.",
        "El archivo descargado está dañado. Intente descargarlo de nuevo.",
        "Die heruntergeladene Datei ist beschädigt. Laden Sie sie erneut herunter.",
        "Le fichier téléchargé est endommagé. Réessayez le téléchargement.",
        "Il file scaricato è danneggiato. Riprova a scaricarlo.",
        "Загруженный файл повреждён. Попробуйте скачать снова.",
        "下载的文件已损坏，请重新下载。",
        "ダウンロードしたファイルが壊れています。もう一度ダウンロードしてください。"),
    "The download was interrupted. Click Download to continue.": (
        "O download foi interrompido. Clique em Baixar para continuar.",
        "La descarga se interrumpió. Haga clic en Descargar para continuar.",
        "Der Download wurde unterbrochen. Klicken Sie auf Herunterladen, um fortzufahren.",
        "Le téléchargement a été interrompu. Cliquez sur Télécharger pour continuer.",
        "Il download è stato interrotto. Fai clic su Scarica per continuare.",
        "Загрузка прервана. Нажмите «Скачать», чтобы продолжить.",
        "下载已中断。点击“下载”继续。",
        "ダウンロードが中断されました。「ダウンロード」をクリックすると続行します。"),
    "Download failed": (
        "Falha no download", "Error en la descarga", "Download fehlgeschlagen", "Échec du téléchargement",
        "Download non riuscito", "Ошибка загрузки", "下载失败", "ダウンロードに失敗しました"),
    "Checking the drive…": (
        "Verificando a unidade…", "Comprobando la unidad…", "Laufwerk wird geprüft…", "Vérification du disque…",
        "Controllo dell'unità…", "Проверка накопителя…", "正在检查磁盘…", "ドライブを確認中…"),
    "Choose the PorteuX ISO first.": (
        "Escolha primeiro o ISO do PorteuX.", "Elija primero la ISO de PorteuX.", "Zuerst die PorteuX-ISO wählen.",
        "Choisissez d'abord l'ISO de PorteuX.", "Scegli prima la ISO di PorteuX.", "Сначала выберите ISO PorteuX.",
        "请先选择 PorteuX ISO。", "先に PorteuX の ISO を選んでください。"),
    "Choose a drive first.": (
        "Escolha primeiro uma unidade.", "Elija primero una unidad.", "Zuerst ein Laufwerk wählen.",
        "Choisissez d'abord un disque.", "Scegli prima un'unità.", "Сначала выберите накопитель.",
        "请先选择磁盘。", "先にドライブを選んでください。"),
    "No formatting needed: /boot and /EFI go to {boot}, /porteux to {data} ({fs}).": (
        "Não é preciso formatar: /boot e /EFI vão para {boot}, /porteux para {data} ({fs}).",
        "No hace falta formatear: /boot y /EFI van a {boot}, /porteux a {data} ({fs}).",
        "Kein Formatieren nötig: /boot und /EFI kommen auf {boot}, /porteux auf {data} ({fs}).",
        "Pas besoin de formater : /boot et /EFI vont sur {boot}, /porteux sur {data} ({fs}).",
        "Nessuna formattazione necessaria: /boot e /EFI vanno su {boot}, /porteux su {data} ({fs}).",
        "Форматирование не нужно: /boot и /EFI будут на {boot}, /porteux — на {data} ({fs}).",
        "无需格式化：/boot 和 /EFI 放在 {boot}，/porteux 放在 {data}（{fs}）。",
        "フォーマット不要：/boot と /EFI は {boot}、/porteux は {data}（{fs}）に入ります。"),
    "Your files are kept.": (
        "Seus arquivos serão mantidos.", "Sus archivos se conservan.", "Ihre Dateien bleiben erhalten.",
        "Vos fichiers sont conservés.", "I tuoi file vengono mantenuti.", "Ваши файлы сохранятся.",
        "您的文件会保留。", "ファイルはそのまま残ります。"),
    "Your files are kept, old PorteuX files are moved to {folder}.": (
        "Seus arquivos serão mantidos, os arquivos antigos do PorteuX vão para {folder}.",
        "Sus archivos se conservan; los archivos antiguos de PorteuX se mueven a {folder}.",
        "Ihre Dateien bleiben erhalten, alte PorteuX-Dateien werden nach {folder} verschoben.",
        "Vos fichiers sont conservés, les anciens fichiers de PorteuX sont déplacés dans {folder}.",
        "I tuoi file vengono mantenuti, i vecchi file di PorteuX vengono spostati in {folder}.",
        "Ваши файлы сохранятся, старые файлы PorteuX будут перемещены в {folder}.",
        "您的文件会保留，旧的 PorteuX 文件会移到 {folder}。",
        "ファイルはそのまま残り、古い PorteuX のファイルは {folder} に移動されます。"),
    "Your files are kept, but the existing /boot and /EFI/BOOT folders are moved to {folder}.": (
        "Seus arquivos serão mantidos, mas as pastas /boot e /EFI/BOOT existentes vão para {folder}.",
        "Sus archivos se conservan, pero las carpetas /boot y /EFI/BOOT existentes se mueven a {folder}.",
        "Ihre Dateien bleiben erhalten, aber die vorhandenen Ordner /boot und /EFI/BOOT werden nach {folder} verschoben.",
        "Vos fichiers sont conservés, mais les dossiers /boot et /EFI/BOOT existants sont déplacés dans {folder}.",
        "I tuoi file vengono mantenuti, ma le cartelle /boot e /EFI/BOOT esistenti vengono spostate in {folder}.",
        "Ваши файлы сохранятся, но существующие папки /boot и /EFI/BOOT будут перемещены в {folder}.",
        "您的文件会保留，但现有的 /boot 和 /EFI/BOOT 文件夹会移到 {folder}。",
        "ファイルはそのまま残りますが、既存の /boot と /EFI/BOOT フォルダーは {folder} に移動されます。"),
    "Not available: {reason}.": (
        "Indisponível: {reason}.", "No disponible: {reason}.", "Nicht verfügbar: {reason}.",
        "Indisponible : {reason}.", "Non disponibile: {reason}.", "Недоступно: {reason}.", "不可用：{reason}。",
        "利用できません：{reason}。"),
    "PorteuX will be installed on {drive}.": (
        "O PorteuX será instalado em {drive}.", "PorteuX se instalará en {drive}.",
        "PorteuX wird auf {drive} installiert.", "PorteuX sera installé sur {drive}.",
        "PorteuX verrà installato su {drive}.", "PorteuX будет установлен на {drive}.",
        "PorteuX 将安装到 {drive}。", "PorteuX を {drive} にインストールします。"),
    "Other systems on this drive may stop booting.": (
        "Outros sistemas nesta unidade podem deixar de iniciar.",
        "Otros sistemas de esta unidad podrían dejar de arrancar.",
        "Andere Systeme auf diesem Laufwerk starten danach eventuell nicht mehr.",
        "Les autres systèmes de ce disque risquent de ne plus démarrer.",
        "Altri sistemi su questa unità potrebbero non avviarsi più.",
        "Другие системы на этом накопителе могут перестать загружаться.",
        "此磁盘上的其他系统可能无法再启动。",
        "このドライブ上のほかのシステムが起動しなくなる可能性があります。"),
    "The drive's boot code is replaced, so other systems on it may stop booting on BIOS computers.": (
        "O código de inicialização da unidade será substituído, então outros sistemas nela podem deixar de iniciar em computadores BIOS.",
        "Se reemplaza el código de arranque de la unidad, así que otros sistemas en ella podrían dejar de arrancar en equipos BIOS.",
        "Der Bootcode des Laufwerks wird ersetzt, andere Systeme darauf starten auf BIOS-Computern eventuell nicht mehr.",
        "Le code d'amorçage du disque est remplacé : les autres systèmes qu'il contient risquent de ne plus démarrer sur les ordinateurs BIOS.",
        "Il codice di avvio dell'unità viene sostituito, quindi altri sistemi presenti potrebbero non avviarsi più sui computer BIOS.",
        "Загрузочный код накопителя будет заменён, поэтому другие системы на нём могут перестать загружаться на компьютерах с BIOS.",
        "磁盘的引导代码会被替换，其中的其他系统可能无法在 BIOS 电脑上启动。",
        "ドライブのブートコードが置き換えられるため、BIOS のパソコンでほかのシステムが起動しなくなる可能性があります。"),
    "Install without formatting": (
        "Instalar sem formatar", "Instalar sin formatear", "Ohne Formatieren installieren", "Installer sans formater",
        "Installa senza formattare", "Установка без форматирования", "不格式化直接安装", "フォーマットせずにインストール"),
    "The boot files don't fit in the boot partition": (
        "Os arquivos de inicialização não cabem na partição de inicialização",
        "Los archivos de arranque no caben en la partición de arranque",
        "Die Startdateien passen nicht in die Startpartition",
        "Les fichiers de démarrage ne tiennent pas dans la partition de démarrage",
        "I file di avvio non entrano nella partizione di avvio",
        "Загрузочные файлы не помещаются в загрузочный раздел",
        "启动文件放不进启动分区", "起動用ファイルが起動パーティションに収まりません"),
    "They need {size}.": (
        "Eles precisam de {size}.", "Necesitan {size}.", "Sie benötigen {size}.", "Ils nécessitent {size}.",
        "Richiedono {size}.", "Им нужно {size}.", "它们需要 {size}。", "{size} 必要です。"),
    "The drive is too small": (
        "A unidade é pequena demais", "La unidad es demasiado pequeña", "Das Laufwerk ist zu klein",
        "Le disque est trop petit", "L'unità è troppo piccola", "Накопитель слишком мал", "磁盘太小",
        "ドライブの容量が足りません"),
    "It needs at least {size}.": (
        "São necessários pelo menos {size}.", "Se necesitan al menos {size}.", "Es werden mindestens {size} benötigt.",
        "Il faut au moins {size}.", "Servono almeno {size}.", "Нужно не меньше {size}.", "至少需要 {size}。",
        "少なくとも {size} 必要です。"),
    "This drive is not supported": (
        "Esta unidade não é compatível", "Esta unidad no es compatible", "Dieses Laufwerk wird nicht unterstützt",
        "Ce disque n'est pas pris en charge", "Questa unità non è supportata", "Этот накопитель не поддерживается",
        "不支持此磁盘", "このドライブには対応していません"),
    "Only drives with 512-byte sectors can boot in BIOS mode.": (
        "Só unidades com setores de 512 bytes iniciam no modo BIOS.",
        "Solo las unidades con sectores de 512 bytes arrancan en modo BIOS.",
        "Nur Laufwerke mit 512-Byte-Sektoren starten im BIOS-Modus.",
        "Seuls les disques à secteurs de 512 octets démarrent en mode BIOS.",
        "Solo le unità con settori da 512 byte si avviano in modalità BIOS.",
        "В режиме BIOS загружаются только накопители с секторами по 512 байт.",
        "只有 512 字节扇区的磁盘才能以 BIOS 模式启动。",
        "BIOS モードで起動できるのは 512 バイトセクターのドライブだけです。"),
    "Erase drive": (
        "Apagar unidade", "Borrar unidad", "Laufwerk löschen", "Effacer le disque", "Cancella unità",
        "Стереть накопитель", "清除磁盘", "ドライブを消去"),
    "Everything on {drive} will be erased.": (
        "Tudo em {drive} será apagado.", "Se borrará todo lo que hay en {drive}.", "Alles auf {drive} wird gelöscht.",
        "Tout le contenu de {drive} sera effacé.", "Tutto il contenuto di {drive} verrà cancellato.",
        "Всё на {drive} будет стёрто.", "{drive} 上的所有内容都将被清除。", "{drive} の内容はすべて消去されます。"),
    "Erase and install": (
        "Apagar e instalar", "Borrar e instalar", "Löschen und installieren", "Effacer et installer",
        "Cancella e installa", "Стереть и установить", "清除并安装", "消去してインストール"),
    "All data on {drive} will be erased.": (
        "Todos os dados em {drive} serão apagados.", "Se borrarán todos los datos de {drive}.",
        "Alle Daten auf {drive} werden gelöscht.", "Toutes les données de {drive} seront effacées.",
        "Tutti i dati su {drive} verranno cancellati.", "Все данные на {drive} будут стёрты.",
        "{drive} 上的所有数据都将被清除。", "{drive} のデータはすべて消去されます。"),
    "This can't be undone.": (
        "Isso não pode ser desfeito.", "No se puede deshacer.", "Das kann nicht rückgängig gemacht werden.",
        "Cette action est irréversible.", "L'operazione non può essere annullata.", "Это нельзя отменить.",
        "此操作无法撤销。", "元に戻せません。"),
    "Type {word} to confirm:": (
        "Digite {word} para confirmar:", "Escriba {word} para confirmar:", "Zum Bestätigen {word} eingeben:",
        "Tapez {word} pour confirmer :", "Digita {word} per confermare:", "Введите {word} для подтверждения:",
        "输入 {word} 以确认：", "確認のため {word} と入力してください："),
    "erase": ("apagar", "borrar", "löschen", "effacer", "cancella", "стереть", "清除", "消去"),
    "Unmounting the drive": (
        "Desmontando a unidade", "Desmontando la unidad", "Laufwerk wird ausgehängt", "Démontage du disque",
        "Smontaggio dell'unità", "Отключение накопителя", "正在卸载磁盘", "ドライブをアンマウント中"),
    "Creating partitions": (
        "Criando partições", "Creando particiones", "Partitionen werden angelegt", "Création des partitions",
        "Creazione delle partizioni", "Создание разделов", "正在创建分区", "パーティションを作成中"),
    "Formatting {dev} as {fs}": (
        "Formatando {dev} como {fs}", "Formateando {dev} como {fs}", "{dev} wird als {fs} formatiert",
        "Formatage de {dev} en {fs}", "Formattazione di {dev} come {fs}", "Форматирование {dev} в {fs}",
        "正在将 {dev} 格式化为 {fs}", "{dev} を {fs} でフォーマット中"),
    "Moving old PorteuX files": (
        "Movendo arquivos antigos do PorteuX", "Moviendo archivos antiguos de PorteuX",
        "Alte PorteuX-Dateien werden verschoben", "Déplacement des anciens fichiers de PorteuX",
        "Spostamento dei vecchi file di PorteuX", "Перемещение старых файлов PorteuX",
        "正在移动旧的 PorteuX 文件", "古い PorteuX のファイルを移動中"),
    "Copying files ({done} of {total})": (
        "Copiando arquivos ({done} de {total})", "Copiando archivos ({done} de {total})",
        "Dateien werden kopiert ({done} von {total})", "Copie des fichiers ({done} sur {total})",
        "Copia dei file ({done} di {total})", "Копирование файлов ({done} из {total})",
        "正在复制文件（{done} / {total}）", "ファイルをコピー中（{done} / {total}）"),
    "Setting permissions": (
        "Ajustando permissões", "Ajustando permisos", "Berechtigungen werden gesetzt", "Réglage des permissions",
        "Impostazione dei permessi", "Настройка прав доступа", "正在设置权限", "権限を設定中"),
    "Saving the PorteuX partition ID in the initrd": (
        "Salvando o ID da partição do PorteuX no initrd", "Guardando el ID de la partición de PorteuX en el initrd",
        "PorteuX-Partitions-ID wird im initrd gespeichert",
        "Enregistrement de l'ID de la partition PorteuX dans l'initrd",
        "Salvataggio dell'ID della partizione di PorteuX nell'initrd", "Запись ID раздела PorteuX в initrd",
        "正在把 PorteuX 分区 ID 写入 initrd", "PorteuX パーティションの ID を initrd に保存中"),
    "Installing extlinux": (
        "Instalando o extlinux", "Instalando extlinux", "extlinux wird installiert", "Installation d'extlinux",
        "Installazione di extlinux", "Установка extlinux", "正在安装 extlinux", "extlinux をインストール中"),
    "Writing remaining data to the drive": (
        "Gravando os dados restantes na unidade", "Escribiendo los datos restantes en la unidad",
        "Restliche Daten werden auf das Laufwerk geschrieben", "Écriture des données restantes sur le disque",
        "Scrittura dei dati rimanenti sull'unità", "Запись оставшихся данных на накопитель",
        "正在将剩余数据写入磁盘", "残りのデータをドライブに書き込み中"),
    "Installing the BIOS bootloader": (
        "Instalando o carregador de inicialização BIOS", "Instalando el cargador de arranque BIOS",
        "BIOS-Bootloader wird installiert", "Installation du chargeur d'amorçage BIOS",
        "Installazione del bootloader BIOS", "Установка загрузчика BIOS", "正在安装 BIOS 引导程序",
        "BIOS ブートローダーをインストール中"),
    "Done": ("Concluído", "Listo", "Fertig", "Terminé", "Fatto", "Готово", "完成", "完了"),
    "Installation failed": (
        "A instalação falhou", "La instalación falló", "Installation fehlgeschlagen", "L'installation a échoué",
        "Installazione non riuscita", "Установка не удалась", "安装失败", "インストールに失敗しました"),
    "'{cmd}' failed with exit code {code}.": (
        "'{cmd}' falhou com o código {code}.", "'{cmd}' falló con el código {code}.",
        "'{cmd}' ist mit Code {code} fehlgeschlagen.", "'{cmd}' a échoué avec le code {code}.",
        "'{cmd}' non riuscito con codice {code}.", "'{cmd}' завершился с кодом {code}.",
        "'{cmd}' 失败，退出码 {code}。", "'{cmd}' がコード {code} で失敗しました。"),
    "Couldn't unmount {target}. Close any program using it and try again.": (
        "Não foi possível desmontar {target}. Feche os programas que o usam e tente de novo.",
        "No se pudo desmontar {target}. Cierre los programas que lo usan e inténtelo de nuevo.",
        "{target} konnte nicht ausgehängt werden. Programme schließen, die es nutzen, und erneut versuchen.",
        "Impossible de démonter {target}. Fermez les programmes qui l'utilisent et réessayez.",
        "Impossibile smontare {target}. Chiudi i programmi che lo usano e riprova.",
        "Не удалось отмонтировать {target}. Закройте программы, которые его используют, и попробуйте снова.",
        "无法卸载 {target}。请关闭正在使用它的程序后重试。",
        "{target} をアンマウントできませんでした。使用中のプログラムを閉じてやり直してください。"),
    "Couldn't unmount {target} used by {program} (PID {pid}). Close it and try again.": (
        "Não foi possível desmontar {target}, usado por {program} (PID {pid}). Feche-o e tente de novo.",
        "No se pudo desmontar {target}, usado por {program} (PID {pid}). Ciérrelo e inténtelo de nuevo.",
        "{target} konnte nicht ausgehängt werden, {program} (PID {pid}) nutzt es. Schließen und erneut versuchen.",
        "Impossible de démonter {target}, utilisé par {program} (PID {pid}). Fermez-le et réessayez.",
        "Impossibile smontare {target}, usato da {program} (PID {pid}). Chiudilo e riprova.",
        "Не удалось отмонтировать {target}: его использует {program} (PID {pid}). Закройте его и попробуйте снова.",
        "无法卸载 {target}，{program}（PID {pid}）正在使用它。请关闭后重试。",
        "{target} は {program} (PID {pid}) が使用中のためアンマウントできませんでした。閉じてやり直してください。"),
    "The new partitions didn't show up. Unplug and plug the drive, then try again.": (
        "As novas partições não apareceram. Desconecte e reconecte a unidade e tente de novo.",
        "Las particiones nuevas no aparecieron. Desconecte y vuelva a conectar la unidad e inténtelo de nuevo.",
        "Die neuen Partitionen sind nicht erschienen. Laufwerk ab- und wieder anstecken und erneut versuchen.",
        "Les nouvelles partitions n'apparaissent pas. Débranchez puis rebranchez le disque et réessayez.",
        "Le nuove partizioni non sono comparse. Scollega e ricollega l'unità, poi riprova.",
        "Новые разделы не появились. Отключите и снова подключите накопитель, затем попробуйте ещё раз.",
        "新分区没有出现。请拔下并重新插入磁盘后重试。",
        "新しいパーティションが表示されません。ドライブを抜き差ししてからやり直してください。"),
    "Couldn't mount {dev} with write access.": (
        "Não foi possível montar {dev} com permissão de escrita.", "No se pudo montar {dev} con permiso de escritura.",
        "{dev} konnte nicht beschreibbar eingehängt werden.", "Impossible de monter {dev} en écriture.",
        "Impossibile montare {dev} in scrittura.", "Не удалось смонтировать {dev} для записи.",
        "无法以可写方式挂载 {dev}。", "{dev} を書き込み可能でマウントできませんでした。"),
    "Couldn't unmount {target}.": (
        "Não foi possível desmontar {target}.", "No se pudo desmontar {target}.",
        "{target} konnte nicht ausgehängt werden.", "Impossible de démonter {target}.",
        "Impossibile smontare {target}.", "Не удалось отмонтировать {target}.", "无法卸载 {target}。",
        "{target} をアンマウントできませんでした。"),
    "The initrd looks broken (no linuxrc).": (
        "O initrd parece corrompido (sem linuxrc).", "El initrd parece dañado (sin linuxrc).",
        "Das initrd scheint beschädigt (kein linuxrc).", "L'initrd semble endommagé (pas de linuxrc).",
        "L'initrd sembra danneggiato (manca linuxrc).", "initrd, похоже, повреждён (нет linuxrc).",
        "initrd 似乎已损坏（缺少 linuxrc）。", "initrd が壊れているようです（linuxrc がない）。"),
    "Couldn't find extlinux and mbr.bin in {file}.": (
        "Não foi possível encontrar extlinux e mbr.bin em {file}.", "No se encontraron extlinux y mbr.bin en {file}.",
        "extlinux und mbr.bin wurden in {file} nicht gefunden.", "Impossible de trouver extlinux et mbr.bin dans {file}.",
        "Impossibile trovare extlinux e mbr.bin in {file}.", "Не удалось найти extlinux и mbr.bin в {file}.",
        "在 {file} 中找不到 extlinux 和 mbr.bin。", "{file} に extlinux と mbr.bin が見つかりませんでした。"),
    "core.img is too big to fit before the first partition.": (
        "O core.img é grande demais para caber antes da primeira partição.",
        "core.img es demasiado grande para caber antes de la primera partición.",
        "core.img ist zu groß für den Platz vor der ersten Partition.",
        "core.img est trop grand pour tenir avant la première partition.",
        "core.img è troppo grande per stare prima della prima partizione.",
        "core.img слишком велик и не помещается перед первым разделом.",
        "core.img 太大，放不进第一个分区之前的空间。",
        "core.img が大きすぎて最初のパーティションの前に収まりません。"),
    "Couldn't read the UUID of {dev}.": (
        "Não foi possível ler o UUID de {dev}.", "No se pudo leer el UUID de {dev}.",
        "Die UUID von {dev} konnte nicht gelesen werden.", "Impossible de lire l'UUID de {dev}.",
        "Impossibile leggere l'UUID di {dev}.", "Не удалось прочитать UUID {dev}.", "无法读取 {dev} 的 UUID。",
        "{dev} の UUID を読み取れませんでした。"),
    "{file} isn't a makeself archive.": (
        "{file} não é um arquivo makeself.", "{file} no es un archivo makeself.", "{file} ist kein makeself-Archiv.",
        "{file} n'est pas une archive makeself.", "{file} non è un archivio makeself.",
        "{file} не является архивом makeself.", "{file} 不是 makeself 压缩包。", "{file} は makeself アーカイブではありません。"),
    "A log was saved to {log}. Do you want to open it?": (
        "Um registro foi salvo em {log}. Deseja abri-lo?", "Se guardó un registro en {log}. ¿Desea abrirlo?",
        "Ein Protokoll wurde unter {log} gespeichert. Möchten Sie es öffnen?",
        "Un journal a été enregistré dans {log}. Voulez-vous l'ouvrir ?",
        "È stato salvato un registro in {log}. Vuoi aprirlo?", "Журнал сохранён в {log}. Открыть его?",
        "日志已保存到 {log}。要打开吗？", "ログを {log} に保存しました。開きますか？"),
    "Open log": (
        "Abrir registro", "Abrir registro", "Protokoll öffnen", "Ouvrir le journal", "Apri registro",
        "Открыть журнал", "打开日志", "ログを開く"),
    "Close": ("Fechar", "Cerrar", "Schließen", "Fermer", "Chiudi", "Закрыть", "关闭", "閉じる"),
    "Installation succeeded.": (
        "Instalação concluída.", "Instalación completada.", "Installation erfolgreich.", "Installation réussie.",
        "Installazione completata.", "Установка завершена.", "安装成功。", "インストールが完了しました。"),
    "Set your computer to boot from this drive.": (
        "Configure o computador para iniciar por esta unidade.",
        "Configure el equipo para arrancar desde esta unidad.",
        "Stellen Sie den Computer so ein, dass er von diesem Laufwerk startet.",
        "Réglez l'ordinateur pour qu'il démarre sur ce disque.",
        "Imposta il computer per avviarsi da questa unità.",
        "Настройте компьютер на загрузку с этого накопителя.",
        "请将电脑设置为从此磁盘启动。",
        "このドライブから起動するようにパソコンを設定してください。"),
}


def main():
    if FROZEN:
        if "LD_LIBRARY_PATH_ORIG" in os.environ:
            os.environ["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH_ORIG"]
        else:
            os.environ.pop("LD_LIBRARY_PATH", None)
    set_language()
    if sys.argv[1:2] == ["--choose"]:
        path = choose_iso(folder=sys.argv[2] if len(sys.argv) > 2 else None)
        if path:
            print(path)
        sys.exit(0 if path else 1)
    if os.geteuid() != 0:
        dialog = Gtk.MessageDialog(message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.CLOSE,
                                   text=tr("The installer must run as root."), title=tr("PorteuX Installer"))
        dialog.format_secondary_text(tr("Run it with sudo or as root."))
        dialog.run()
        sys.exit(1)
    os.environ["PATH"] = os.environ.get("PATH", "") + ":/sbin:/usr/sbin:/usr/local/sbin"
    apply_user_theme()
    window = Installer(sys.argv[1] if len(sys.argv) > 1 else None)
    window.show_all()
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal_add(GLib.PRIORITY_DEFAULT, signum, lambda *_: window.request_quit())
    Gtk.main()


if __name__ == "__main__":
    main()
