import base64
import contextlib
import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import _winapi

from common.core import (APP_DIR, BOOT_LABEL, BOOT_SIZE_MIB, BOOT_START_SECTOR, DATA_LABEL, FROZEN, GRUB, MIB,
                         InstallError, copy_sizes, environment_languages, grub_boot_code, old_file_flags,
                         set_language, space_checks, tr)
from common.ui import Installer
from gi.repository import GLib, Gtk

CREATE_NO_WINDOW = 0x08000000
ZSTD = os.path.join(sys._MEIPASS, "zstd.exe") if FROZEN else shutil.which("zstd") or ""
MKE2FS = os.path.join(sys._MEIPASS, "mke2fs.exe") if FROZEN else shutil.which("mke2fs") or ""
WINDOWS_FS = {"FAT32": "vfat", "FAT": "vfat", "exFAT": "exfat", "NTFS": "ntfs", "ext4": "ext4"}
FORMATS = {"vfat": ("FAT32", "FAT32", DATA_LABEL.upper()), "exfat": ("exFAT", "IFS", DATA_LABEL),
           "ntfs": ("NTFS", "IFS", DATA_LABEL), "ext4": ("ext4", "IFS", DATA_LABEL)}
LINUX_MBR_TYPE = 0x83
FAT32_MAX_BYTES = 32 * 1024 * MIB
SERIAL_OFFSETS = {"FAT32": 67, "FAT": 39, "exFAT": 100}

LIST_DISKS = """
ConvertTo-Json -Compress -Depth 3 -InputObject @(Get-Disk | Where-Object {
    -not $_.IsBoot -and -not $_.IsSystem -and -not $_.IsReadOnly -and -not $_.IsOffline -and $_.Size -gt 0 -and
    "$($_.BusType)" -ne 'File Backed Virtual'
} | ForEach-Object {
    $letters = @(Get-Partition -DiskNumber $_.Number -ErrorAction SilentlyContinue |
                 ForEach-Object { "$($_.DriveLetter)".Trim([char]0) } | Where-Object { $_ })
    [pscustomobject]@{number = $_.Number; size = $_.Size; sector = $_.LogicalSectorSize; model = $_.FriendlyName;
                      bus = "$($_.BusType)"; letters = $letters}
})
"""
DISK_INFO = """
$disk = Get-Disk -Number $number
$parts = @(Get-Partition -DiskNumber $number -ErrorAction SilentlyContinue | Sort-Object Offset | ForEach-Object {
    $volume = $_ | Get-Volume -ErrorAction SilentlyContinue
    [pscustomobject]@{number = $_.PartitionNumber; offset = $_.Offset; size = $_.Size; type = "$($_.Type)";
                      mbr = $_.MbrType; letter = "$($_.DriveLetter)".Trim([char]0); volume = $volume.Path;
                      fs = $volume.FileSystem; free = $volume.SizeRemaining; label = $volume.FileSystemLabel}
})
ConvertTo-Json -Compress -Depth 4 -InputObject ([pscustomobject]@{
    style = "$($disk.PartitionStyle)"; sector = $disk.LogicalSectorSize; parts = $parts})
"""
LOG_DISK = """
Get-Partition -DiskNumber $number -ErrorAction SilentlyContinue | Format-Table -AutoSize | Out-String -Width 200
"""
MOUNT_ISO = """
$own = -not (Get-DiskImage -ImagePath $iso).Attached
if ($own) { Mount-DiskImage -ImagePath $iso -Access ReadOnly -StorageType ISO | Out-Null }
$letter = ''
for ($n = 0; $n -lt 40 -and -not $letter; $n++) {
    $letter = "$((Get-DiskImage -ImagePath $iso | Get-Volume -ErrorAction SilentlyContinue).DriveLetter)".Trim([char]0)
    if (-not $letter) { Start-Sleep -Milliseconds 250 }
}
if (-not $letter -and $own) { Dismount-DiskImage -ImagePath $iso | Out-Null }
ConvertTo-Json -Compress -InputObject ([pscustomobject]@{letter = $letter; own = $own})
"""
DISMOUNT_ISO = "Dismount-DiskImage -ImagePath $iso | Out-Null"
ISO_OF_LETTER = """
$image = Get-Volume -DriveLetter $letter | Get-DiskImage -ErrorAction SilentlyContinue
if ($image) { $image.ImagePath }
"""
FORMAT_DISK = """
if ("$((Get-Disk -Number $number).PartitionStyle)" -ne 'RAW') {
    Clear-Disk -Number $number -RemoveData -RemoveOEM -Confirm:$false
}
$style = "$((Get-Disk -Number $number).PartitionStyle)"
if ($style -eq 'RAW') { Initialize-Disk -Number $number -PartitionStyle MBR }
elseif ($style -ne 'MBR') { Set-Disk -Number $number -PartitionStyle MBR }
$boot = New-Partition -DiskNumber $number -Offset $offset -Size $bootSize -MbrType FAT32 -IsActive
$data = New-Partition -DiskNumber $number -UseMaximumSize -MbrType $dataType
Format-Volume -Partition $boot -FileSystem FAT32 -NewFileSystemLabel $bootLabel -Force -Confirm:$false | Out-Null
if ($dataFs -eq 'ext4') { Set-Partition -InputObject $data -MbrType $linuxType }
else { Format-Volume -Partition $data -FileSystem $dataFs -NewFileSystemLabel $dataLabel -Force -Confirm:$false | Out-Null }
"""
MOUNT_PARTITION = """
$partition = Get-Partition -DiskNumber $number -PartitionNumber $partitionNumber
$letter = "$($partition.DriveLetter)".Trim([char]0)
if ($letter) { $letter + ':\\' } else { Add-PartitionAccessPath -InputObject $partition -AccessPath $folder; $folder }
"""
UNMOUNT_PARTITION = "Remove-PartitionAccessPath -DiskNumber $number -PartitionNumber $partitionNumber -AccessPath $folder"
FLUSH_DISK = "Get-Partition -DiskNumber $number | Get-Volume -ErrorAction SilentlyContinue | Write-VolumeCache"
UPDATE_DISK = "Update-Disk -Number $number"


class IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in ("reads", "writes", "others", "read_bytes", "write_bytes",
                                                         "other_bytes")]


def ps_value(value):
    if isinstance(value, int):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def powershell(script, log=None, **values):
    script = "".join(f"${name} = {ps_value(value)}\n" for name, value in values.items()) + script.strip()
    if log:
        log("PS> " + script)
    wrapped = ("$ErrorActionPreference = 'Stop'\n$ProgressPreference = 'SilentlyContinue'\n"
               "[Console]::OutputEncoding = [Text.Encoding]::UTF8\n"
               f"try {{\n{script}\n}} catch {{ [Console]::Error.WriteLine($_.Exception.Message); exit 1 }}\n")
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-EncodedCommand", base64.b64encode(wrapped.encode("utf-16-le")).decode()],
                       stdin=subprocess.DEVNULL, capture_output=True, creationflags=CREATE_NO_WINDOW)
    out = r.stdout.decode("utf-8", "replace").strip()
    err = "\n".join(line for line in r.stderr.decode("utf-8", "replace").splitlines()
                    if line.strip() and not line.startswith(("#< CLIXML", "<Objs")))
    if log and (out or err):
        log("\n".join(filter(None, (out, err))))
    if r.returncode:
        raise InstallError(err or tr("'{cmd}' failed with exit code {code}.", cmd="powershell", code=r.returncode))
    return out


def powershell_json(script, log=None, **values):
    out = powershell(script, log, **values)
    return json.loads(out) if out else None


def ui_language():
    buffer = ctypes.create_unicode_buffer(85)
    kernel32 = ctypes.windll.kernel32
    if kernel32.LCIDToLocaleName(kernel32.GetUserDefaultUILanguage(), buffer, len(buffer), 0):
        return buffer.value.replace("-", "_")
    return ""


def drive_letter(path):
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    return drive[0].upper() if len(drive) == 2 and drive[1] == ":" else None


def disk_number(path):
    return int(path.rsplit("PhysicalDrive", 1)[1])


def disk_device(number):
    return rf"\\.\PhysicalDrive{number}"


def partition_device(number, partition):
    return rf"\\?\GLOBALROOT\Device\Harddisk{number}\Partition{partition}"


def disk_info(number, log=None):
    return powershell_json(DISK_INFO, log, number=number)


def part_name(part):
    return f"{part['letter']}:" if part.get("letter") else tr("partition {number}", number=part["number"])


def make_plan(boot, data, **flags):
    return {"boot": part_name(boot), "number": boot["number"], "boot_offset": boot["offset"],
            "data": part_name(data), "data_number": data["number"], "data_offset": data["offset"],
            "data_type": data["fs"], "data_fs": WINDOWS_FS[data["fs"]], **flags}


def volume_uuid(number, offset, fs):
    with open(disk_device(number), "rb", buffering=0) as dev:
        dev.seek(offset)
        sector = dev.read(512)
    if fs == "NTFS":
        return f"{int.from_bytes(sector[72:80], 'little'):016X}"
    start = SERIAL_OFFSETS[fs]
    serial = int.from_bytes(sector[start:start + 4], "little")
    return f"{serial >> 16:04X}-{serial & 0xFFFF:04X}"


class IsoMount:
    def __init__(self, iso):
        self.iso = os.path.abspath(iso)
        try:
            result = powershell_json(MOUNT_ISO, iso=self.iso)
        except InstallError as e:
            raise OSError(str(e))
        if not result or not result["letter"]:
            raise OSError(tr("mount failed"))
        self.own = result["own"]
        self.path = result["letter"] + ":\\"

    def close(self):
        if self.own:
            with contextlib.suppress(InstallError):
                powershell(DISMOUNT_ISO, iso=self.iso)


class WindowsInstaller(Installer):
    layouts = (GRUB,)
    zstd_path = ZSTD
    disk_cache = None

    def find_missing_tools(self):
        return [tool for tool, found in (("powershell", shutil.which("powershell.exe")), ("zstd", os.path.isfile(ZSTD)))
                if not found]

    def fs_missing_tool(self, fs):
        return "mke2fs" if fs["id"] == "ext4" and not os.path.isfile(MKE2FS) else None

    def fs_problem(self, fs, disk):
        if fs["id"] == "vfat" and disk["size"] - BOOT_START_SECTOR * 512 - BOOT_SIZE_MIB * MIB > FAT32_MAX_BYTES:
            return tr("Windows can't create FAT32 partitions bigger than 32 GB. Choose exFAT or NTFS.")
        return None

    def process_options(self):
        return {"creationflags": CREATE_NO_WINDOW}

    def available_disks(self, rescan):
        if rescan or self.disk_cache is None:
            try:
                self.disk_cache = powershell_json(LIST_DISKS) or []
            except InstallError as e:
                self.message(Gtk.MessageType.ERROR, tr("No drives available"), str(e))
                return []
        paths = [APP_DIR] + [p for p in (self.source, self.iso_mount and self.iso_mount.iso) if p]
        letters = {drive_letter(p) for p in paths}
        disks = []
        for d in self.disk_cache:
            if letters & set(d["letters"]):
                continue
            size = int(d["size"])
            name = tr("Disk {number}", number=d["number"])
            model = " ".join((d.get("model") or "").split())
            bus = f" ({d['bus']})" if d.get("bus") not in (None, "", "Unknown") else ""
            disks.append({"path": disk_device(d["number"]), "number": d["number"], "name": name, "size": size,
                          "sector": int(d.get("sector") or 512), "label": f"{model or name} {GLib.format_size(size)}{bus}"})
        return disks

    def check_disk(self, path, source, layout, items):
        number = disk_number(path)
        info = disk_info(number)
        if info["style"] == "RAW":
            return None, tr("it has no partition table")
        if info["style"] != "MBR":
            return None, tr("it uses a {table} partition table, which can't boot on BIOS computers",
                            table=info["style"].upper())
        if info["sector"] != 512:
            return None, tr("only drives with 512-byte sectors can boot on BIOS computers")
        parts = info["parts"]
        if not parts:
            return None, tr("it has no partitions")
        first = parts[0]
        core_sectors = (os.path.getsize(os.path.join(source, "boot/grub/core.img")) + 511) // 512
        if first["type"] == "Logical":
            return None, tr("the first partition is a logical partition")
        if first["offset"] // 512 <= core_sectors:
            return None, tr("the first partition starts too early to fit the BIOS bootloader")
        if first["fs"] != "FAT32":
            return None, tr("the first partition isn't FAT32, which UEFI computers need")
        data = first
        for p in parts[1:]:
            if p["mbr"] == LINUX_MBR_TYPE:
                return None, tr("{dev} has a Linux file system, which Windows can't write", dev=part_name(p))
            if p["fs"] in WINDOWS_FS:
                data = p
                break
        found = []
        for part, names, needed in space_checks(first, data, items):
            if part["free"] is None or not part["volume"]:
                return None, tr("{dev} can't be mounted", dev=part_name(part))
            if part["free"] < needed:
                return None, tr("{dev} has {free} free, {needed} needed", dev=part_name(part),
                                free=GLib.format_size(part["free"]), needed=GLib.format_size(needed))
            found += [n for n in names if os.path.lexists(part["volume"] + n.replace("/", "\\"))]
        old, foreign = old_file_flags(found)
        return make_plan(first, data, old=old, foreign=foreign), None

    def describe_disk(self, path):
        try:
            parts = disk_info(disk_number(path))["parts"]
        except InstallError as e:
            return [tr("the drive couldn't be checked ({error})", error=e)]
        return [" ".join(filter(None, (part_name(p), GLib.format_size(int(p["size"])), p.get("fs"), p.get("label"))))
                for p in parts]

    mount_iso = IsoMount

    def find_iso_file(self, path):
        letter = drive_letter(path)
        if not letter:
            return None
        try:
            return powershell(ISO_OF_LETTER, letter=letter) or None
        except InstallError:
            return None

    open_file = staticmethod(os.startfile)

    def mount(self, number, partition, name):
        folder = tempfile.mkdtemp(prefix="porteux-install-") + "\\"
        try:
            root = powershell(MOUNT_PARTITION, self.log, number=number, partitionNumber=partition, folder=folder)
        except InstallError:
            os.rmdir(folder)
            raise InstallError(tr("Couldn't mount {dev} with write access.", dev=name))
        if root == folder:
            self.mounts.append((number, partition, folder))
        else:
            os.rmdir(folder)
        return root

    def unmount_all(self, check):
        while self.mounts:
            number, partition, folder = self.mounts.pop()
            try:
                powershell(UNMOUNT_PARTITION, self.log, number=number, partitionNumber=partition, folder=folder)
            except InstallError:
                if check:
                    raise
                continue
            with contextlib.suppress(OSError):
                os.rmdir(folder)

    def format_disk(self, disk, fs):
        number = disk["number"]
        data_fs, mbr_type, label = FORMATS[fs["id"]]
        self.status(0.02, tr("Creating partitions"))
        powershell(FORMAT_DISK, self.log, number=number, offset=BOOT_START_SECTOR * 512, bootSize=BOOT_SIZE_MIB * MIB,
                   dataType=mbr_type, linuxType=LINUX_MBR_TYPE, bootLabel=BOOT_LABEL, dataFs=data_fs, dataLabel=label)
        parts = disk_info(number, self.log)["parts"]
        if len(parts) != 2 or parts[0]["offset"] != BOOT_START_SECTOR * 512 or parts[0]["size"] != BOOT_SIZE_MIB * MIB:
            raise InstallError(tr("The new partitions didn't show up. Unplug and plug the drive, then try again."))
        boot, data = parts
        return make_plan(boot, dict(data, fs=data_fs))

    def create_ext4(self, number, partition, start, end):
        stage = tempfile.mkdtemp(prefix="porteux-ext4-")
        try:
            for kind, dest, rel, _ in self.items:
                if dest != 1 or rel.count(os.sep) > 1:
                    continue
                src, dst = os.path.join(self.source, rel), os.path.join(stage, rel)
                if rel.count(os.sep) == 0:
                    os.mkdir(dst)
                elif kind == "dir":
                    _winapi.CreateJunction(src, dst)
                else:
                    shutil.copyfile(src, dst)
            data_uuid = str(uuid.uuid4())
            args = [MKE2FS, "-F", "-q", "-t", "ext4", "-L", DATA_LABEL, "-U", data_uuid, "-d", stage,
                    partition_device(number, partition)]
            self.log("$ " + subprocess.list2cmdline(args))
            total = copy_sizes(self.items)[1] or 1
            proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=self.log_file, stderr=subprocess.STDOUT,
                                    **self.process_options())
            counters = IoCounters()
            while proc.poll() is None:
                time.sleep(0.5)
                ctypes.windll.kernel32.GetProcessIoCounters(ctypes.c_void_p(int(proc._handle)), ctypes.byref(counters))
                self.copy_progress(start, end, min(counters.read_bytes, total), total)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        if proc.returncode:
            raise InstallError(tr("'{cmd}' failed with exit code {code}.", cmd="mke2fs", code=proc.returncode))
        return data_uuid

    def write_boot_code(self, number, boot_offset):
        with open(disk_device(number), "r+b", buffering=0) as dev:
            mbr, core = grub_boot_code(self.source, dev.read(512))
            mbr = bytearray(mbr)
            entries = range(446, 510, 16)
            starts = [int.from_bytes(mbr[e + 8:e + 12], "little") for e in entries]
            if boot_offset // 512 in starts:
                for e, start in zip(entries, starts):
                    mbr[e] = 0x80 if start == boot_offset // 512 else 0
            dev.seek(512)
            dev.write(core + b"\0" * (-len(core) % 512))
            dev.seek(0)
            dev.write(bytes(mbr))
            os.fsync(dev.fileno())
        powershell(UPDATE_DISK, self.log, number=number)

    def install(self, disk, fs, plan):
        number = disk["number"]
        with contextlib.suppress(InstallError):
            powershell(LOG_DISK, self.log, number=number)
        if fs:
            plan = self.format_disk(disk, fs)
        ext4 = fs is not None and fs["id"] == "ext4"
        if ext4:
            data_uuid = self.create_ext4(number, plan["data_number"], 0.08, 0.86)
        else:
            data_uuid = volume_uuid(number, plan["data_offset"], plan["data_type"])
        self.log(f"UUID of {plan['data']}: {data_uuid}")

        boot_mnt = self.mount(number, plan["number"], plan["boot"])
        data_mnt = boot_mnt if ext4 or plan["data_number"] == plan["number"] else \
            self.mount(number, plan["data_number"], plan["data"])
        self.move_old_files(boot_mnt, data_mnt)

        self.copy_files([boot_mnt, None if ext4 else data_mnt], 0.86 if ext4 else 0.08, 0.9)

        self.status(0.92, tr("Saving the PorteuX partition ID in the initrd"))
        self.update_initrd(os.path.join(boot_mnt, self.layout["boot_dir"], "initrd.zst"), data_uuid)

        self.status(0.96, tr("Writing remaining data to the drive"))
        powershell(FLUSH_DISK, self.log, number=number)
        self.unmount_all(check=True)

        self.status(0.98, tr("Installing the BIOS bootloader"))
        self.write_boot_code(number, plan["boot_offset"])


def main():
    set_language([ui_language()] + environment_languages())
    window = WindowsInstaller(sys.argv[1] if len(sys.argv) > 1 else None)
    window.show_all()
    Gtk.main()
