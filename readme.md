# Sunshine Virtual Display

This tool creates virtual displays that match the client's resolution and refresh rate when streaming via Sunshine.
It runs as a persistent daemon and automatically manages display connections by overriding EDID information and toggling display status.

> ⚠️ Enable SSH before using this tool. If your display gets stuck, you can recover by running `sudo systemctl stop sunshineVD` or sending `--disconnect` to the socket.

## Upgrading from v1

v2 replaces the shell script with a persistent daemon. Three things to do when upgrading:

**1. Update your Sunshine commands.** The old `virt_display.sh --connect ...` commands no longer exist. The installer adds the socket-based commands automatically. If you configured Sunshine manually, replace them with the commands in the [Configure Sunshine](#configure-sunshine) section below.

**2. Remove the old sudoers entry.** v1 required a `NOPASSWD` rule for `python3 main.py`. It is no longer needed — delete it:

```bash
sudo visudo
# Remove the line that contains sunshine_virt_display/main.py
```

**3. Install and start the daemon.** v2 requires the `sunshineVD` service to be running or Sunshine's commands will silently do nothing:

```bash
sudo ./install.sh
```

## Requirements

- Python 3
- `jeepney` Python package (required by `install.sh`)
- debugfs mounted at `/sys/kernel/debug/`
- systemd

## Installation

Clone the repo:

```bash
git clone https://github.com/ARLBR10/sunshine_virt_display
cd sunshine_virt_display
```

Run the install script as root:

```bash
sudo ./install.sh
```

This will:
1. Check that `jeepney` is installed
2. Copy the project to `/opt/sunshine-vd/`
3. Install and enable the `sunshineVD` systemd service

The daemon starts automatically at boot and restarts if it crashes. To check it is running:

```bash
systemctl status sunshineVD
journalctl -u sunshineVD -f
```

### Updating

Pull the latest changes and re-run the install script. If you configure display behavior under **Applications**, skip global Sunshine setup:

```bash
git pull
sudo ./install.sh --no-sunshine-config
```

### Uninstall

```bash
sudo ./uninstall.sh
```

This stops and removes the service and `/opt/sunshine-vd`, and removes the Do/Undo command from the Sunshine config. Add `--keep-sunshine-config` to leave the Sunshine config unchanged.

## Configure Sunshine

The daemon listens on `/tmp/sunshineVD.sock`. Sunshine talks to it by writing comma-separated arguments to that socket.

### Per application

In the Sunshine web UI, open **Applications**, edit the app, and add a pair under **Command Preparations**. Use `sudo ./install.sh --no-sunshine-config` for this setup. If you previously configured this project's commands in **Configuration → General**, remove that global Do/Undo pair so the same launch doesn't create the display twice. Leave any unrelated pairs in place.

**Do Command — keep physical monitors on (default):**

```bash
sh -c "echo --connect,--width,${SUNSHINE_CLIENT_WIDTH},--height,${SUNSHINE_CLIENT_HEIGHT},--refresh-rate,${SUNSHINE_CLIENT_FPS} | socat - UNIX-CONNECT:/tmp/sunshineVD.sock"
```

**Do Command — turn physical monitors off during this app:**

```bash
sh -c "echo --connect,--disable-physical-monitors,--width,${SUNSHINE_CLIENT_WIDTH},--height,${SUNSHINE_CLIENT_HEIGHT},--refresh-rate,${SUNSHINE_CLIENT_FPS} | socat - UNIX-CONNECT:/tmp/sunshineVD.sock"
```

**Undo Command — remove the virtual display and restore any monitors that were turned off:**

```bash
sh -c "echo --disconnect | socat - UNIX-CONNECT:/tmp/sunshineVD.sock"
```

You can use `nc -U /tmp/sunshineVD.sock` in place of `socat - UNIX-CONNECT:/tmp/sunshineVD.sock` if your version of netcat supports Unix sockets.

Sunshine runs Undo when the **application ends**. Moonlight's **Disconnect** leaves the application running so you can resume it. Use **Quit App** in Moonlight to trigger Undo. To send the cleanup command directly from the host, run `printf '%s\n' --disconnect | socat - UNIX-CONNECT:/tmp/sunshineVD.sock`. Check `journalctl -u sunshineVD -n 50` if cleanup fails.

### Global setup

The installer adds the commands to `global_prep_cmd` in your Sunshine config automatically. It prefers `socat`; it uses `nc` only when `nc -U` is supported. It writes a backup to `sunshine.conf.bak` and leaves the file unchanged when it cannot parse the existing `global_prep_cmd` entry.

- `sudo ./install.sh --no-sunshine-config` skips the automatic setup.
- `sudo ./install.sh --sunshine-config /path/to/sunshine.conf` uses a custom config file.

For manual global setup, use the same commands in Sunshine's **Configuration → General** tab. Flatpak Sunshine is not supported because `nc` and `socat` are not available inside the sandbox.

### Hyprland

With `--disable-physical-monitors` on Hyprland (NVIDIA, AMD or Intel), the daemon uses Hyprland monitor commands to hide physical displays and restore their original configuration.

The restore state is built from `hyprctl -j monitors`, preserving the live mode, position, scale, bit depth (8-bit/10-bit), and active VRR state reported by Hyprland.

### KDE Plasma (KWin)

With `--disable-physical-monitors` on KDE Plasma (Wayland), the daemon does the same through `kscreen-doctor`: physical outputs are disabled via KWin while the virtual display is active and re-enabled with their saved mode, position, scale, rotation and primary/priority on disconnect. `kscreen-doctor` ships with Plasma (`libkscreen`); if it is missing, the daemon falls back to direct DRM CRTC handling.

With physical monitors set to turn off, the daemon asks KDE to enable the virtual output and disable the physical ones in a single display change. When physical monitors stay on, the daemon sends a hotplug event and lets KDE activate the new output; if KDE leaves it disabled, the daemon asks KDE to enable just that output. In either case, if KDE rejects the requested mode during that explicit activation, the daemon tries 1920×1080 at 60 Hz.

Outputs that you disabled in KDE stay disabled. For example, with the internal panel turned off in an "external monitor only" profile, the daemon uses the external monitor and leaves the panel off.

While a stream is active, the daemon also:

- Restarts `maliit-keyboard` / `plasma-keyboard` after connect, after disconnect and after a real monitor hotplug. Those keyboards size themselves to the output they start on, so a restart makes them fit the new layout. Remove any `killall maliit-keyboard` Do/Undo command from Sunshine: the daemon does this itself now, and `killall` fails when the keyboard is not running.
- Disconnects the virtual display when KWin exits, for example on logout. The next login then starts on the physical monitor instead a phantom output.
- Skips a monitor that was unplugged during the stream, instead of failing the disconnect and leaving the virtual display switched on.

The daemon only restarts a keyboard that KWin itself started, and it limits restarts so KWin does not stop restarting the keyboard.

#### AMDGPU: virtual display connects and immediately disconnects

If KDE briefly detects the virtual display and then removes it, check for the AMDGPU [RA24 modeset bug](https://gitlab.freedesktop.org/drm/amd/-/work_items/5339):

```bash
journalctl -k -b -g 'Unsupported screen format RA24'
```

If that error appears when you launch the stream, create `~/.config/systemd/user/plasma-kwin_wayland.service.d/90-amdgpu-ra24.conf` (create the directory if needed) with the following contents:

```ini
[Service]
Environment=KWIN_FORCE_SW_CURSOR=1
```

Run `systemctl --user daemon-reload`, save your work, then **log out of Plasma and log back in** so KWin starts with the workaround. Restarting Sunshine alone won't apply it.

This workaround was verified with both per-application options. With `--disable-physical-monitors`, the virtual display takes over during the stream and the physical display returns when you quit the app. With physical monitors left on, KDE may mirror the two displays. While the virtual display is connected, open **System Settings → Display Configuration** and turn off mirroring for it if you want an extended desktop. In both cases, quitting the app removed the virtual display and restored the previous layout.

### Multi-GPU systems

On systems with both an integrated GPU (iGPU) and a discrete GPU (dGPU), the daemon automatically selects the card with the most connected displays. Override with the `-d` flag if it picks the wrong one:

```bash
sh -c "echo --connect,-d,card2,--width,${SUNSHINE_CLIENT_WIDTH},--height,${SUNSHINE_CLIENT_HEIGHT},--refresh-rate,${SUNSHINE_CLIENT_FPS} | nc -U /tmp/sunshineVD.sock"
```

To find the right card name, run the debug script and look at section 2 ("KMS connector/encoder/CRTC state") — each GPU is listed as `/dev/dri/cardN`.

## Development

Use `make` to manage a dev-mode service that runs the daemon straight from the repo directory, so code changes take effect immediately on restart.

**One-time setup:**

```bash
make dev-install
```

**Daily workflow:**

```bash
make dev-start       # start the daemon
make dev-logs        # follow journalctl output  (Ctrl-C to stop)
make dev-status      # check if it's running

# after editing code:
make dev-restart

make dev-stop        # stop the daemon
make dev-uninstall   # remove the dev service entirely
```

The dev service uses `Restart=no` so crashes surface immediately rather than being silently swallowed by an auto-restart loop.

## How It Works

### On Connect

1. Daemon receives `--connect` with width, height, and refresh rate
2. Generates a custom EDID matching the client's display parameters
3. Finds the first available empty display slot (prefers DisplayPort, falls back to HDMI)
4. Overrides EDID for that slot via debugfs
5. Leaves physical displays enabled by default; with `--disable-physical-monitors`, disables the physical displays on the selected GPU
   - On Hyprland and KDE Plasma, uses compositor-safe monitor commands (`hyprctl` / `kscreen-doctor`) instead of direct DRM CRTC stealing
6. Enables the virtual display
7. Waits for the compositor to assign a CRTC, or tries an unused one if it doesn't
   - On KDE Plasma, and on Hyprland with `--disable-physical-monitors`, it uses the compositor instead of forcing a direct DRM CRTC assignment

### On Disconnect

1. Daemon receives `--disconnect`
2. Restores physical displays if they were turned off
   - On Hyprland and KDE Plasma, restores the saved monitor configuration through the compositor
3. Turns off the virtual display, resets its EDID override and notifies the compositor

### On Sunshine Crash or Stop

The daemon watches `sunshine.service` via the systemd DBus interface. When Sunshine's `ActiveState` becomes `inactive` or `failed`, the daemon automatically disconnects the virtual display so physical monitors are restored without manual intervention.

### On System Sleep / Wake

The daemon holds a systemd sleep inhibitor lock so it can clean up before the system suspends. On sleep it disconnects the virtual display; on wake it reconnects automatically if a session was active.

### On Shutdown

Both `PrepareForShutdown` (via DBus) and SIGTERM trigger a graceful disconnect before the process exits, so physical displays are restored even if Sunshine didn't send an undo command.

## Known Issues

- Everything appears small when a device with a Retina display connects
- Disconnecting is sometimes slow (~15 s) but resolves on its own
- On MacBooks with notches, the notch area cuts into content
- Very high resolutions and refresh rates may not work due to EDID 1.4 pixel-clock limits
- HDR causes the display to freeze and is disabled by default
- Stuttering on some displays: Enable V-Sync and frame pacing in Moonlight.


## Tested On

- Bazzite
- CachyOS
- NixOS
