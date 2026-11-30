#!/usr/bin/env python3
import contextlib
import glob
import io
import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

MIB = 1024 * 1024
BOOT_SIZE_MIB = 500
BOOT_START_SECTOR = 2048
GUEST_UID = 1000
GUEST_GID = 100
DATA_LABEL = "PorteuX"
BOOT_LABEL = "PORTEUXBOOT"
FROZEN = getattr(sys, "frozen", False)
APP_COMMAND = [sys.executable] if FROZEN else [sys.executable, os.path.abspath(__file__)]
SESSION_VARIABLES = ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "LANG")

GRUB = {
    "boot_dir": "boot/porteux",
    "files": ["boot/porteux/initrd.zst", "boot/porteux/porteux.cfg", "boot/grub/boot.img", "boot/grub/core.img"],
    "skip": {"boot/grub/eltorito.img", "boot/grub/efi.img", "boot/grub/boot_hybrid.img"},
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
CONFIRM_WORD = "erase"

FILESYSTEMS = [
    {
        "id": "ext4",
        "title": "ext4 (recommended)",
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


def find_tool(candidates):
    return next((cmd for cmd in candidates if shutil.which(cmd[0])), None)


def run(cmd, log=None, input=None):
    if log:
        log("$ " + shlex.join(cmd))
    r = subprocess.run(cmd, input=input, capture_output=True, text=True)
    output = (r.stdout + r.stderr).strip()
    if log and output:
        log(output)
    return r


def lsblk(dev, columns, *options):
    r = run(["lsblk", "-J", "-l", "-p", *options, "-o", columns, *([dev] if dev else [])])
    return json.loads(r.stdout)["blockdevices"] if r.stdout.strip() else []


def mount_targets(dev, writable=False):
    r = run(["findmnt", "-J", "-l", "-S", dev, "-o", "TARGET,OPTIONS"])
    found = json.loads(r.stdout)["filesystems"] if r.stdout.strip() else []
    return [m["target"] for m in found if not writable or "rw" in m["options"].split(",")]


def swap_devices():
    with open("/proc/swaps") as f:
        return {line.split()[0] for line in f.readlines()[1:]}


def loop_devices():
    r = run(["losetup", "-J", "-O", "NAME,BACK-FILE,BACK-MAJ:MIN"])
    return json.loads(r.stdout)["loopdevices"] if r.stdout.strip() else []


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
        raise InstallError(f"{run_path} isn't a makeself archive.")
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
    return {d["name"] for d in lsblk(dev, "NAME,TYPE", "-s") if d["type"] == "disk"}


def device_of_path(path):
    return run(["findmnt", "-no", "SOURCE", "-T", path]).stdout.strip().split("[")[0]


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
    devices.update(device_of_path(p) for p in paths if os.path.exists(p))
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
        return None, "it has no partition table"
    table = json.loads(r.stdout)["partitiontable"]
    if table["label"] != "dos":
        return None, f"it uses a {table['label'].upper()} partition table, which can't boot on BIOS computers"
    if table.get("sectorsize", 512) != 512:
        return None, "only drives with 512-byte sectors can boot on BIOS computers"
    parts = sorted(table.get("partitions", []), key=lambda p: p["start"])
    if not parts:
        return None, "it has no partitions"
    first = parts[0]
    number = int(re.search(r"(\d+)$", first["node"]).group(1))
    core_sectors = 0
    if layout is GRUB:
        core_sectors = (os.path.getsize(os.path.join(source, "boot/grub/core.img")) + 511) // 512
    if number > 4:
        return None, "the first partition is a logical partition"
    if first["start"] <= core_sectors:
        return None, "the first partition starts too early to fit the BIOS bootloader"
    if probe(first["node"]) != ("vfat", "FAT32"):
        return None, "the first partition isn't FAT32, which UEFI computers need"
    data, data_fs = first, "vfat"
    for p in parts[1:]:
        fstype = probe(p["node"])[0]
        if fstype in DATA_FS_TYPES:
            data, data_fs = p, fstype
            break
    boot_bytes, data_bytes = (n + 16 * MIB for n in copy_sizes(items))
    same = data is first
    free, found = inspect(first["node"], "vfat", OLD_BOOT_PATHS + PORTEUX_BOOT_MARKERS)
    if free is None:
        return None, f"{first['node']} can't be mounted"
    needed = boot_bytes + (data_bytes if same else 0)
    if free < needed:
        return None, f"{first['node']} has {GLib.format_size(free)} free, {GLib.format_size(needed)} needed"
    if not same:
        free, data_found = inspect(data["node"], data_fs, OLD_DATA_PATHS)
        if free is None:
            return None, f"{data['node']} can't be mounted"
        if free < data_bytes:
            return None, f"{data['node']} has {GLib.format_size(free)} free, {GLib.format_size(data_bytes)} needed"
        found += data_found
    foreign = any(n in found for n in ("boot", "EFI/BOOT")) and not any(n in found for n in PORTEUX_BOOT_MARKERS)
    old = any(n in found for n in OLD_BOOT_PATHS + OLD_DATA_PATHS)
    return {"boot": first["node"], "number": number, "data": data["node"], "data_fs": data_fs,
            "old": old, "foreign": foreign}, None


def safe_analyze_disk(*args):
    try:
        return analyze_disk(*args)
    except Exception as e:
        return None, f"the drive couldn't be checked ({e})"


def disk_contents(path):
    parts = [d for d in lsblk(path, "NAME,TYPE,SIZE,FSTYPE,LABEL") if d["type"] == "part"]
    if parts:
        return [" ".join(filter(None, (p["name"], p["size"], p.get("fstype"), p.get("label")))) for p in parts]
    if run(["blkid", "-p", path]).stdout.strip():
        return [f"{path} has data"]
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


def choose_iso(parent=None):
    dialog = Gtk.FileChooserDialog(title="PorteuX ISO file", parent=parent, action=Gtk.FileChooserAction.OPEN)
    dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Open", Gtk.ResponseType.OK)
    iso_filter = Gtk.FileFilter()
    iso_filter.set_name("ISO images")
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


def session_user():
    uid = int(os.environ.get("PKEXEC_UID") or os.environ.get("SUDO_UID") or 0)
    return pwd.getpwuid(uid) if uid else None


def parent_pid(pid):
    with open(f"/proc/{pid}/stat") as f:
        return int(f.read().rsplit(")", 1)[1].split()[1])


def user_session_env(uid):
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
        if b"DBUS_SESSION_BUS_ADDRESS" in env:
            return {k.decode(errors="replace"): v.decode(errors="replace") for k, v in env.items()}
    return {}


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


def choose_as_user(user):
    r = subprocess.run([*APP_COMMAND, "--choose"], capture_output=True, text=True, **user_env(user))
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def open_as_user(path):
    user = session_user()
    subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, **(user_env(user) if user else {}))


def elevate():
    if os.geteuid() == 0:
        return
    if not shutil.which("pkexec"):
        dialog = Gtk.MessageDialog(message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.CLOSE,
                                   text="The installer must run as root.")
        dialog.format_secondary_text("Run it with sudo or as root.")
        dialog.run()
        sys.exit(1)
    if "XAUTHORITY" not in os.environ and os.path.isfile(os.path.expanduser("~/.Xauthority")):
        os.environ["XAUTHORITY"] = os.path.expanduser("~/.Xauthority")
    env = [f"{k}={os.environ[k]}" for k in SESSION_VARIABLES if k in os.environ]
    args = [os.path.abspath(a) if os.path.exists(a) else a for a in sys.argv[1:]]
    os.execvp("pkexec", ["pkexec", "env", *env, *APP_COMMAND, *args])


class Installer(Gtk.Window):
    def __init__(self, initial_source):
        super().__init__(title="PorteuX Installer")
        self.set_border_width(16)
        self.set_default_size(680, -1)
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

        box.pack_start(self.heading("1. PorteuX ISO"), False, False, 0)
        row = Gtk.Box(spacing=6)
        self.source_entry = Gtk.Entry(editable=False, hexpand=True)
        iso_button = Gtk.Button(label="Open…")
        iso_button.connect("clicked", self.on_choose_iso)
        row.pack_start(self.source_entry, True, True, 0)
        row.pack_start(iso_button, False, False, 0)
        box.pack_start(row, False, False, 0)

        box.pack_start(self.heading("2. Drive"), False, False, 0)
        row = Gtk.Box(spacing=6)
        self.disk_combo = Gtk.ComboBoxText(hexpand=True)
        self.disk_combo.set_tooltip_text("The drives running this system are not listed.")
        self.disk_changed = self.disk_combo.connect("changed", lambda *_: self.analyze())
        refresh_button = Gtk.Button(label="Refresh")
        refresh_button.connect("clicked", lambda *_: self.refresh_disks())
        row.pack_start(self.disk_combo, True, True, 0)
        row.pack_start(refresh_button, False, False, 0)
        box.pack_start(row, False, False, 0)
        self.controls = [iso_button, self.disk_combo, refresh_button]
        self.drive_status = self.text("")
        self.drive_status.set_no_show_all(True)
        box.pack_start(self.drive_status, False, False, 0)
        self.keep_radio = Gtk.RadioButton.new_with_label(None, "Keep partitions and files (no formatting)")
        self.erase_radio = Gtk.RadioButton.new_with_label_from_widget(self.keep_radio, "Erase the drive and create new partitions")
        for button in (self.keep_radio, self.erase_radio):
            button.connect("toggled", lambda *_: self.update_state())
            box.pack_start(button, False, False, 0)

        self.fs_box = Gtk.Box(spacing=12, margin_start=26)
        box.pack_start(self.fs_box, False, False, 0)
        self.fs_buttons = []
        group = None
        for fs in FILESYSTEMS:
            tool = find_tool(fs["mkfs"])
            title = fs["title"] if tool else f"{fs['title']} (needs {fs['mkfs'][0][0]})"
            button = Gtk.RadioButton.new_with_label_from_widget(group, title)
            group = group or button
            button.set_sensitive(tool is not None)
            button.set_tooltip_text(f"+ {fs['pros']}\n− {fs['cons']}")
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
        self.install_button = Gtk.Button(label="Install")
        self.install_button.get_style_context().add_class("suggested-action")
        self.install_button.connect("clicked", self.on_install)
        row.pack_start(self.tools_status, True, True, 0)
        row.pack_end(self.install_button, False, False, 0)
        box.pack_start(row, False, False, 0)

        self.missing_tools = [t for t in REQUIRED_TOOLS if not shutil.which(t)]
        if not find_tool(FAT32_MKFS):
            self.missing_tools.append("mkfs.fat")
        if self.missing_tools:
            self.tools_status.set_markup(f"<b>Missing tools:</b> {', '.join(self.missing_tools)}")

        self.connect("delete-event", lambda *_: self.busy)
        self.connect("destroy", self.on_destroy)
        self.update_state()
        GLib.idle_add(self.load_initial_source, initial_source)

    def load_initial_source(self, initial_source):
        if initial_source and initial_source.lower().endswith(".iso"):
            self.use_iso(initial_source)
        elif initial_source:
            self.set_source(initial_source, initial_source)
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
        path = os.path.dirname(os.path.abspath(APP_COMMAND[-1]))
        if not check_source(path)[1]:
            self.set_source(path, iso_file_of(path) or path)

    def set_source(self, path, display, on_valid=None):
        layout, missing = check_source(path)
        if missing:
            self.message(Gtk.MessageType.ERROR, "This is not a PorteuX ISO", "Missing:\n" + "\n".join(missing))
            return False
        if on_valid:
            on_valid()
        self.source = os.path.abspath(path)
        self.source_display = display
        self.layout = layout
        self.items = plan_copy(self.source, layout)
        self.source_entry.set_text(display)
        self.refresh_disks()
        return True

    def release_iso(self, mount_dir):
        run(["umount", mount_dir])
        try:
            os.rmdir(mount_dir)
        except OSError:
            pass

    def use_iso(self, path):
        mount_dir = tempfile.mkdtemp(prefix="porteux-iso-")
        r = run(["mount", "-o", "loop,ro", path, mount_dir])
        if r.returncode:
            os.rmdir(mount_dir)
            self.message(Gtk.MessageType.ERROR, "Couldn't open the ISO", r.stderr.strip())
            return
        if not self.set_source(mount_dir, path, lambda: self.iso_mount and self.release_iso(self.iso_mount)):
            self.release_iso(mount_dir)
            return
        self.iso_mount = mount_dir

    def on_choose_iso(self, _):
        user = session_user()
        if not user:
            self.chosen(choose_iso(self))
            return
        self.busy = True
        self.update_state()
        threading.Thread(target=self.choose_thread, args=(user,), daemon=True).start()

    def choose_thread(self, user):
        try:
            GLib.idle_add(self.chosen, choose_as_user(user))
        except Exception:
            GLib.idle_add(lambda: self.chosen(choose_iso(self)))

    def chosen(self, path):
        self.busy = False
        if path:
            self.use_iso(path)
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
        self.analyze()

    def analyze(self):
        path = self.disk_combo.get_active_id()
        self.analysis = None
        self.analysis_serial += 1
        self.drive_status.set_visible(False)
        if path and self.source:
            self.analyzing = True
            self.keep_radio.set_tooltip_text("Checking the drive…")
            serial = self.analysis_serial
            args = (path, self.source, self.layout, self.items)
            threading.Thread(target=lambda: GLib.idle_add(self.analyzed, serial, *safe_analyze_disk(*args)),
                             daemon=True).start()
        else:
            self.analyzing = False
            self.keep_radio.set_tooltip_text("Choose the PorteuX ISO first." if path else "Choose a drive first.")
            self.erase_radio.set_active(True)
        self.update_state()

    def analyzed(self, serial, analysis, reason):
        if serial != self.analysis_serial:
            return
        self.analyzing = False
        self.analysis = analysis
        if analysis:
            text = (f"No formatting needed: /boot and /EFI go to {analysis['boot']}, "
                    f"/porteux to {analysis['data']} ({analysis['data_fs']}). Your files are kept")
            text += self.old_files_note(analysis) + "."
            self.drive_status.set_markup(GLib.markup_escape_text(text))
            self.drive_status.set_visible(True)
        self.keep_radio.set_tooltip_text(None if analysis else f"Not available: {reason}.")
        (self.keep_radio if analysis else self.erase_radio).set_active(True)
        self.update_state()

    def old_files_note(self, analysis):
        if analysis["foreign"]:
            return f", the existing /boot and /EFI/BOOT folders are moved to {OLD_FILES}"
        if analysis["old"]:
            return f", old PorteuX files are moved to {OLD_FILES}"
        return ""

    def selected_fs(self):
        return next((fs for fs, button in self.fs_buttons if button.get_active()), None)

    def update_state(self):
        idle = not self.busy
        for widget in self.controls:
            widget.set_sensitive(idle)
        self.keep_radio.set_sensitive(idle and self.analysis is not None)
        self.erase_radio.set_sensitive(idle and bool(self.disk_combo.get_active_id()))
        erase = self.erase_radio.get_active()
        self.fs_box.set_sensitive(idle and erase)
        ready = (idle and not self.analyzing and self.source and self.disk_combo.get_active_id()
                 and not self.missing_tools and (self.selected_fs() if erase else self.analysis))
        self.install_button.set_sensitive(bool(ready))

    def message(self, kind, title, text):
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=kind,
                                   buttons=Gtk.ButtonsType.CLOSE, text=text, title=title)
        dialog.run()
        dialog.destroy()

    def confirm(self, title, text, button, style=None, kind=Gtk.MessageType.WARNING, cancel="Cancel"):
        dialog = Gtk.MessageDialog(transient_for=self, modal=True, message_type=kind, text=text, title=title)
        dialog.add_button(cancel, Gtk.ResponseType.CANCEL)
        ok = dialog.add_button(button, Gtk.ResponseType.OK)
        if style:
            ok.get_style_context().add_class(style)
        answer = dialog.run()
        dialog.destroy()
        return answer == Gtk.ResponseType.OK

    def on_install(self, _):
        disk = self.disks[self.disk_combo.get_active_id()]
        if self.keep_radio.get_active():
            text = f"PorteuX will be installed on {disk['label']}. Your files are kept"
            text += self.old_files_note(self.analysis) + ". "
            if self.analysis["foreign"]:
                text += "Other systems on this drive may stop booting."
            else:
                text += "The drive's boot code is replaced, so other systems on it may stop booting on BIOS computers."
            if self.confirm("Install without formatting", text, "Install", "suggested-action"):
                self.start(disk, None)
            return
        boot_bytes, data_bytes = copy_sizes(self.items)
        if boot_bytes > (BOOT_SIZE_MIB - 20) * MIB:
            self.message(Gtk.MessageType.ERROR, "The boot files don't fit in the boot partition",
                         f"They need {GLib.format_size(boot_bytes)}.")
            return
        if disk["size"] - (BOOT_SIZE_MIB + 2) * MIB < data_bytes + 100 * MIB:
            self.message(Gtk.MessageType.ERROR, "The drive is too small",
                         f"It needs at least {GLib.format_size(data_bytes + (BOOT_SIZE_MIB + 102) * MIB)}.")
            return
        if disk["sector"] != 512:
            self.message(Gtk.MessageType.ERROR, "This drive is not supported",
                         "Only drives with 512-byte sectors can boot in BIOS mode.")
            return
        contents = disk_contents(disk["path"])
        if contents:
            confirmed = self.confirm_typed(disk, contents)
        else:
            confirmed = self.confirm("Erase drive", f"{disk['label']} will be erased.", "Erase and install",
                                     "destructive-action")
        if confirmed:
            self.start(disk, self.selected_fs())

    def confirm_typed(self, disk, contents):
        dialog = Gtk.Dialog(title="Erase drive", transient_for=self, modal=True)
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        ok = dialog.add_button("Erase and install", Gtk.ResponseType.OK)
        ok.get_style_context().add_class("destructive-action")
        ok.set_sensitive(False)
        box = dialog.get_content_area()
        box.set_spacing(10)
        box.set_border_width(16)
        box.pack_start(self.text(f"<b>All data on {GLib.markup_escape_text(disk['label'])} will be erased.</b> "
                                 "This can't be undone."), False, False, 0)
        listing = self.text(GLib.markup_escape_text("\n".join(contents)))
        listing.get_style_context().add_class("monospace")
        box.pack_start(listing, False, False, 0)
        box.pack_start(self.text(f"Type <b>{CONFIRM_WORD}</b> to confirm:"), False, False, 0)
        entry = Gtk.Entry(activates_default=True)
        box.pack_start(entry, False, False, 0)

        def matches():
            return entry.get_text().strip().lower() == CONFIRM_WORD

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
        if self.iso_mount:
            self.release_iso(self.iso_mount)
        Gtk.main_quit()

    def log(self, text):
        self.log_file.write(text + "\n")
        self.log_file.flush()

    def status(self, fraction, text):
        def apply():
            self.progress.set_fraction(fraction)
            self.progress.set_text(text)
        GLib.idle_add(apply)
        self.log(f"== {text}")

    def run(self, cmd, input=None, check=True):
        r = run(cmd, self.log, input)
        if check and r.returncode:
            raise InstallError(f"'{cmd[0]}' failed with exit code {r.returncode}.")
        return r

    def settle(self):
        if shutil.which("udevadm"):
            self.run(["udevadm", "settle"], check=False)

    def unmount_disk(self, disk):
        swaps = swap_devices()
        for d in lsblk(disk, "NAME"):
            if d["name"] in swaps:
                self.run(["swapoff", d["name"]])
            for target in sorted(mount_targets(d["name"]), key=len, reverse=True):
                if self.run(["umount", target], check=False).returncode:
                    raise InstallError(f"Couldn't unmount {target}. Close any program using it and try again.")

    def wait_partitions(self, disk):
        self.settle()
        for _ in range(40):
            parts = [d["name"] for d in lsblk(disk, "NAME,TYPE") if d["type"] == "part"]
            if len(parts) >= 2 and all(os.path.exists(p) for p in parts[:2]):
                return parts[:2]
            time.sleep(0.5)
        raise InstallError("The new partitions didn't show up. Unplug and plug the drive, then try again.")

    def mount(self, dev, fstype):
        existing = mount_targets(dev, writable=True)
        if existing:
            self.log(f"Using {dev} mounted at {existing[0]}")
            return existing[0]
        target = tempfile.mkdtemp(prefix="porteux-install-")
        if not mount_dev(dev, fstype, target, log=self.log):
            os.rmdir(target)
            raise InstallError(f"Couldn't mount {dev} with write access.")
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
                        raise InstallError(f"Couldn't unmount {target}.")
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
                                    f"Copying files ({GLib.format_size(done)} of {GLib.format_size(total)})")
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
        self.status(0.08, "Moving old PorteuX files")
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
                raise InstallError("The initrd looks broken (no linuxrc).")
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
            raise InstallError("Couldn't find extlinux and mbr.bin in porteux-installer-for-linux.run.")
        os.chmod(tools[extlinux], 0o755)
        self.run([tools[extlinux], "-i", os.path.join(boot_mnt, "boot/syslinux")])
        return tools["mbr.bin"]

    def write_mbr(self, disk, mbr_path):
        with open(mbr_path, "rb") as f:
            code = f.read(440)
        with open(disk, "r+b") as dev:
            dev.write(code)
            dev.flush()
            os.fsync(dev.fileno())

    def write_grub(self, disk):
        with open(os.path.join(self.source, "boot/grub/boot.img"), "rb") as f:
            boot = f.read(512)
        with open(os.path.join(self.source, "boot/grub/core.img"), "rb") as f:
            core = f.read()
        if len(core) > (BOOT_START_SECTOR - 1) * 512:
            raise InstallError("core.img is too big to fit before the first partition.")
        with open(disk, "r+b") as dev:
            mbr = bytearray(dev.read(512))
            mbr[0:3] = boot[0:3]
            mbr[90:440] = boot[90:440]
            mbr[102:104] = b"\x90\x90"
            dev.seek(512)
            dev.write(core)
            dev.seek(0)
            dev.write(bytes(mbr[:440]))
            dev.flush()
            os.fsync(dev.fileno())

    def format_disk(self, path, fs):
        self.status(0.01, "Unmounting the drive")
        self.unmount_disk(path)

        self.status(0.02, "Creating partitions")
        table = f"label: dos\nstart={BOOT_START_SECTOR}, size={BOOT_SIZE_MIB}MiB, type=c, bootable\ntype={fs['type']}\n"
        self.run(["sfdisk", "--wipe", "always", "--wipe-partitions", "always", path], input=table)
        self.run(["blockdev", "--rereadpt", path], check=False)
        boot_dev, data_dev = self.wait_partitions(path)
        self.unmount_disk(path)

        self.status(0.04, f"Formatting {boot_dev} as FAT32")
        self.run(find_tool(FAT32_MKFS) + ["-n", BOOT_LABEL, boot_dev])
        self.status(0.06, f"Formatting {data_dev} as {fs['title'].split()[0]}")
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
                raise InstallError(f"Couldn't read the UUID of {plan['data']}.")

            boot_mnt = self.mount(plan["boot"], "vfat")
            data_mnt = boot_mnt if plan["data"] == plan["boot"] else self.mount(plan["data"], plan["data_fs"])
            self.move_old_files(boot_mnt, data_mnt)

            self.copy_files([boot_mnt, data_mnt], 0.08, 0.9)
            if plan["data_fs"] in LINUX_FS_TYPES:
                self.status(0.9, "Setting permissions")
                self.set_guest_owner(os.path.join(data_mnt, "porteux"))

            self.status(0.92, "Saving the PorteuX partition ID in the initrd")
            self.update_initrd(os.path.join(boot_mnt, self.layout["boot_dir"], "initrd.zst"), uuid)

            if syslinux:
                self.status(0.94, "Installing extlinux")
                mbr = self.install_extlinux(boot_mnt, work)

            self.status(0.96, "Writing remaining data to the drive")
            os.sync()
            self.unmount_all(check=True)

            self.status(0.98, "Installing the BIOS bootloader")
            self.run(["sfdisk", "--no-reread", "--no-tell-kernel", "-A", path, str(plan["number"])])
            if syslinux:
                self.write_mbr(path, mbr)
            else:
                self.write_grub(path)
            self.status(1.0, "Done")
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
                GLib.idle_add(self.finished, error, disk)

    def finished(self, error, disk):
        self.busy = False
        self.log_file.close()
        if error:
            self.progress.set_text("Installation failed")
            text = f"{error}\n\nA log was saved to {self.log_path}. Do you want to open it?"
            if self.confirm("Installation failed", text, "Open log", kind=Gtk.MessageType.ERROR, cancel="Close"):
                open_as_user(self.log_path)
        else:
            os.remove(self.log_path)
            self.message(Gtk.MessageType.INFO, "PorteuX was installed",
                         f"You can unplug {disk['path']} now. Set your computer to boot from this drive.")
        self.refresh_disks(keep_selection=False)


def main():
    if FROZEN:
        if "LD_LIBRARY_PATH_ORIG" in os.environ:
            os.environ["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH_ORIG"]
        else:
            os.environ.pop("LD_LIBRARY_PATH", None)
    if sys.argv[1:] == ["--choose"]:
        path = choose_iso()
        if path:
            print(path)
        sys.exit(0 if path else 1)
    elevate()
    os.environ["PATH"] = os.environ.get("PATH", "") + ":/sbin:/usr/sbin:/usr/local/sbin"
    window = Installer(sys.argv[1] if len(sys.argv) > 1 else None)
    window.show_all()
    Gtk.main()


if __name__ == "__main__":
    main()
