"""
Connect and disconnect virtual displays by managing EDIDs and sysfs connector state.
"""

from __future__ import annotations

import json
import shlex
import time
from pathlib import Path

from src.drm import (
    find_empty_slot,
    force_crtc_assignment,
    get_card_name_from_device,
    get_connected_displays,
    get_drm_devices,
    notify_hotplug,
    release_crtc,
    run_command,
    wait_for_output_ready,
)
from src.drm.de import hyprland
from src.drm.de import kwin
from src.edid import create_edid, find_best_vic_resolution, get_pixel_clock_info

SCRIPT_DIR = Path(__file__).parent.parent.absolute()
DRM_SYSFS = Path("/sys/class/drm")


# Compositor backends that can hide/restore outputs without direct DRM
# CRTC manipulation.  Each module provides monitor_specs(), disable_outputs()
# and restore_outputs().
_SAFE_BACKENDS = {"hyprland": hyprland, "kwin": kwin}


def _select_safe_backend() -> str | None:
    """
    Prefer a compositor over direct DRM CRTC manipulation.

    Hyprland and KWin never adopt a CRTC that we set behind their back, so
    physical outputs stay dark after disconnect (issue #31).  This is
    independent of the GPU driver.  Keep the direct DRM path for other
    compositors.
    """
    if hyprland.available():
        return "hyprland"
    if kwin.available():
        return "kwin"
    return None


def _find_virtual_display_from_edid() -> tuple[str, str, Path] | None:
    """Recover a connected output matching this tool's generated EDID."""
    try:
        expected = (SCRIPT_DIR / "custom_edid.bin").read_bytes()
    except OSError:
        return None
    if not expected:
        return None

    for drm_device in get_drm_devices():
        card_name = get_card_name_from_device(drm_device)
        for port in get_connected_displays(card_name):
            try:
                if (DRM_SYSFS / f"{card_name}-{port}" / "edid").read_bytes() == expected:
                    return card_name, port, drm_device / port / "edid_override"
            except OSError:
                continue
    return None


def connect(
    width: int,
    height: int,
    refresh_rate: int,
    device: str | None = None,
    *,
    disable_physical_monitors: bool = False,
) -> bool:
    """
    Connect a virtual display:
    1. Generate custom EDID
    2. Find empty display slot
    3. Override EDID
    4. Turn off connected displays if requested
    5. Turn on virtual display
    6. Wait for output to be ready
    """
    print(f"Connecting virtual display: {width}x{height}@{refresh_rate}Hz")

    state_file = SCRIPT_DIR / "virt_display.state"
    if state_file.exists():
        print("  Existing virtual display session — disconnecting before connecting again")
        if not disconnect():
            return False

    # Step 1: Generate custom EDID
    print("Step 1: Generating custom EDID...")
    print(f"  Requested: {width}x{height} @ {refresh_rate}Hz")

    pixel_clock_mhz, max_mhz, will_break = get_pixel_clock_info(
        width, height, refresh_rate
    )
    print(f"  Pixel clock: {pixel_clock_mhz:.2f} MHz (max: {max_mhz:.2f} MHz)")

    if will_break:
        print(
            f"  ⚠️  WARNING: Pixel clock exceeds limit by {pixel_clock_mhz - max_mhz:.2f} MHz!"
        )
        print(f"  Finding best VIC standard resolution...")

        vic_result = find_best_vic_resolution(width, height, refresh_rate)
        if vic_result:
            vic_width, vic_height, vic_refresh, vic_code, vic_name = vic_result
            print(
                f"  → Falling back to VIC {vic_code}: {vic_width}x{vic_height} @ {vic_refresh}Hz ({vic_name})"
            )

            new_clock_mhz, _, _ = get_pixel_clock_info(
                vic_width, vic_height, vic_refresh
            )
            print(f"  → New pixel clock: {new_clock_mhz:.2f} MHz")

            width, height, refresh_rate = vic_width, vic_height, vic_refresh
        else:
            print(f"  ⚠️  No suitable VIC found, attempting custom resolution anyway...")
    else:
        print(f"  ✓ Pixel clock within limits")
        print(f"  ✓ Using custom resolution: {width}x{height} @ {refresh_rate}Hz")

    print(f"  ✓ Final resolution: {width}x{height} @ {refresh_rate}Hz")

    # Step 2: Find DRM devices and list connected displays
    print("\nStep 2: Scanning displays...")
    drm_devices = get_drm_devices()

    if not drm_devices:
        print("Error: No DRM devices found")
        return False

    if device:
        # User explicitly specified a card — find it or fail clearly.
        matched = [d for d in drm_devices if get_card_name_from_device(d) == device]
        if not matched:
            available = [get_card_name_from_device(d) for d in drm_devices]
            print(f"Error: device '{device}' not found. Available: {available}")
            return False
        drm_device = matched[0]
    else:
        # Pick the device that has the most connected displays — on multi-GPU
        # systems this ensures we land on the card with physical monitors rather
        # than an idle iGPU that happens to sort first by PCI address.
        best_device = drm_devices[0]
        best_count = -1
        for dev in drm_devices:
            c = get_card_name_from_device(dev)
            n = len(get_connected_displays(c))
            if n > best_count:
                best_count = n
                best_device = dev
        drm_device = best_device
    card_name = get_card_name_from_device(drm_device)
    print(f"  Using device: {drm_device.name} ({card_name})")

    connected_displays = get_connected_displays(card_name)
    print(
        f"  Connected displays: {connected_displays if connected_displays else 'None'}"
    )

    # Step 3: Find empty slot
    print("\nStep 3: Finding empty display slot...")
    empty_port, slot_device = find_empty_slot(drm_device, card_name)

    if not empty_port:
        print("Error: No empty display slots available")
        return False

    print(f"  ✓ Selected slot: {empty_port}")

    backend_name = _select_safe_backend()
    backend = _SAFE_BACKENDS[backend_name] if backend_name else None
    use_kwin = backend_name == "kwin"
    switch_with_kwin = disable_physical_monitors and use_kwin
    restore_specs: dict[str, dict[str, object]] = {}
    previous_displays = connected_displays if disable_physical_monitors else []
    hide_outputs: list[str] = []

    if backend is not None and previous_displays:
        restore_specs = backend.monitor_specs(previous_displays)
        missing_specs = sorted(set(previous_displays) - set(restore_specs))
        if missing_specs:
            print(f"  Error: Could not capture {backend_name} restore state for: {', '.join(missing_specs)}")
            print("  Refusing to hide physical outputs without a known-good restore plan")
            return False
        # Outputs that are connected but disabled in the compositor stay
        # disabled: the user turned them off on purpose.
        hide_outputs = [o for o, spec in restore_specs.items() if spec.get("enabled", True)]
        print(f"  Physical outputs will be hidden via {backend_name}, not by stealing DRM CRTCs")

    # Step 4: Override EDID.
    print(f"\nStep 4: Overriding EDID for {empty_port}...")
    edid_file = SCRIPT_DIR / "custom_edid.bin"
    _ = edid_file.write_bytes(create_edid(
        width=width,
        height=height,
        refresh_rate=refresh_rate,
        enable_hdr=True,
        display_name="Virtual Display",
        include_fallback_mode=use_kwin,
    ))
    edid_override_path = slot_device / empty_port / "edid_override"
    # Save cleanup and restore state before changing any outputs.
    kwin_pid = kwin.find_kwin_pid() if backend_name == "kwin" else None
    state_lines = [
        card_name,
        empty_port,
        ",".join(previous_displays),
        str(edid_override_path),
        json.dumps(restore_specs),
        backend_name or "",
        "" if kwin_pid is None else str(kwin_pid),
    ]
    _write_state_file(state_file, state_lines)

    result = run_command(f"cat {shlex.quote(str(edid_file))} > {shlex.quote(str(edid_override_path))}")
    if result.returncode != 0:
        print(f"  Error overriding EDID: {result.stderr}")
        state_file.unlink()
        return False

    if not disable_physical_monitors:
        print("\nStep 5: Leaving physical monitors enabled")
    elif backend is None:
        # Turn off all connected displays and explicitly release their CRTCs.
        # On AMD, echo off > status marks the connector disconnected in sysfs but
        # the compositor keeps the CRTC active.  Without an explicit CRTC release
        # the compositor continues rendering to the old displays, Sunshine sees
        # multiple monitors, and uses the wrong one.
        print("\nStep 5: Turning off connected displays...")
        for display in previous_displays:
            _ = release_crtc(card_name, display)
            status_path = f"/sys/class/drm/{card_name}-{display}/status"
            cmd = f"sh -c 'echo off > {status_path}'"
            result = run_command(cmd)
            if result.returncode != 0:
                print(f"  Error turning off {display}: {result.stderr}")
                _ = disconnect()
                return False
            print(f"  ✓ Turned off {display}")
        if previous_displays:
            _ = notify_hotplug(card_name)

    print(f"\nStep 6: Connecting virtual connector ({empty_port})...")
    status_path = f"/sys/class/drm/{card_name}-{empty_port}/status"
    cmd = f"sh -c 'echo on > {status_path}'"
    result = run_command(cmd)

    if result.returncode != 0:
        print(f"  Error turning on display: {result.stderr}")
        _ = disconnect()
        return False

    # Forcing the connector on does not notify the compositor. Send the
    # hotplug even when the physical monitors are staying on.
    _ = notify_hotplug(card_name)
    print(f"  ✓ Virtual connector detected by DRM on {empty_port}")

    print(f"\nStep 7: Waiting for output to be ready...")
    applied_mode = f"{width}x{height}@{refresh_rate}Hz"
    ready, mode = False, ""
    if not switch_with_kwin:
        ready, mode = wait_for_output_ready(card_name, empty_port, timeout=5.0)
    if use_kwin and not ready:
        kwin_mode = kwin.enable_virtual_output(empty_port, width, height, refresh_rate, hide_outputs)
        if kwin_mode is None:
            print("  ✗ KWin could not enable the virtual display")
            _ = disconnect()
            return False
        applied_mode = kwin_mode
        print(f"  KWin enabled {empty_port} at {applied_mode}")
        ready, mode = wait_for_output_ready(card_name, empty_port, timeout=5.0)

    if ready:
        print(f"  ✓ Output ready ({mode})")
    elif use_kwin or (disable_physical_monitors and backend is not None):
        print("  ✗ Timed out waiting for the compositor to enable the virtual output")
        _ = disconnect()
        return False
    else:
        print("  ⚠ Compositor did not assign CRTC — trying an unused CRTC...")
        if backend is not None:
            # The compositor may never have managed this CRTC, so release
            # it explicitly on disconnect, even after a daemon restart.
            _write_state_file(state_file, [*state_lines, "forced-crtc"])
        forced = force_crtc_assignment(card_name, empty_port)
        ready, mode = wait_for_output_ready(card_name, empty_port, timeout=5.0)
        if forced and ready:
            print(f"  ✓ Output ready ({mode})")
        else:
            print("  ✗ Could not enable the virtual output with a free CRTC")
            _ = disconnect()
            return False

    if backend_name == "hyprland" and hide_outputs:
        print(f"\nStep 8: Hiding physical outputs via {backend_name}...")
        if hyprland.disable_outputs(hide_outputs):
            print(f"  ✓ Hidden: {', '.join(hide_outputs)}")
        else:
            print("  ✗ Could not hide one or more physical outputs — cleaning up virtual display")
            _ = disconnect()
            return False

    if backend_name == "kwin":
        # Sunshine's virtual touchscreen/pen appear right after this; map them
        # to the virtual output instead of a physical one.
        _ = kwin.start_input_mapping(empty_port)
        # maliit keeps the physical monitor's size until it is restarted.
        _ = kwin.restart_virtual_keyboard_later(kwin_pid=kwin_pid)

    print(f"\n✓ Virtual display successfully connected!")
    print(f"  Port: {card_name}-{empty_port}")
    print(f"  Resolution: {applied_mode}")

    return True


def _output_connected(card_name: str, output: str) -> bool:
    try:
        return (DRM_SYSFS / f"{card_name}-{output}" / "status").read_text().strip() == "connected"
    except OSError:
        return False


def _read_state_lines() -> list[str] | None:
    try:
        return (SCRIPT_DIR / "virt_display.state").read_text().strip().split("\n")
    except OSError:
        return None


def _backend_from_state(lines: list[str]) -> str | None:
    if len(lines) > 5 and lines[5]:
        return lines[5]
    if len(lines) > 4 and lines[4] not in ("", "{}"):
        return "hyprland"  # state files from before the KWin backend
    return None


def _kwin_pid_from_state(lines: list[str]) -> int | None:
    if len(lines) > 6 and lines[6].isdigit():
        return int(lines[6])
    return None


def virtual_connector() -> str | None:
    """sysfs name (e.g. 'card1-DP-1') of the active virtual display, if any."""
    lines = _read_state_lines()
    return f"{lines[0]}-{lines[1]}" if lines and len(lines) > 1 and lines[0] and lines[1] else None


def physical_connectors() -> frozenset[str]:
    """Connected physical connectors across all cards, excluding the virtual display."""
    virtual = virtual_connector()
    connected: set[str] = set()
    for status in DRM_SYSFS.glob("card*-*/status"):
        name = status.parent.name
        if name == virtual or "Writeback" in name or "Virtual" in name:
            continue
        try:
            if status.read_text().strip() == "connected":
                connected.add(name)
        except OSError:
            continue
    return frozenset(connected)


def active_backend() -> str | None:
    """Compositor backend of the active virtual display session, if any."""
    lines = _read_state_lines()
    return _backend_from_state(lines) if lines else None


def kwin_session_pid() -> int | None:
    """PID of the compositor that created the active virtual display, if known."""
    lines = _read_state_lines()
    return _kwin_pid_from_state(lines) if lines else None


def _write_state_file(state_file: Path, lines: list[str]) -> None:
    """Write the state file atomically; the daemon reads it from other threads."""
    temporary = state_file.with_name(state_file.name + ".tmp")
    _ = temporary.write_text("\n".join(lines))
    _ = temporary.replace(state_file)


def disconnect() -> bool:
    """
    Disconnect virtual display:
    1. Restore physical displays that were turned off
    2. Turn off the virtual display, reset its EDID, and emit a hotplug event
    """
    print("Disconnecting virtual display...")

    state_file = SCRIPT_DIR / "virt_display.state"
    state_data = _read_state_lines()
    if state_data is None:
        recovered = _find_virtual_display_from_edid()
        if recovered is None:
            print("No state file or matching virtual display found")
            return True
        card_name, port, edid_override = recovered
        backend_name = _select_safe_backend()
        state_data = [card_name, port, "", str(edid_override), "{}", backend_name or ""]
        _write_state_file(state_file, state_data)
        print(f"  Recovered virtual display {card_name}-{port} from its EDID")
    if len(state_data) < 2 or not all(state_data[:2]):
        print("Error: Invalid state file")
        return False

    card_name = state_data[0]
    virtual_port = state_data[1]
    previous_displays = state_data[2].split(",") if len(state_data) > 2 and state_data[2] else []
    try:
        restore_specs = json.loads(state_data[4]) if len(state_data) > 4 and state_data[4] else {}
    except json.JSONDecodeError:
        restore_specs = {}
    # Resolve the backend from the state file, not from the restore specs: a
    # session with no physical outputs still has a compositor backend that we
    # must use for touch mapping and the keyboard restart.
    backend_name = _backend_from_state(state_data)
    if backend_name is None and len(state_data) == 4 and not previous_displays:
        # Older versions of this fork kept physical displays on and recorded
        # the EDID path, but had no field for the compositor.
        backend_name = _select_safe_backend()
    backend = _SAFE_BACKENDS.get(backend_name) if backend_name else None
    kwin_pid = _kwin_pid_from_state(state_data)

    print(f"  Virtual display: {card_name}-{virtual_port}")
    print(f"  Previous displays: {previous_displays if previous_displays else 'None'}")

    if backend_name == "kwin":
        kwin.stop_input_mapping()

    if backend is not None and restore_specs:
        print(f"\nStep 1: Restoring physical outputs via {backend_name}...")
        # A monitor unplugged during the stream can't be restored; trying would
        # fail the whole disconnect and leave the virtual display stuck on.
        unplugged = sorted(o for o in restore_specs if not _output_connected(card_name, o))
        if unplugged:
            print(f"  ⚠ No longer connected (unplugged?): {', '.join(unplugged)} — skipping")
            restore_specs = {o: s for o, s in restore_specs.items() if o not in unplugged}
        if not restore_specs:
            print("  ⚠ No physical outputs left to restore")
        elif (kwin.restore_outputs(restore_specs, virtual_port=virtual_port)
              if backend_name == "kwin" else backend.restore_outputs(restore_specs)):
            print(f"  ✓ Restored: {', '.join(restore_specs.keys())}")
        elif backend_name == "kwin" and not kwin.session_alive(kwin_pid):
            # Logged out: there is no compositor left to restore into.  The
            # physical outputs were only disabled inside KWin, never at the
            # kernel level, so once the virtual output is gone the login
            # screen and the next session start on the physical monitor.
            print("  ⚠ KWin session has ended (logout) — skipping compositor restore,")
            print("    removing the virtual display so the next session uses the physical monitor")
        else:
            print(f"\n✗ {backend_name} restore failed — state file preserved so disconnect can be retried")
            return False
    elif backend is None and previous_displays:
        print("\nStep 1: Re-detecting previous displays...")
        restorable = []
        for disp in filter(None, previous_displays):
            status_path = f"/sys/class/drm/{card_name}-{disp}/status"
            # These ports were forced off. Restore automatic detection before
            # checking status, which otherwise reports plugged ports as off too.
            result = run_command(f"sh -c 'echo detect > {status_path}'")
            if result.returncode != 0:
                print(f"  Error re-detecting {disp}: {result.stderr}")
                return False
            if _output_connected(card_name, disp):
                restorable.append(disp)
            else:
                print(f"  ⚠ {disp}: no longer connected (unplugged?) — skipping")
        if restorable:
            _ = notify_hotplug(card_name)
            _ = release_crtc(card_name, virtual_port)

        # Force CRTC assignment and verify each display is actually up.
        # On AMD, sysfs hotplug alone doesn't assign CRTCs. Retry up to 3 times
        # with a short delay; only proceed past this step when all displays are
        # confirmed active so the state file is never deleted on a partial restore.
        print("\nStep 2: Restoring physical displays...")
        all_restored = True
        for disp in restorable:
            restored = False
            for attempt in range(1, 4):
                if attempt > 1:
                    print(f"  Retrying {disp} (attempt {attempt}/3)...")
                    time.sleep(2.0)

                ok = force_crtc_assignment(card_name, disp)
                if ok:
                    ready, mode = wait_for_output_ready(card_name, disp, timeout=5.0)
                    if ready:
                        print(f"  ✓ {disp} restored ({mode})")
                        restored = True
                        break
                    print(f"  ⚠ {disp}: CRTC assigned but compositor has not picked it up yet")
                else:
                    print(f"  ⚠ {disp}: CRTC assignment failed")

            if not restored:
                print(f"  ✗ {disp}: failed to restore after 3 attempts")
                all_restored = False

        if not all_restored:
            print("\n✗ Not all displays restored — state file preserved so disconnect can be retried")
            return False

    forced_crtc = len(state_data) > 7 and state_data[7] == "forced-crtc"
    if backend is None or forced_crtc:
        _ = release_crtc(card_name, virtual_port)

    print(f"\nStep 4: Turning off virtual display ({virtual_port})...")
    status_path = f"/sys/class/drm/{card_name}-{virtual_port}/status"
    result = run_command(f"sh -c 'echo off > {status_path}'")

    if result.returncode != 0:
        print(f"  Error: Could not turn off virtual display: {result.stderr}")

    # Clear the EDID override so the port shows as disconnected on the next connect.
    # Without this, a future connect() sees the port as connected and stores it in
    # previous_displays, causing disconnect to try to restore a virtual port as if
    # it were a physical display.
    edid_override_path = state_data[3] if len(state_data) > 3 else ""
    cleared = True
    if edid_override_path:
        reset = run_command(f"printf reset > {shlex.quote(edid_override_path)}")
        cleared = reset.returncode == 0
        if not cleared:
            print(f"  Error: Could not reset EDID override: {reset.stderr}")

    # Without a hotplug uevent the compositor keeps the (now disconnected)
    # virtual output around as an invisible extra screen.
    notified = notify_hotplug(card_name)
    if result.returncode != 0 or not cleared or not notified:
        print("  State file preserved so disconnect can be retried")
        return False

    for _ in range(10):
        if not _output_connected(card_name, virtual_port):
            break
        time.sleep(0.2)
    else:
        print("  Error: Virtual display is still connected; state file preserved for retry")
        return False

    if backend_name == "kwin":
        # ...and maliit keeps the phone's size until it is restarted.
        _ = kwin.restart_virtual_keyboard_later(kwin_pid=kwin_pid)

    state_file.unlink()

    print("\n✓ Virtual display disconnected!")
    return True
