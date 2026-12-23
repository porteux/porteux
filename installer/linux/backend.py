import contextlib
import glob
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

import gi

from common.core import (APP_COMMAND, APP_DIR, BOOT_LABEL, BOOT_SIZE_MIB, BOOT_START_SECTOR, DATA_LABEL, FROZEN, GRUB,
                         SYSLINUX, InstallError, environment_languages, grub_boot_code, old_file_flags, set_language,
                         space_checks, tr)
from common.ui import Installer, choose_iso
from gi.repository import Gdk, GLib, Gtk
from linux.startup import SESSION_VARIABLES, read_mounts, session_user, user_session_env

try:
    gi.require_version("GLibUnix", "2.0")
    from gi.repository import GLibUnix
    signal_add = GLibUnix.signal_add
except (ValueError, ImportError):
    signal_add = GLib.unix_signal_add

GUEST_UID = 1000
GUEST_GID = 100
REQUIRED_TOOLS = ["sfdisk", "lsblk", "losetup", "blkid", "findmnt", "blockdev", "mount", "umount", "zstd"]
FAT32_MKFS = [["mkfs.fat", "-F", "32"], ["mkfs.vfat", "-F", "32"]]
FORMATS = {
    "ext4": ("83", [["mkfs.ext4", "-F", "-q", "-L", DATA_LABEL]]),
    "exfat": ("7", [["mkfs.exfat", "-L", DATA_LABEL]]),
    "ntfs": ("7", [["mkfs.ntfs", "-Q", "-F", "-L", DATA_LABEL], ["mkntfs", "-Q", "-F", "-L", DATA_LABEL]]),
    "vfat": ("c", [cmd + ["-n", DATA_LABEL.upper()] for cmd in FAT32_MKFS]),
}
DATA_FS_TYPES = {"ext2", "ext3", "ext4", "xfs", "vfat", "exfat", "ntfs"}
LINUX_FS_TYPES = {"ext2", "ext3", "ext4", "xfs"}
SYSTEM_PATHS = ("/", "/usr", "/home", "/boot", "/boot/efi")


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
        disks.append({"path": d["name"], "name": d["name"], "size": size, "sector": int(d.get("log-sec") or 512),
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
    found = []
    for part, names, needed in space_checks(first, data, items):
        node = part["node"]
        free, present = inspect(node, data_fs if part is data else "vfat", names)
        if free is None:
            return None, tr("{dev} can't be mounted", dev=node)
        if free < needed:
            return None, tr("{dev} has {free} free, {needed} needed", dev=node,
                            free=GLib.format_size(free), needed=GLib.format_size(needed))
        found += present
    old, foreign = old_file_flags(found)
    return {"boot": first["node"], "number": number, "data": data["node"], "data_fs": data_fs,
            "old": old, "foreign": foreign}, None


def disk_contents(path):
    parts = [d for d in lsblk(path, "NAME,TYPE,SIZE,FSTYPE,LABEL") if d["type"] == "part"]
    if parts:
        return [" ".join(filter(None, (p["name"], p["size"], p.get("fstype"), p.get("label")))) for p in parts]
    if run(["blkid", "-p", path]).stdout.strip():
        return [tr("{path} has data", path=path)]
    return []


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


def run_chooser_as_user(user, folder):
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


class LinuxInstaller(Installer):
    log_dir = "/tmp"
    check_disk = staticmethod(analyze_disk)
    describe_disk = staticmethod(disk_contents)
    mount_iso = IsoMount
    find_iso_file = staticmethod(iso_file_of)
    open_file = staticmethod(open_as_user)

    def find_missing_tools(self):
        missing = [t for t in REQUIRED_TOOLS if not shutil.which(t)]
        if not find_tool(FAT32_MKFS):
            missing.append("mkfs.fat")
        return missing

    def fs_missing_tool(self, fs):
        mkfs = FORMATS[fs["id"]][1]
        return None if find_tool(mkfs) else mkfs[0][0]

    def available_disks(self, rescan):
        return list_disks(system_disks(self.source))

    def process_options(self):
        return {"env": external_env()}

    def fix_owner(self, path):
        folder = os.stat(APP_DIR)
        with contextlib.suppress(OSError):
            os.chown(path, folder.st_uid, folder.st_gid)

    def choose_as_user(self, folder):
        user = session_user()
        if not user:
            return False
        self.busy = True
        self.update_state()
        threading.Thread(target=self.choose_thread, args=(user, folder), daemon=True).start()
        return True

    def choose_thread(self, user, folder):
        try:
            GLib.idle_add(self.chosen, run_chooser_as_user(user, folder))
        except Exception:
            GLib.idle_add(lambda: self.chosen(choose_iso(self, folder)))

    def on_destroy(self, widget):
        for target in self.mounts:
            run(["umount", "-l", target])
            with contextlib.suppress(OSError):
                os.rmdir(target)
        super().on_destroy(widget)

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

    def set_guest_owner(self, path):
        for root, dirs, files in os.walk(path):
            os.chown(root, GUEST_UID, GUEST_GID)
            os.chmod(root, 0o755)
            for name in files:
                os.chown(os.path.join(root, name), GUEST_UID, GUEST_GID)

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
        with open(disk, "rb") as dev:
            mbr, core = grub_boot_code(self.source, dev.read(440))
        write_disk(disk, (512, core), (0, mbr))

    def format_disk(self, path, fs):
        self.status(0.01, tr("Unmounting the drive"))
        self.unmount_disk(path)

        self.status(0.02, tr("Creating partitions"))
        part_type, mkfs = FORMATS[fs["id"]]
        table = f"label: dos\nstart={BOOT_START_SECTOR}, size={BOOT_SIZE_MIB}MiB, type=c, bootable\ntype={part_type}\n"
        self.run(["sfdisk", "--wipe", "always", "--wipe-partitions", "always", path], input=table)
        self.run(["blockdev", "--rereadpt", path], check=False)
        boot_dev, data_dev = self.wait_partitions(path)
        self.unmount_disk(path)

        self.status(0.04, tr("Formatting {dev} as {fs}", dev=boot_dev, fs="FAT32"))
        self.run(find_tool(FAT32_MKFS) + ["-n", BOOT_LABEL, boot_dev])
        self.status(0.06, tr("Formatting {dev} as {fs}", dev=data_dev, fs=fs["title"]))
        self.run(find_tool(mkfs) + [data_dev])
        self.settle()
        self.unmount_disk(path)
        return {"boot": boot_dev, "number": 1, "data": data_dev, "data_fs": fs["id"]}

    def install(self, disk, fs, plan):
        path = disk["path"]
        syslinux = self.layout is SYSLINUX
        self.log(run(["lsblk", "-o", "NAME,SIZE,TYPE,FSTYPE,LABEL,MOUNTPOINT", path]).stdout.rstrip())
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

        with tempfile.TemporaryDirectory(prefix="porteux-tools-") as work:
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


def main():
    if FROZEN:
        if "LD_LIBRARY_PATH_ORIG" in os.environ:
            os.environ["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH_ORIG"]
        else:
            os.environ.pop("LD_LIBRARY_PATH", None)
    set_language(environment_languages())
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
    window = LinuxInstaller(sys.argv[1] if len(sys.argv) > 1 else None)
    window.show_all()
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal_add(GLib.PRIORITY_DEFAULT, signum, lambda *_: window.request_quit())
    Gtk.main()
