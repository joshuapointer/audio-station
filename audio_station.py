#!/usr/bin/env python3
"""Audio Station — manage yabridge, Windows VST plugins, Wine, and Ableton Live.

Companion GUI for a wine-staging + yabridge + PipeWire audio production setup.
"""

import datetime
import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

HOME = Path.home()
WINEPREFIX = HOME / ".wine-ableton"
WINE_ENV = {**os.environ, "WINEPREFIX": str(WINEPREFIX), "WINEARCH": "win64"}
SNAP_DIR = HOME / ".local" / "share" / "audio-station" / "snapshots"
LIBS_FILE = HOME / ".local" / "share" / "audio-station" / "libraries.json"

LIBRARY_TYPES = ["Samples", "MIDI", "Presets", "Kontakt", "Splice", "Other"]

# Wine drive letters available for mapping (A/B are floppies, C is prefix, Z is /)
DRIVE_LETTERS = list("DEFGHIJKLMNOPQRSTUVWXY")

BRIDGE_DIRS = {
    "VST2": HOME / ".vst" / "yabridge",
    "VST3": HOME / ".vst3" / "yabridge",
    "CLAP": HOME / ".clap" / "yabridge",
}

PROJECT_SEARCH_DIRS = [
    HOME / "Music",
    HOME / "Documents",
    HOME / "Projects",
    WINEPREFIX / "drive_c" / "users",
]

QUANTUM_PRESETS = [
    ("Auto (256 default)", 0),
    ("64 — ~1.3 ms", 64),
    ("128 — ~2.7 ms", 128),
    ("256 — ~5.3 ms", 256),
    ("512 — ~10.7 ms", 512),
]

RATE_PRESETS = [
    ("Auto (48000 default)", 0),
    ("44100 Hz", 44100),
    ("48000 Hz", 48000),
    ("96000 Hz", 96000),
]

WINETRICKS_VERBS = [
    ("dotnet48", ".NET Framework 4.8 (Ableton UI)"),
    ("gdiplus", "GDI+ (plugin UI rendering)"),
    ("d3dcompiler_47", "D3D compiler (plugin visuals)"),
    ("allfonts", "All fonts (fixes missing glyphs)"),
]


def run(cmd, env=None, timeout=30):
    """Run a command, return (ok, output)."""
    try:
        p = subprocess.run(
            cmd, capture_output=True, text=True, env=env, timeout=timeout
        )
        out = (p.stdout + p.stderr).strip()
        return p.returncode == 0, out
    except FileNotFoundError:
        return False, f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return False, "command timed out"


def find_ableton_exe():
    drive_c = WINEPREFIX / "drive_c"
    if not drive_c.exists():
        return None
    hits = [p for p in drive_c.rglob("Ableton Live*.exe")
            if "uninstall" not in p.name.lower()]
    return hits[0] if hits else None


def load_libraries():
    """Return list of library dicts: {name, path, type, drive}."""
    if not LIBS_FILE.exists():
        return []
    try:
        return json.loads(LIBS_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return []


def save_libraries(libs):
    LIBS_FILE.parent.mkdir(parents=True, exist_ok=True)
    LIBS_FILE.write_text(json.dumps(libs, indent=2))


def used_drive_letters():
    """Drive letters already mapped in the Wine prefix dosdevices."""
    dosdevices = WINEPREFIX / "dosdevices"
    if not dosdevices.exists():
        return set()
    return {p.name.upper().rstrip(":") for p in dosdevices.iterdir()
            if len(p.name) == 2 and p.name.endswith(":")}


def set_wine_drive(letter, target_path):
    """Symlink a drive letter in the Wine prefix to a Linux path."""
    dosdevices = WINEPREFIX / "dosdevices"
    dosdevices.mkdir(parents=True, exist_ok=True)
    link = dosdevices / f"{letter.lower()}:"
    link.unlink(missing_ok=True)
    link.symlink_to(target_path)


def remove_wine_drive(letter):
    link = WINEPREFIX / "dosdevices" / f"{letter.lower()}:"
    link.unlink(missing_ok=True)


def parse_wpctl_status(out):
    """Parse `wpctl status` into (sinks, sources): lists of (id, name, default)."""
    sinks, sources, section = [], [], None
    for line in out.splitlines():
        if "Sinks:" in line:
            section = "sink"
            continue
        if "Sources:" in line:
            section = "source"
            continue
        m = re.search(r"(\*)?\s*(\d+)\.\s+(.+?)(?:\s+\[vol:.*)?$", line)
        if section and m:
            entry = (int(m.group(2)), m.group(3).strip(), bool(m.group(1)))
            (sinks if section == "sink" else sources).append(entry)
        elif section and ("─" in line or not line.strip()):
            section = None
    return sinks, sources


class AudioStationWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Audio Station")
        self.set_default_size(940, 680)

        self.toaster = Adw.ToastOverlay()
        self.set_content(self.toaster)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.toaster.set_child(box)

        self.stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(
            stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE
        )
        header = Adw.HeaderBar(title_widget=switcher)
        box.append(header)
        box.append(self.stack)

        self.stack.add_titled_with_icon(
            self._build_dashboard(), "dashboard", "Dashboard",
            "utilities-system-monitor-symbolic",
        )
        self.stack.add_titled_with_icon(
            self._build_plugins(), "plugins", "Plugins",
            "application-x-addon-symbolic",
        )
        self.stack.add_titled_with_icon(
            self._build_projects(), "projects", "Projects",
            "folder-music-symbolic",
        )
        self.stack.add_titled_with_icon(
            self._build_libraries(), "libraries", "Libraries",
            "folder-documents-symbolic",
        )
        self.stack.add_titled_with_icon(
            self._build_yabridge(), "yabridge", "Yabridge",
            "emblem-shared-symbolic",
        )
        self.stack.add_titled_with_icon(
            self._build_wine(), "wine", "Wine / Ableton",
            "application-x-executable-symbolic",
        )

        self._polling = False
        self.refresh_all()
        GLib.timeout_add_seconds(2, self._poll_stats)

    # ---------- helpers ----------

    def toast(self, msg):
        self.toaster.add_toast(Adw.Toast(title=msg, timeout=4))

    def run_async(self, cmd, on_done, env=None, timeout=1800):
        """Run cmd in a worker thread; call on_done(ok, out) on the main loop."""

        def worker():
            ok, out = run(cmd, env=env, timeout=timeout)
            GLib.idle_add(on_done, ok, out)

        threading.Thread(target=worker, daemon=True).start()

    def confirm(self, heading, body, action_label, callback):
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("go", action_label)
        dialog.set_response_appearance("go", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")

        def on_response(_d, response):
            if response == "go":
                callback()

        dialog.connect("response", on_response)
        dialog.present(self)

    def _page(self):
        scroll = Gtk.ScrolledWindow(vexpand=True)
        clamp = Adw.Clamp(maximum_size=760, margin_top=18, margin_bottom=24)
        col = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=18,
            margin_start=12, margin_end=12,
        )
        clamp.set_child(col)
        scroll.set_child(clamp)
        return scroll, col

    def _group(self, col, title, description=None):
        g = Adw.PreferencesGroup(title=title)
        if description:
            g.set_description(description)
        col.append(g)
        return g

    def _replace_rows(self, group, old_rows, new_rows):
        for r in old_rows:
            group.remove(r)
        old_rows.clear()
        for r in new_rows:
            group.add(r)
            old_rows.append(r)

    # ---------- dashboard ----------

    def _build_dashboard(self):
        page, col = self._page()

        eng = self._group(col, "Audio Engine", "PipeWire status and latency")
        self.row_rate = Adw.ActionRow(title="Sample rate", subtitle="…")
        self.row_quantum = Adw.ActionRow(title="Buffer (quantum)", subtitle="…")
        self.row_xruns = Adw.ActionRow(title="Xruns", subtitle="…")
        self.row_dsp = Adw.ActionRow(title="DSP load", subtitle="…")
        for r in (self.row_rate, self.row_quantum, self.row_xruns, self.row_dsp):
            eng.add(r)

        qrow = Adw.ComboRow(
            title="Force buffer size",
            subtitle="Applies immediately via pw-metadata",
        )
        qmodel = Gtk.StringList()
        for label, _ in QUANTUM_PRESETS:
            qmodel.append(label)
        qrow.set_model(qmodel)
        qrow.connect("notify::selected", self._on_quantum_selected)
        self._quantum_ready = False
        eng.add(qrow)
        self.quantum_row = qrow

        dev = self._group(col, "Devices")
        self.sink_row = Adw.ComboRow(title="Output device")
        self.sink_row.connect("notify::selected", self._on_sink_selected)
        self.source_row = Adw.ComboRow(title="Input device")
        self.source_row.connect("notify::selected", self._on_source_selected)
        self._devices_ready = False
        self._sink_ids, self._source_ids = [], []
        dev.add(self.sink_row)
        dev.add(self.source_row)

        rrow = Adw.ComboRow(
            title="Force sample rate",
            subtitle="44.1 k for older projects, 48 k default",
        )
        rmodel = Gtk.StringList()
        for label, _ in RATE_PRESETS:
            rmodel.append(label)
        rrow.set_model(rmodel)
        rrow.connect("notify::selected", self._on_rate_selected)
        self._rate_ready = False
        dev.add(rrow)

        sysg = self._group(col, "System")
        self.row_gov = Adw.ActionRow(title="CPU governor", subtitle="…")
        self.row_groups = Adw.ActionRow(title="Realtime groups", subtitle="…")
        sysg.add(self.row_gov)
        sysg.add(self.row_groups)

        quick = self._group(col, "Quick Actions")
        launch = Adw.ActionRow(
            title="Launch Ableton Live",
            subtitle="Runs Ableton in the Wine prefix",
        )
        b = Gtk.Button(label="Launch", valign=Gtk.Align.CENTER)
        b.add_css_class("suggested-action")
        b.connect("clicked", self._on_launch_ableton)
        launch.add_suffix(b)
        quick.add(launch)

        rescue = Adw.ActionRow(
            title="Rescue stuck plugins",
            subtitle="Kill hung yabridge-host processes without touching "
                     "the rest of the session",
        )
        b = Gtk.Button(label="Rescue", valign=Gtk.Align.CENTER)
        b.add_css_class("destructive-action")
        b.connect("clicked", self._on_rescue_hosts)
        rescue.add_suffix(b)
        quick.add(rescue)

        patch = Adw.ActionRow(
            title="Patchbay", subtitle="Open qpwgraph to route audio"
        )
        b = Gtk.Button(label="Open", valign=Gtk.Align.CENTER)
        b.connect(
            "clicked",
            lambda *_: subprocess.Popen(["qpwgraph"], start_new_session=True),
        )
        patch.add_suffix(b)
        quick.add(patch)

        refresh = Adw.ActionRow(title="Refresh status")
        b = Gtk.Button(icon_name="view-refresh-symbolic", valign=Gtk.Align.CENTER)
        b.connect("clicked", lambda *_: self.refresh_all())
        refresh.add_suffix(b)
        quick.add(refresh)

        return page

    def _poll_stats(self):
        """Poll pw-top for cumulative xruns and worst-node DSP load."""
        if self._polling:
            return True
        self._polling = True

        def worker():
            ok, out = run(["pw-top", "-b", "-n", "2"], timeout=15)
            xruns, load = 0, 0.0
            if ok:
                lines = out.splitlines()
                headers = [
                    i for i, l in enumerate(lines)
                    if "ID" in l and "QUANT" in l and "ERR" in l
                ]
                data = lines[headers[-1] + 1:] if headers else []
                for l in data:
                    t = l.split()
                    if len(t) >= 9 and t[1].isdigit():
                        try:
                            xruns += int(t[8])
                        except ValueError:
                            pass
                        try:
                            load = max(load, float(t[7]))
                        except ValueError:
                            pass
            GLib.idle_add(self._update_stats, ok, xruns, load)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def _update_stats(self, ok, xruns, load):
        self._polling = False
        if not ok:
            self.row_xruns.set_subtitle("pw-top unavailable")
            self.row_dsp.set_subtitle("pw-top unavailable")
            return
        self.row_xruns.set_subtitle(
            f"{xruns} total" + ("" if xruns == 0 else " — buffer may be too small")
        )
        pct = load * 100
        warn = "" if pct < 70 else " — running hot"
        self.row_dsp.set_subtitle(f"{pct:.0f}% of quantum (worst node){warn}")

    def _on_quantum_selected(self, row, _pspec):
        if not self._quantum_ready:
            return
        _, value = QUANTUM_PRESETS[row.get_selected()]

        def done(ok, out):
            if ok:
                self.toast(
                    "Buffer size reset to default" if value == 0
                    else f"Buffer forced to {value} samples"
                )
                self.refresh_dashboard()
            else:
                self.toast(f"Failed: {out}")

        self.run_async(
            ["pw-metadata", "-n", "settings", "0", "clock.force-quantum",
             str(value)], done,
        )

    def _on_rate_selected(self, row, _pspec):
        if not self._rate_ready:
            return
        _, value = RATE_PRESETS[row.get_selected()]

        def done(ok, out):
            if ok:
                self.toast(
                    "Sample rate reset to default" if value == 0
                    else f"Sample rate forced to {value} Hz"
                )
                self.refresh_dashboard()
            else:
                self.toast(f"Failed: {out}")

        self.run_async(
            ["pw-metadata", "-n", "settings", "0", "clock.force-rate",
             str(value)], done,
        )

    def _on_sink_selected(self, row, _pspec):
        self._set_default_device(row, self._sink_ids, "output")

    def _on_source_selected(self, row, _pspec):
        self._set_default_device(row, self._source_ids, "input")

    def _set_default_device(self, row, ids, kind):
        if not self._devices_ready:
            return
        idx = row.get_selected()
        if idx < 0 or idx >= len(ids):
            return

        def done(ok, out):
            self.toast(f"Default {kind} changed" if ok else f"Failed: {out}")

        self.run_async(["wpctl", "set-default", str(ids[idx])], done)

    def _on_rescue_hosts(self, *_):
        def done(ok, out):
            self.toast(
                "Killed stuck yabridge hosts" if ok
                else "No yabridge-host processes running"
            )

        self.run_async(["pkill", "-f", "yabridge-host"], done)

    def _on_launch_ableton(self, *_):
        exe = find_ableton_exe()
        if exe is None:
            self.toast("Ableton not installed yet — use the Wine / Ableton tab")
            return
        subprocess.Popen(
            ["wine", str(exe)], env=WINE_ENV, start_new_session=True
        )
        self.toast("Launching Ableton Live…")

    def refresh_dashboard(self):
        def done(ok, out):
            forced_q = forced_r = None
            for line in out.splitlines():
                if "clock.force-quantum" in line and "value" in line:
                    v = line.split("value:'")[-1].split("'")[0]
                    if v not in ("0", ""):
                        forced_q = v
                if "clock.force-rate" in line and "value" in line:
                    v = line.split("value:'")[-1].split("'")[0]
                    if v not in ("0", ""):
                        forced_r = v
            rate, quantum = "48000", "256"
            ok2, out2 = run(["pw-cli", "info", "0"])
            if ok2:
                for line in out2.splitlines():
                    if "default.clock.rate" in line:
                        rate = line.split('"')[-2]
                    elif "default.clock.quantum " in line or \
                            'default.clock.quantum"' in line:
                        quantum = line.split('"')[-2]
            shown_r = forced_r or rate
            shown_q = forced_q or quantum
            self.row_rate.set_subtitle(
                f"{shown_r} Hz" + (" — forced" if forced_r else "")
            )
            try:
                ms = int(shown_q) / int(shown_r) * 1000
                sub = f"{shown_q} samples (~{ms:.1f} ms)"
            except (ValueError, ZeroDivisionError):
                sub = str(shown_q)
            if forced_q:
                sub += " — forced"
            self.row_quantum.set_subtitle(sub)
            self._quantum_ready = True
            self._rate_ready = True

        self.run_async(["pw-metadata", "-n", "settings", "0"], done)

        gov_path = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
        gov = gov_path.read_text().strip() if gov_path.exists() else "unknown"
        self.row_gov.set_subtitle(
            gov if gov == "performance" else f"{gov} — consider 'performance'"
        )

        ok, out = run(["id", "-nG"])
        groups = out.split() if ok else []
        have = [g for g in ("audio", "realtime") if g in groups]
        missing = [g for g in ("audio", "realtime") if g not in groups]
        sub = ", ".join(have) if have else "none"
        if missing:
            sub += f"  (missing: {', '.join(missing)} — log out/in?)"
        self.row_groups.set_subtitle(sub)

        self.refresh_devices()

    def refresh_devices(self):
        def done(ok, out):
            if not ok:
                return
            sinks, sources = parse_wpctl_status(out)
            self._devices_ready = False

            self._sink_ids = [i for i, _, _ in sinks]
            model = Gtk.StringList()
            sel = 0
            for n, (_, name, default) in enumerate(sinks):
                model.append(name)
                if default:
                    sel = n
            self.sink_row.set_model(model)
            if sinks:
                self.sink_row.set_selected(sel)

            self._source_ids = [i for i, _, _ in sources]
            model = Gtk.StringList()
            sel = 0
            for n, (_, name, default) in enumerate(sources):
                model.append(name)
                if default:
                    sel = n
            self.source_row.set_model(model)
            if sources:
                self.source_row.set_selected(sel)

            self._devices_ready = True

        self.run_async(["wpctl", "status"], done)

    # ---------- plugins ----------

    def _build_plugins(self):
        page, col = self._page()

        actions = self._group(col, "Plugin Actions")
        inst = Adw.ActionRow(
            title="Install Windows plugin…",
            subtitle="Pick a plugin installer .exe — runs it in the Wine "
                     "prefix, then syncs yabridge",
        )
        b = Gtk.Button(label="Choose .exe", valign=Gtk.Align.CENTER)
        b.add_css_class("suggested-action")
        b.connect("clicked", self._on_install_plugin)
        inst.add_suffix(b)
        actions.add(inst)

        sync = Adw.ActionRow(
            title="Sync yabridge",
            subtitle="Bridge newly installed Windows plugins "
                     "(yabridgectl sync --prune)",
        )
        self.sync_btn = Gtk.Button(label="Sync", valign=Gtk.Align.CENTER)
        self.sync_btn.connect("clicked", self._on_sync)
        sync.add_suffix(self.sync_btn)
        actions.add(sync)

        self.bridged_group = self._group(
            col, "Bridged Plugins",
            "Windows plugins available to Ableton and Linux DAWs via yabridge",
        )
        self._bridged_rows = []

        self.unbridged_group = self._group(
            col, "In Wine Prefix (raw)",
            "Windows plugin files found in the prefix",
        )
        self._unbridged_rows = []

        return page

    def refresh_plugins(self):
        found = []
        for fmt, d in BRIDGE_DIRS.items():
            if not d.exists():
                continue
            for p in sorted(d.iterdir()):
                found.append((p.stem, fmt))
        rows = []
        if not found:
            rows.append(Adw.ActionRow(
                title="No bridged plugins yet",
                subtitle="Install a Windows plugin, then Sync",
            ))
        for name, fmt in found:
            row = Adw.ActionRow(title=name)
            badge = Gtk.Label(label=fmt, valign=Gtk.Align.CENTER)
            badge.add_css_class("caption")
            badge.add_css_class("dim-label")
            row.add_suffix(badge)
            rows.append(row)
        self._replace_rows(self.bridged_group, self._bridged_rows, rows)

        raw = []
        pf = WINEPREFIX / "drive_c" / "Program Files"
        for sub, fmt in (
            ("VstPlugins", "VST2 .dll"),
            (os.path.join("Common Files", "VST3"), "VST3"),
            (os.path.join("Common Files", "CLAP"), "CLAP"),
        ):
            d = pf / sub
            if not d.exists():
                continue
            for p in sorted(d.rglob("*")):
                if p.suffix.lower() in (".dll", ".vst3", ".clap") and p.is_file():
                    raw.append((p.stem, fmt))
        rows = []
        if not raw:
            rows.append(Adw.ActionRow(title="No Windows plugin files in prefix"))
        for name, fmt in raw[:100]:
            rows.append(Adw.ActionRow(title=name, subtitle=fmt))
        self._replace_rows(self.unbridged_group, self._unbridged_rows, rows)

    def _on_sync(self, btn):
        btn.set_sensitive(False)
        btn.set_label("Syncing…")

        def done(ok, out):
            btn.set_sensitive(True)
            btn.set_label("Sync")
            last = out.splitlines()[-1] if out else ""
            self.toast(last if ok else f"Sync failed: {last}")
            self.refresh_plugins()

        self.run_async(["yabridgectl", "sync", "--prune"], done, timeout=600)

    def _on_install_plugin(self, *_):
        dialog = Gtk.FileDialog(title="Choose plugin installer")
        f = Gtk.FileFilter()
        f.set_name("Windows installers")
        f.add_pattern("*.exe")
        f.add_pattern("*.msi")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(f)
        dialog.set_filters(filters)
        dialog.open(self, None, self._plugin_chosen)

    def _plugin_chosen(self, dialog, result):
        try:
            gfile = dialog.open_finish(result)
        except GLib.Error:
            return
        path = gfile.get_path()
        self.toast(f"Running installer: {Path(path).name} — complete the "
                   "installer window, then it will auto-sync")
        cmd = (["msiexec", "/i", path] if path.lower().endswith(".msi")
               else ["wine", path])

        def done(ok, out):
            if not ok:
                self.toast("Installer exited with an error")
            self._on_sync(self.sync_btn)

        self.run_async(cmd, done, env=WINE_ENV, timeout=3600)

    # ---------- projects ----------

    def _build_projects(self):
        page, col = self._page()

        self.projects_group = self._group(
            col, "Recent Ableton Projects",
            "Newest first — searched in Music, Documents, Projects, and the "
            "Wine prefix (Ableton backup copies excluded)",
        )
        self._project_rows = []

        b = Gtk.Button(
            icon_name="view-refresh-symbolic", valign=Gtk.Align.CENTER
        )
        b.add_css_class("flat")
        b.connect("clicked", lambda *_: self.refresh_projects())
        self.projects_group.set_header_suffix(b)

        return page

    def refresh_projects(self):
        def worker():
            results = []
            for d in PROJECT_SEARCH_DIRS:
                if not d.exists():
                    continue
                try:
                    for p in d.rglob("*.als"):
                        if "Backup" in p.parts:
                            continue
                        try:
                            results.append((p.stat().st_mtime, p))
                        except OSError:
                            pass
                except OSError:
                    pass
            results.sort(reverse=True)
            GLib.idle_add(self._show_projects, results[:30])

        threading.Thread(target=worker, daemon=True).start()

    def _show_projects(self, results):
        rows = []
        if not results:
            rows.append(Adw.ActionRow(
                title="No projects found",
                subtitle="Save an Ableton Live set (.als) and refresh",
            ))
        for mtime, p in results:
            when = datetime.datetime.fromtimestamp(mtime).strftime(
                "%Y-%m-%d %H:%M"
            )
            row = Adw.ActionRow(title=p.stem, subtitle=f"{when} — {p.parent}")
            b = Gtk.Button(label="Open", valign=Gtk.Align.CENTER)
            b.add_css_class("suggested-action")
            b.connect("clicked", self._on_open_project, str(p))
            row.add_suffix(b)
            rows.append(row)
        self._replace_rows(self.projects_group, self._project_rows, rows)

    def _on_open_project(self, _btn, path):
        exe = find_ableton_exe()
        if exe is None:
            self.toast("Ableton not installed yet — use the Wine / Ableton tab")
            return

        def worker():
            ok, wpath = run(["winepath", "-w", path], env=WINE_ENV)
            args = [wpath] if ok and wpath else []
            subprocess.Popen(
                ["wine", str(exe)] + args, env=WINE_ENV, start_new_session=True
            )
            GLib.idle_add(self.toast, f"Opening {Path(path).name} in Ableton…")

        threading.Thread(target=worker, daemon=True).start()

    # ---------- libraries ----------

    def _build_libraries(self):
        page, col = self._page()

        self.libs_group = self._group(
            col, "Sample and MIDI Libraries",
            "Registered library folders — map a Wine drive so Windows plugins "
            "can find them without moving any files",
        )
        self._lib_rows = []

        addg = self._group(col, "Add Library")
        add_row = Adw.ActionRow(
            title="Register a library folder",
            subtitle="Choose a folder, name it, pick its type, and optionally "
                     "assign a Wine drive letter",
        )
        b = Gtk.Button(label="Add…", valign=Gtk.Align.CENTER)
        b.add_css_class("suggested-action")
        b.connect("clicked", self._on_add_library)
        add_row.add_suffix(b)
        addg.add(add_row)

        scan = Adw.ActionRow(
            title="Scan for libraries",
            subtitle="Auto-detect common library locations under ~/Music and "
                     "the Wine prefix",
        )
        b = Gtk.Button(label="Scan", valign=Gtk.Align.CENTER)
        b.connect("clicked", self._on_scan_libraries)
        scan.add_suffix(b)
        addg.add(scan)

        self.drives_group = self._group(
            col, "Wine Drive Mappings",
            "Drive letters mapped in the Wine prefix — plugins use these "
            "paths to find their libraries",
        )
        self._drive_rows = []

        return page

    def refresh_libraries(self):
        libs = load_libraries()

        def build_rows():
            rows = []
            if not libs:
                rows.append(Adw.ActionRow(
                    title="No libraries registered yet",
                    subtitle="Add a folder above to get started",
                ))
                return rows

            for i, lib in enumerate(libs):
                path = Path(lib["path"])
                exists = path.exists()
                drive = lib.get("drive", "")
                sub_parts = [lib.get("type", "Other")]
                if drive:
                    sub_parts.append(f"{drive}: → {lib['path']}")
                else:
                    sub_parts.append(lib["path"])
                if not exists:
                    sub_parts.append("⚠ path not found")

                row = Adw.ActionRow(
                    title=lib["name"],
                    subtitle=" · ".join(sub_parts),
                )

                # size label (async-filled)
                size_lbl = Gtk.Label(
                    label="…", valign=Gtk.Align.CENTER
                )
                size_lbl.add_css_class("dim-label")
                size_lbl.add_css_class("caption")
                row.add_suffix(size_lbl)

                if exists:
                    self._fill_size_async(size_lbl, lib["path"])
                else:
                    size_lbl.set_label("missing")

                # open in files
                open_btn = Gtk.Button(
                    icon_name="folder-open-symbolic",
                    valign=Gtk.Align.CENTER,
                    tooltip_text="Open in file manager",
                )
                open_btn.add_css_class("flat")
                open_btn.connect("clicked", self._on_open_lib_folder, lib["path"])
                row.add_suffix(open_btn)

                # drive-map toggle
                if drive:
                    map_btn = Gtk.Button(
                        label=f"{drive}:",
                        valign=Gtk.Align.CENTER,
                        tooltip_text="Remove Wine drive mapping",
                    )
                    map_btn.add_css_class("pill")
                    map_btn.connect("clicked", self._on_unmap_drive, i)
                else:
                    map_btn = Gtk.Button(
                        icon_name="network-wired-symbolic",
                        valign=Gtk.Align.CENTER,
                        tooltip_text="Map a Wine drive letter to this folder",
                    )
                    map_btn.add_css_class("flat")
                    map_btn.connect("clicked", self._on_map_drive, i)
                row.add_suffix(map_btn)

                # remove
                rm_btn = Gtk.Button(
                    icon_name="user-trash-symbolic",
                    valign=Gtk.Align.CENTER,
                    tooltip_text="Remove from registry (does not delete files)",
                )
                rm_btn.add_css_class("flat")
                rm_btn.connect("clicked", self._on_remove_library, i)
                row.add_suffix(rm_btn)

                rows.append(row)
            return rows

        self._replace_rows(self.libs_group, self._lib_rows, build_rows())
        self._refresh_drive_rows()

    def _refresh_drive_rows(self):
        dosdevices = WINEPREFIX / "dosdevices"
        rows = []
        if not dosdevices.exists():
            rows.append(Adw.ActionRow(
                title="Wine prefix not initialized",
            ))
        else:
            mappings = []
            for p in sorted(dosdevices.iterdir()):
                if len(p.name) == 2 and p.name.endswith(":"):
                    letter = p.name[0].upper()
                    target = str(p.resolve()) if p.is_symlink() else str(p)
                    mappings.append((letter, target))
            if not mappings:
                rows.append(Adw.ActionRow(title="No drive mappings yet"))
            for letter, target in mappings:
                row = Adw.ActionRow(title=f"{letter}:", subtitle=target)
                rows.append(row)
        self._replace_rows(self.drives_group, self._drive_rows, rows)

    def _fill_size_async(self, label, path):
        def worker():
            try:
                result = subprocess.run(
                    ["du", "-sh", "--apparent-size", path],
                    capture_output=True, text=True, timeout=30,
                )
                size = result.stdout.split()[0] if result.returncode == 0 else "?"
            except Exception:
                size = "?"
            GLib.idle_add(label.set_label, size)

        threading.Thread(target=worker, daemon=True).start()

    def _on_open_lib_folder(self, _btn, path):
        subprocess.Popen(["xdg-open", path], start_new_session=True)

    def _on_remove_library(self, _btn, index):
        libs = load_libraries()
        if index >= len(libs):
            return
        lib = libs[index]
        drive = lib.get("drive", "")

        def go():
            if drive:
                remove_wine_drive(drive)
            libs.pop(index)
            save_libraries(libs)
            self.refresh_libraries()
            self.toast(f"Removed {lib['name']}")

        self.confirm(
            f"Remove {lib['name']}?",
            "This removes the registration" + (
                f" and the {drive}: Wine drive mapping" if drive else ""
            ) + ". The files are not deleted.",
            "Remove", go,
        )

    def _on_map_drive(self, _btn, index):
        libs = load_libraries()
        if index >= len(libs):
            return
        lib = libs[index]
        taken = used_drive_letters()

        dialog = Adw.AlertDialog(
            heading=f"Map Wine drive for \"{lib['name']}\"",
            body=f"Choose a drive letter to point at:\n{lib['path']}\n\n"
                 "Plugins that store library paths as Windows drive letters "
                 "will use this to find the folder.",
        )
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=6,
            margin_top=8, margin_bottom=4,
        )
        combo = Gtk.DropDown()
        available = [d for d in DRIVE_LETTERS if d not in taken]
        if not available:
            dialog.set_body(dialog.get_body() + "\n\n⚠ No free drive letters.")
            dialog.add_response("cancel", "Cancel")
            dialog.present(self)
            return
        model = Gtk.StringList()
        for d in available:
            model.append(f"{d}:")
        combo.set_model(model)
        box.append(combo)
        dialog.set_extra_child(box)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("map", "Map Drive")
        dialog.set_response_appearance("map", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("map")

        def on_response(_d, response):
            if response != "map":
                return
            letter = available[combo.get_selected()]
            try:
                set_wine_drive(letter, lib["path"])
                libs[index]["drive"] = letter
                save_libraries(libs)
                self.toast(f"Mapped {letter}: → {lib['path']}")
            except OSError as e:
                self.toast(f"Failed: {e}")
            self.refresh_libraries()

        dialog.connect("response", on_response)
        dialog.present(self)

    def _on_unmap_drive(self, _btn, index):
        libs = load_libraries()
        if index >= len(libs):
            return
        lib = libs[index]
        drive = lib.get("drive", "")
        if not drive:
            return

        def go():
            remove_wine_drive(drive)
            libs[index]["drive"] = ""
            save_libraries(libs)
            self.toast(f"Removed {drive}: mapping")
            self.refresh_libraries()

        self.confirm(
            f"Remove {drive}: mapping?",
            f"Plugins that store {drive}: paths will no longer find "
            f"{lib['name']}.",
            "Remove", go,
        )

    def _on_add_library(self, *_):
        dialog = Gtk.FileDialog(title="Choose library folder")
        dialog.select_folder(self, None, self._library_folder_chosen)

    def _library_folder_chosen(self, dialog, result):
        try:
            gfile = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        path = gfile.get_path()
        self._show_add_library_dialog(path)

    def _show_add_library_dialog(self, path):
        name = Path(path).name

        dialog = Adw.AlertDialog(
            heading="Add Library",
            body=path,
        )

        grid = Gtk.Grid(
            row_spacing=8, column_spacing=12,
            margin_top=8, margin_bottom=4,
        )

        grid.attach(Gtk.Label(label="Name", xalign=0), 0, 0, 1, 1)
        name_entry = Gtk.Entry(text=name, hexpand=True)
        grid.attach(name_entry, 1, 0, 1, 1)

        grid.attach(Gtk.Label(label="Type", xalign=0), 0, 1, 1, 1)
        type_combo = Gtk.DropDown()
        tmodel = Gtk.StringList()
        for t in LIBRARY_TYPES:
            tmodel.append(t)
        type_combo.set_model(tmodel)
        grid.attach(type_combo, 1, 1, 1, 1)

        dialog.set_extra_child(grid)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("add", "Add")
        dialog.set_response_appearance("add", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("add")

        def on_response(_d, response):
            if response != "add":
                return
            lib = {
                "name": name_entry.get_text().strip() or name,
                "path": path,
                "type": LIBRARY_TYPES[type_combo.get_selected()],
                "drive": "",
            }
            libs = load_libraries()
            if any(l["path"] == path for l in libs):
                self.toast("That folder is already registered")
                return
            libs.append(lib)
            save_libraries(libs)
            self.refresh_libraries()
            self.toast(f"Added {lib['name']}")

        dialog.connect("response", on_response)
        dialog.present(self)

    def _on_scan_libraries(self, *_):
        """Auto-detect common library locations and offer to add new ones."""
        scan_roots = [
            HOME / "Music",
            HOME / "Samples",
            HOME / "Documents" / "Samples",
            WINEPREFIX / "drive_c" / "users" / os.environ.get("USER", ""),
        ]
        keywords = {
            "samples": "Samples",
            "sample": "Samples",
            "midi": "MIDI",
            "loops": "Samples",
            "kontakt": "Kontakt",
            "splice": "Splice",
            "presets": "Presets",
            "patches": "Presets",
        }

        def worker():
            found = []
            existing_paths = {l["path"] for l in load_libraries()}
            for root in scan_roots:
                if not root.exists():
                    continue
                try:
                    for d in root.iterdir():
                        if not d.is_dir() or str(d) in existing_paths:
                            continue
                        name_lower = d.name.lower()
                        lib_type = next(
                            (t for k, t in keywords.items() if k in name_lower),
                            None,
                        )
                        if lib_type:
                            found.append({
                                "name": d.name,
                                "path": str(d),
                                "type": lib_type,
                                "drive": "",
                            })
                except OSError:
                    pass
            GLib.idle_add(self._show_scan_results, found)

        threading.Thread(target=worker, daemon=True).start()
        self.toast("Scanning for libraries…")

    def _show_scan_results(self, found):
        if not found:
            self.toast("No new libraries found")
            return

        dialog = Adw.AlertDialog(
            heading=f"Found {len(found)} library folder(s)",
            body="Select which to add:",
        )

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                      margin_top=8, margin_bottom=4)
        checks = []
        for lib in found:
            cb = Gtk.CheckButton(
                label=f"{lib['name']} ({lib['type']}) — {lib['path']}",
                active=True,
            )
            cb.set_wrap_mode = True
            box.append(cb)
            checks.append((cb, lib))

        scroll = Gtk.ScrolledWindow(
            min_content_height=min(len(found) * 36, 240),
        )
        scroll.set_child(box)
        dialog.set_extra_child(scroll)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("add", "Add Selected")
        dialog.set_response_appearance("add", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("add")

        def on_response(_d, response):
            if response != "add":
                return
            libs = load_libraries()
            existing = {l["path"] for l in libs}
            added = 0
            for cb, lib in checks:
                if cb.get_active() and lib["path"] not in existing:
                    libs.append(lib)
                    added += 1
            save_libraries(libs)
            self.refresh_libraries()
            self.toast(f"Added {added} librar{'y' if added == 1 else 'ies'}")

        dialog.connect("response", on_response)
        dialog.present(self)

    # ---------- yabridge ----------

    def _build_yabridge(self):
        page, col = self._page()

        st = self._group(col, "Status")
        self.yab_status = Gtk.Label(
            xalign=0, wrap=True, selectable=True,
            margin_top=6, margin_bottom=6, margin_start=6, margin_end=6,
        )
        self.yab_status.add_css_class("monospace")
        st.add(Gtk.Frame(child=self.yab_status))

        self.dirs_group = self._group(
            col, "Managed Plugin Directories",
            "Directories yabridgectl watches for Windows plugins",
        )
        self._dir_rows = []

        addg = self._group(col, "Add Directory")
        addrow = Adw.ActionRow(
            title="Watch another directory",
            subtitle="e.g. a custom VST folder inside the Wine prefix",
        )
        b = Gtk.Button(label="Choose folder", valign=Gtk.Align.CENTER)
        b.connect("clicked", self._on_add_dir)
        addrow.add_suffix(b)
        addg.add(addrow)

        return page

    def refresh_yabridge(self):
        def st_done(ok, out):
            self.yab_status.set_label(out if ok else f"yabridgectl error:\n{out}")

        self.run_async(["yabridgectl", "status"], st_done)

        def ls_done(ok, out):
            dirs = [l.strip() for l in out.splitlines() if l.strip()] if ok else []
            rows = []
            if not dirs:
                rows.append(Adw.ActionRow(title="No directories registered"))
            for d in dirs:
                row = Adw.ActionRow(title=d)
                rm = Gtk.Button(
                    icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER
                )
                rm.add_css_class("flat")
                rm.connect("clicked", self._on_rm_dir, d)
                row.add_suffix(rm)
                rows.append(row)
            self._replace_rows(self.dirs_group, self._dir_rows, rows)

        self.run_async(["yabridgectl", "list"], ls_done)

    def _on_rm_dir(self, _btn, d):
        def done(ok, out):
            self.toast(f"Removed {d}" if ok else f"Failed: {out}")
            self.refresh_yabridge()

        self.run_async(["yabridgectl", "rm", d], done)

    def _on_add_dir(self, *_):
        dialog = Gtk.FileDialog(title="Choose plugin directory")
        dialog.select_folder(self, None, self._dir_chosen)

    def _dir_chosen(self, dialog, result):
        try:
            gfile = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        d = gfile.get_path()

        def done(ok, out):
            self.toast(f"Added {d}" if ok else f"Failed: {out}")
            self.refresh_yabridge()

        self.run_async(["yabridgectl", "add", d], done)

    # ---------- wine / ableton ----------

    def _build_wine(self):
        page, col = self._page()

        ab = self._group(col, "Ableton Live")
        self.ableton_row = Adw.ActionRow(title="Status", subtitle="…")
        ab.add(self.ableton_row)

        inst = Adw.ActionRow(
            title="Install Ableton Live…",
            subtitle="Pick the Ableton installer .exe",
        )
        b = Gtk.Button(label="Choose .exe", valign=Gtk.Align.CENTER)
        b.add_css_class("suggested-action")
        b.connect("clicked", self._on_install_ableton)
        inst.add_suffix(b)
        ab.add(inst)

        wg = self._group(col, "Wine Prefix", str(WINEPREFIX))
        cfg = Adw.ActionRow(title="Wine configuration", subtitle="winecfg")
        b = Gtk.Button(label="Open", valign=Gtk.Align.CENTER)
        b.connect(
            "clicked",
            lambda *_: subprocess.Popen(
                ["winecfg"], env=WINE_ENV, start_new_session=True
            ),
        )
        cfg.add_suffix(b)
        wg.add(cfg)

        kill = Adw.ActionRow(
            title="Kill Wine server",
            subtitle="Force-stop all Windows processes in the prefix",
        )
        b = Gtk.Button(label="Kill", valign=Gtk.Align.CENTER)
        b.add_css_class("destructive-action")
        b.connect("clicked", self._on_kill_wineserver)
        kill.add_suffix(b)
        wg.add(kill)

        snapg = self._group(
            col, "Prefix Snapshots",
            "Zstd-compressed backups of the whole Wine prefix — take one "
            "before installing anything sketchy",
        )
        take = Adw.ActionRow(
            title="Take snapshot now",
            subtitle="Can take a few minutes for a large prefix",
        )
        self.snap_btn = Gtk.Button(label="Snapshot", valign=Gtk.Align.CENTER)
        self.snap_btn.add_css_class("suggested-action")
        self.snap_btn.connect("clicked", self._on_snapshot)
        take.add_suffix(self.snap_btn)
        snapg.add(take)
        self.snap_group = snapg
        self._snap_rows = []

        tg = self._group(
            col, "Winetricks Components",
            "Windows runtime pieces some plugins and Ableton need",
        )
        for verb, desc in WINETRICKS_VERBS:
            row = Adw.ActionRow(title=verb, subtitle=desc)
            b = Gtk.Button(label="Install", valign=Gtk.Align.CENTER)
            b.connect("clicked", self._on_winetrick, verb)
            row.add_suffix(b)
            tg.add(row)

        return page

    def refresh_wine(self):
        exe = find_ableton_exe()
        if exe:
            self.ableton_row.set_subtitle(f"Installed — {exe.parent.name}")
        elif (WINEPREFIX / "drive_c").exists():
            self.ableton_row.set_subtitle("Prefix ready, Ableton not installed")
        else:
            self.ableton_row.set_subtitle("Wine prefix not initialized")

        self.refresh_snapshots()

    def refresh_snapshots(self):
        snaps = sorted(SNAP_DIR.glob("*.tar.zst"), reverse=True) \
            if SNAP_DIR.exists() else []
        rows = []
        if not snaps:
            rows.append(Adw.ActionRow(title="No snapshots yet"))
        for s in snaps:
            stat = s.stat()
            when = datetime.datetime.fromtimestamp(stat.st_mtime).strftime(
                "%Y-%m-%d %H:%M"
            )
            size = stat.st_size / 1024 ** 3
            row = Adw.ActionRow(title=s.stem, subtitle=f"{when} — {size:.2f} GiB")
            rb = Gtk.Button(label="Restore", valign=Gtk.Align.CENTER)
            rb.add_css_class("destructive-action")
            rb.connect("clicked", self._on_restore_snapshot, str(s))
            row.add_suffix(rb)
            db = Gtk.Button(
                icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER
            )
            db.add_css_class("flat")
            db.connect("clicked", self._on_delete_snapshot, str(s))
            row.add_suffix(db)
            rows.append(row)
        self._replace_rows(self.snap_group, self._snap_rows, rows)

    def _on_snapshot(self, btn):
        if not WINEPREFIX.exists():
            self.toast("No Wine prefix to snapshot")
            return
        SNAP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        target = SNAP_DIR / f"prefix-{stamp}.tar.zst"
        btn.set_sensitive(False)
        btn.set_label("Snapshotting…")
        self.toast("Taking snapshot — this can take a few minutes")

        def done(ok, out):
            btn.set_sensitive(True)
            btn.set_label("Snapshot")
            if ok:
                self.toast(f"Snapshot saved: {target.name}")
            else:
                target.unlink(missing_ok=True)
                self.toast(
                    f"Snapshot failed: {out.splitlines()[-1] if out else '?'}"
                )
            self.refresh_snapshots()

        self.run_async(
            ["tar", "--zstd", "-cf", str(target), "-C", str(HOME),
             WINEPREFIX.name], done, timeout=3600,
        )

    def _on_restore_snapshot(self, _btn, snap):
        name = Path(snap).name

        def go():
            self.toast("Restoring snapshot — Wine processes will be killed")

            def worker():
                run(["wineserver", "-k"], env=WINE_ENV, timeout=60)
                shutil.rmtree(WINEPREFIX, ignore_errors=True)
                ok, out = run(
                    ["tar", "--zstd", "-xf", snap, "-C", str(HOME)],
                    timeout=3600,
                )
                GLib.idle_add(self._restore_done, ok, out)

            threading.Thread(target=worker, daemon=True).start()

        self.confirm(
            "Restore snapshot?",
            f"This deletes the current Wine prefix and replaces it with "
            f"{name}. Anything installed since that snapshot will be lost.",
            "Restore", go,
        )

    def _restore_done(self, ok, out):
        self.toast("Prefix restored" if ok else f"Restore failed: {out}")
        self.refresh_wine()
        self.refresh_plugins()

    def _on_delete_snapshot(self, _btn, snap):
        name = Path(snap).name

        def go():
            Path(snap).unlink(missing_ok=True)
            self.toast(f"Deleted {name}")
            self.refresh_snapshots()

        self.confirm(
            "Delete snapshot?", f"{name} will be permanently deleted.",
            "Delete", go,
        )

    def _on_install_ableton(self, *_):
        dialog = Gtk.FileDialog(title="Choose Ableton installer")
        f = Gtk.FileFilter()
        f.set_name("Windows executables")
        f.add_pattern("*.exe")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(f)
        dialog.set_filters(filters)
        dialog.open(self, None, self._ableton_chosen)

    def _ableton_chosen(self, dialog, result):
        try:
            gfile = dialog.open_finish(result)
        except GLib.Error:
            return
        path = gfile.get_path()
        self.toast("Running Ableton installer — follow its window")

        def done(ok, out):
            self.refresh_wine()
            self.toast("Installer finished" if ok
                       else "Installer exited with an error")

        self.run_async(["wine", path], done, env=WINE_ENV, timeout=7200)

    def _on_kill_wineserver(self, *_):
        def done(ok, out):
            self.toast("Wine server stopped" if ok else f"Failed: {out}")

        self.run_async(["wineserver", "-k"], done, env=WINE_ENV)

    def _on_winetrick(self, btn, verb):
        btn.set_sensitive(False)
        btn.set_label("Installing…")
        self.toast(f"Installing {verb} — this can take a while")

        def done(ok, out):
            btn.set_sensitive(True)
            btn.set_label("Install")
            self.toast(f"{verb} installed" if ok
                       else f"{verb} failed — see terminal for details")

        self.run_async(
            ["winetricks", "--unattended", verb], done,
            env=WINE_ENV, timeout=3600,
        )

    # ---------- global ----------

    def refresh_all(self):
        self.refresh_dashboard()
        self.refresh_plugins()
        self.refresh_projects()
        self.refresh_libraries()
        self.refresh_yabridge()
        self.refresh_wine()


class AudioStation(Adw.Application):
    def __init__(self):
        super().__init__(application_id="dev.joshpointer.AudioStation")

    def do_activate(self):
        win = self.get_active_window()
        if not win:
            win = AudioStationWindow(self)
        win.present()


if __name__ == "__main__":
    AudioStation().run()
