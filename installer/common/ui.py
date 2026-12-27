import contextlib
import hashlib
import os
import platform
import subprocess
import tempfile
import threading
import time

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, GLib, Gtk, Pango

from common.core import (APP_DIR, BOOT_SIZE_MIB, FILESYSTEMS, GRUB, MIB, OLD_BOOT_PATHS, OLD_DATA_PATHS, OLD_FILES,
                         SYSLINUX, InstallError, check_source, copy_sizes, downloaded_iso, fetch_spins, hash_file,
                         initrd_with_uuid, iso_path, open_url, plan_copy, tr)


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


class Installer(Gtk.Window):
    layouts = (GRUB, SYSLINUX)
    log_dir = None
    zstd_path = "zstd"

    def __init__(self, initial_source):
        super().__init__(title=tr("PorteuX Installer"))
        folder = os.path.dirname(os.path.abspath(__file__))
        icon = next((p for p in (os.path.join(folder, n) for n in ("icon.png", "icon.svg")) if os.path.isfile(p)), None)
        if icon:
            with contextlib.suppress(GLib.Error):
                Gtk.Window.set_default_icon_from_file(icon)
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
        refresh_button.connect("clicked", lambda *_: self.refresh_disks(rescan=True))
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
            tool = self.fs_missing_tool(fs)
            title = f"{fs['title']} {tr('(recommended)')}" if fs.get("recommended") else fs["title"]
            if tool:
                title = tr("{title} (needs {tool})", title=title, tool=tool)
            button = Gtk.RadioButton.new_with_label_from_widget(group, title)
            group = group or button
            button.set_sensitive(tool is None)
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

        self.missing_tools = self.find_missing_tools()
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
            self.open_local(APP_DIR, self.find_iso_file(APP_DIR) or APP_DIR)

    def set_source(self, path, display, on_valid=None):
        layout, missing = check_source(path)
        if missing:
            self.message(Gtk.MessageType.ERROR, tr("This is not a PorteuX ISO"),
                         tr("Missing:") + "\n" + "\n".join(missing))
            return False
        if layout not in self.layouts:
            self.message(Gtk.MessageType.ERROR, tr("This ISO is too old"), tr("This installer needs a newer PorteuX ISO."))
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
            iso = self.mount_iso(path)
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
        if not self.choose_as_user(folder):
            self.chosen(choose_iso(self, folder))

    def choose_as_user(self, folder):
        return False

    def fix_owner(self, path):
        pass

    def fs_problem(self, fs, disk):
        return None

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
            self.fix_owner(path)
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

    def refresh_disks(self, keep_selection=True, rescan=False):
        current = self.disk_combo.get_active_id() if keep_selection else None
        disks = self.available_disks(rescan)
        self.disks = {d["path"]: d for d in disks}
        with self.disk_combo.handler_block(self.disk_changed):
            self.disk_combo.remove_all()
            for d in disks:
                self.disk_combo.append(d["path"], f"{d['name']} {d['label']}")
            if current in self.disks:
                self.disk_combo.set_active_id(current)
            if not disks:
                self.disk_combo.append_text(tr("No drives available"))
                self.disk_combo.set_active(0)
        self.analyze()

    def safe_check_disk(self, *args):
        try:
            return self.check_disk(*args)
        except Exception as e:
            return None, tr("the drive couldn't be checked ({error})", error=e)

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
            threading.Thread(target=lambda: GLib.idle_add(self.analyzed, serial, *self.safe_check_disk(*args)),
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
        problem = self.fs_problem(self.selected_fs(), disk)
        if problem:
            self.message(Gtk.MessageType.ERROR, problem, "")
            return
        contents = self.describe_disk(disk["path"])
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
        fd, self.log_path = tempfile.mkstemp(prefix="porteux-installer-", suffix=".log", dir=self.log_dir)
        os.chmod(self.log_path, 0o644)
        self.log_file = os.fdopen(fd, "w", encoding="utf-8")
        self.log(f"system: {platform.platform()}")
        self.log(f"source: {self.source_display}")
        threading.Thread(target=self.worker, args=(disk, fs, self.analysis), daemon=True).start()

    def worker(self, disk, fs, plan):
        error = None
        try:
            self.install(disk, fs, plan)
            self.status(1.0, tr("Done"))
        except InstallError as e:
            error = str(e)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
        finally:
            try:
                self.unmount_all(check=False)
                if error:
                    self.log(f"ERROR: {error}")
            finally:
                GLib.idle_add(self.finished, error)

    def process_options(self):
        return {}

    def zstd(self, args, data=b""):
        self.log("$ zstd " + " ".join(args))
        r = subprocess.run([self.zstd_path, *args], input=data, capture_output=True, **self.process_options())
        if r.returncode:
            self.log(r.stderr.decode("utf-8", "replace"))
            raise InstallError(tr("'{cmd}' failed with exit code {code}.", cmd="zstd", code=r.returncode))
        return r.stdout

    def update_initrd(self, initrd, uuid):
        archive = initrd_with_uuid(self.zstd(["-dc", initrd]), uuid)
        packed = self.zstd(["-19", "-T0", "-q", "--check", "-c", "-"], archive)
        self.zstd(["-t", "-q", "-"], packed)
        with open(initrd + ".new", "wb") as f:
            f.write(packed)
            f.flush()
            os.fsync(f.fileno())
        os.replace(initrd + ".new", initrd)

    def on_destroy(self, _):
        self.close_iso()
        Gtk.main_quit()

    def log(self, text):
        self.log_file.write(text + "\n")
        self.log_file.flush()

    def status(self, fraction, text):
        self.show_progress(fraction, text)
        self.log(f"== {text}")

    def copy_progress(self, start, end, done, total):
        self.status(start + (end - start) * done / total,
                    tr("Copying files ({done} of {total})", done=GLib.format_size(done), total=GLib.format_size(total)))

    def copy_files(self, roots, start, end):
        items = [item for item in self.items if roots[item[1]]]
        total = sum(size for *_, size in items) or 1
        done = 0
        shown = 0
        for kind, dest, rel, _ in items:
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
                        self.copy_progress(start, end, done, total)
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
                self.open_file(self.log_path)
        else:
            os.remove(self.log_path)
            self.message(Gtk.MessageType.OTHER, tr("Installation succeeded."),
                         tr("Set your computer to boot from this drive."),
                         ("emblem-ok-symbolic", "object-select-symbolic", "dialog-information"))
        self.refresh_disks(keep_selection=False, rescan=True)
