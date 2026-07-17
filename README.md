# Audio Station

A native GTK4/libadwaita control panel for a Linux pro-audio setup built around
**wine-staging + yabridge + PipeWire**, with Ableton Live running under Wine.

![screenshot placeholder](docs/screenshot.png)

## Features

- **Dashboard** — live PipeWire sample rate, buffer size, xrun counter, and DSP
  load; force the buffer size (64–512 samples) on the fly; CPU governor and
  realtime-group health checks; quick-launch Ableton and the qpwgraph patchbay;
  rescue button for hung `yabridge-host` plugin processes.
- **Devices** — pick default output/input device and force the engine sample
  rate (44.1 k / 48 k / 96 k) without touching a terminal.
- **Plugins** — run a Windows plugin installer (`.exe`/`.msi`) into the Wine
  prefix and auto-sync yabridge; browse bridged VST2/VST3/CLAP plugins and raw
  plugin files in the prefix.
- **Projects** — recent Ableton `.als` projects across your music folders,
  one click to open in Ableton.
- **Yabridge** — status, watched plugin directories, add/remove.
- **Wine / Ableton** — install status, installer runner, `winecfg`, common
  winetricks components, kill-switch for the Wine server, and **prefix
  snapshots**: zstd-compressed backups of `~/.wine-ableton` you can roll back
  to before/after installing a sketchy plugin.

## Requirements

Arch packages:

```
gtk4 libadwaita python-gobject pipewire wireplumber
wine-staging winetricks yabridge yabridgectl qpwgraph zstd
```

## Install

```sh
ln -sf ~/developer/audio_station.py ~/.local/bin/audio-station
cp audio-station.desktop ~/.local/share/applications/
```

Then launch `audio-station` from a terminal or "Audio Station" from your app
launcher.

## Layout

- `audio_station.py` — the whole app (single file, no build step)
- `audio-station.desktop` — launcher entry

The Wine prefix lives at `~/.wine-ableton` (win64). Prefix snapshots are
stored in `~/.local/share/audio-station/snapshots/`.
