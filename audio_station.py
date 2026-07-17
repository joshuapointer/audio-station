#!/usr/bin/env python3
"""Audio Station — manage yabridge, Windows VST plugins, Wine, and Ableton Live.

Companion GUI for a wine-staging + yabridge + PipeWire audio production setup.
"""

import os
import shlex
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

BRIDGE_DIRS = {
    "VST2": HOME / ".vst" / "yabridge",
    "VST3": HOME / ".vst3" / "yabridge",
    "CLAP": HOME / ".clap" / "yabridge",
}

QUANTUM_PRESETS = [
    ("Auto (256 default)", 0),
    ("64 — ~1.3 ms", 64),
    ("128 — ~2.7 ms", 128),
    ("256 — ~5.3 ms", 256),
    ("512 — ~10.7 ms", 512),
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


class AudioStationWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Audio Station")
        self.set_default_size(900, 640)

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
            self._build_yabridge(), "yabridge", "Yabridge",
            "emblem-shared-symbolic",
        )
        self.stack.add_titled_with_icon(
            self._build_wine(), "wine", "Wine / Ableton",
            "application-x-executable-symbolic",
        )

        self.refresh_all()

    # ---------- helpers ----------

    def toast(self, msg):
        self.toaster.add_toast(Adw.Toast(title=msg, timeout=4))

    def run_async(self, cmd, on_done, env=None, timeout=1800):
        """Run cmd in a worker thread; call on_done(ok, out) on the main loop."""

        def worker():
            ok, out = run(cmd, env=env, timeout=timeout)
            GLib.idle_add(on_done, ok, out)

        threading.Thread(target=worker, daemon=True).start()

    def _page(self):
        """Scrollable page with a clamped column of content."""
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

    # ---------- dashboard ----------

    def _build_dashboard(self):
        page, col = self._page()

        eng = self._group(col, "Audio Engine", "PipeWire status and latency")
        self.row_rate = Adw.ActionRow(title="Sample rate", subtitle="…")
        self.row_quantum = Adw.ActionRow(title="Buffer (quantum)", subtitle="…")
        eng.add(self.row_rate)
        eng.add(self.row_quantum)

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

        sysg = self._group(col, "System")
        self.row_gov = Adw.ActionRow(title="CPU governor", subtitle="…")
        self.row_groups = Adw.ActionRow(title="Realtime groups", subtitle="…")
        sysg.add(self.row_gov)
        sysg.add(self.row_groups)

        quick = self._group(col, "Quick Actions")
        launch = Adw.ActionRow(
            title="Launch Ableton Live",
            subtitle="Runs the ~/.local/bin/ableton launcher",
        )
        b = Gtk.Button(label="Launch", valign=Gtk.Align.CENTER)
        b.add_css_class("suggested-action")
        b.connect("clicked", self._on_launch_ableton)
        launch.add_suffix(b)
        quick.add(launch)

        patch = Adw.ActionRow(
            title="Patchbay", subtitle="Open qpwgraph to route audio"
        )
        b = Gtk.Button(label="Open", valign=Gtk.Align.CENTER)
        b.connect(
            "clicked",
            lambda *_: subprocess.Popen(
                ["qpwgraph"], start_new_session=True
            ),
        )
        patch.add_suffix(b)
        quick.add(patch)

        refresh = Adw.ActionRow(title="Refresh status")
        b = Gtk.Button(icon_name="view-refresh-symbolic", valign=Gtk.Align.CENTER)
        b.connect("clicked", lambda *_: self.refresh_all())
        refresh.add_suffix(b)
        quick.add(refresh)

        return page

    def _on_quantum_selected(self, row, _pspec):
        if not self._quantum_ready:
            return
        _, value = QUANTUM_PRESETS[row.get_selected()]
        cmd = ["pw-metadata", "-n", "settings", "0", "clock.force-quantum",
               str(value)]

        def done(ok, out):
            if ok:
                self.toast(
                    "Buffer size reset to default" if value == 0
                    else f"Buffer forced to {value} samples"
                )
                self.refresh_dashboard()
            else:
                self.toast(f"Failed: {out}")

        self.run_async(cmd, done)

    def _on_launch_ableton(self, *_):
        exe = None
        drive_c = WINEPREFIX / "drive_c"
        if drive_c.exists():
            hits = list(drive_c.rglob("Ableton Live*.exe"))
            exe = hits[0] if hits else None
        if exe is None:
            self.toast("Ableton not installed yet — use the Wine / Ableton tab")
            return
        subprocess.Popen(
            ["wine", str(exe)], env=WINE_ENV, start_new_session=True
        )
        self.toast("Launching Ableton Live…")

    def refresh_dashboard(self):
        def done(ok, out):
            rate, quantum, forced = "unknown", "unknown", None
            for line in out.splitlines():
                if "clock.rate" in line and "value" in line:
                    rate = line.split("value:'")[-1].split("'")[0]
                if "clock.force-quantum" in line and "value" in line:
                    v = line.split("value:'")[-1].split("'")[0]
                    if v not in ("0", ""):
                        forced = v
            self.row_rate.set_subtitle(f"{rate} Hz" if rate != "unknown" else rate)
            ok2, out2 = run(["pw-cli", "info", "0"])
            if ok2:
                for line in out2.splitlines():
                    if "default.clock.rate" in line:
                        rate = line.split('"')[-2]
                        self.row_rate.set_subtitle(f"{rate} Hz")
                    if "default.clock.quantum " in line or \
                       "default.clock.quantum\t" in line or \
                       'default.clock.quantum"' in line:
                        quantum = line.split('"')[-2]
            shown = forced or quantum
            try:
                ms = int(shown) / int(rate) * 1000
                sub = f"{shown} samples (~{ms:.1f} ms)"
            except (ValueError, ZeroDivisionError):
                sub = str(shown)
            if forced:
                sub += " — forced"
            self.row_quantum.set_subtitle(sub)
            self._quantum_ready = True

        self.run_async(["pw-metadata", "-n", "settings", "0"], done)

        gov_path = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
        gov = gov_path.read_text().strip() if gov_path.exists() else "unknown"
        self.row_gov.set_subtitle(gov)
        if gov != "performance":
            self.row_gov.set_subtitle(f"{gov} — consider 'performance'")

        ok, out = run(["id", "-nG"])
        groups = out.split() if ok else []
        have = [g for g in ("audio", "realtime") if g in groups]
        missing = [g for g in ("audio", "realtime") if g not in groups]
        sub = ", ".join(have) if have else "none"
        if missing:
            sub += f"  (missing: {', '.join(missing)} — log out/in?)"
        self.row_groups.set_subtitle(sub)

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
        for r in self._bridged_rows:
            self.bridged_group.remove(r)
        self._bridged_rows.clear()

        found = []
        for fmt, d in BRIDGE_DIRS.items():
            if not d.exists():
                continue
            for p in sorted(d.iterdir()):
                found.append((p.stem, fmt))
        if not found:
            row = Adw.ActionRow(
                title="No bridged plugins yet",
                subtitle="Install a Windows plugin, then Sync",
            )
            self.bridged_group.add(row)
            self._bridged_rows.append(row)
        for name, fmt in found:
            row = Adw.ActionRow(title=name)
            badge = Gtk.Label(label=fmt, valign=Gtk.Align.CENTER)
            badge.add_css_class("caption")
            badge.add_css_class("dim-label")
            row.add_suffix(badge)
            self.bridged_group.add(row)
            self._bridged_rows.append(row)

        for r in self._unbridged_rows:
            self.unbridged_group.remove(r)
        self._unbridged_rows.clear()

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
        if not raw:
            row = Adw.ActionRow(title="No Windows plugin files in prefix")
            self.unbridged_group.add(row)
            self._unbridged_rows.append(row)
        for name, fmt in raw[:100]:
            row = Adw.ActionRow(title=name, subtitle=fmt)
            self.unbridged_group.add(row)
            self._unbridged_rows.append(row)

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
        f.set_name("Windows executables")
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

    # ---------- yabridge ----------

    def _build_yabridge(self):
        page, col = self._page()

        st = self._group(col, "Status")
        self.yab_status = Gtk.Label(
            xalign=0, wrap=True, selectable=True,
            margin_top=6, margin_bottom=6, margin_start=6, margin_end=6,
        )
        self.yab_status.add_css_class("monospace")
        frame = Gtk.Frame(child=self.yab_status)
        st.add(frame)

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
            for r in self._dir_rows:
                self.dirs_group.remove(r)
            self._dir_rows.clear()
            dirs = [l.strip() for l in out.splitlines() if l.strip()] if ok else []
            if not dirs:
                row = Adw.ActionRow(title="No directories registered")
                self.dirs_group.add(row)
                self._dir_rows.append(row)
            for d in dirs:
                row = Adw.ActionRow(title=d)
                rm = Gtk.Button(
                    icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER
                )
                rm.add_css_class("flat")
                rm.connect("clicked", self._on_rm_dir, d)
                row.add_suffix(rm)
                self.dirs_group.add(row)
                self._dir_rows.append(row)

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

        tg = self._group(
            col, "Winetricks Components",
            "Windows runtime pieces some plugins and Ableton need",
        )
        self._trick_btns = {}
        for verb, desc in WINETRICKS_VERBS:
            row = Adw.ActionRow(title=verb, subtitle=desc)
            b = Gtk.Button(label="Install", valign=Gtk.Align.CENTER)
            b.connect("clicked", self._on_winetrick, verb)
            self._trick_btns[verb] = b
            row.add_suffix(b)
            tg.add(row)

        return page

    def refresh_wine(self):
        drive_c = WINEPREFIX / "drive_c"
        exe = None
        if drive_c.exists():
            hits = list(drive_c.rglob("Ableton Live*.exe"))
            exe = hits[0] if hits else None
        if exe:
            self.ableton_row.set_subtitle(f"Installed — {exe.parent.name}")
        elif drive_c.exists():
            self.ableton_row.set_subtitle("Prefix ready, Ableton not installed")
        else:
            self.ableton_row.set_subtitle("Wine prefix not initialized")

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
