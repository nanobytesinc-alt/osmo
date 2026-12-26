"""macOS Wi-Fi interface management via networksetup."""

from __future__ import annotations

import logging
import re
import socket
import subprocess
import time

log = logging.getLogger("osmo.wifi")


def _run(*args: str, timeout: float = 15.0) -> tuple[int, str]:
    proc = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    log.debug("cmd %s -> rc=%d out=%r", " ".join(args), proc.returncode, out.strip()[:400])
    return proc.returncode, out.strip()


def detect_wifi_interface() -> str:
    """Find the macOS Wi-Fi BSD device name (typically en0)."""
    rc, out = _run("networksetup", "-listallhardwareports")
    if rc == 0:
        blocks = out.split("\n\n")
        for block in blocks:
            if "Wi-Fi" in block or "AirPort" in block:
                m = re.search(r"Device:\s*(\S+)", block)
                if m:
                    iface = m.group(1)
                    log.debug("Detected macOS Wi-Fi interface: %s", iface)
                    return iface
    log.debug("Defaulting Wi-Fi interface to en0")
    return "en0"


def is_wifi_power_on(iface: str) -> bool:
    rc, out = _run("networksetup", "-getairportpower", iface)
    if rc == 0:
        return "off" not in out.lower()
    return True


def get_current_ssid(iface: str) -> str | None:
    rc, out = _run("networksetup", "-getairportnetwork", iface)
    if rc == 0:
        m = re.search(r"Current Wi-Fi Network:\s*(.+)", out)
        if m:
            ssid = m.group(1).strip()
            if ssid and ssid != "<redacted>":
                log.debug("Current Wi-Fi SSID on %s: %s", iface, ssid)
                return ssid

    # Modern macOS redacts SSID in getairportnetwork/ipconfig without Location Services.
    # Fall back to the top non-Osmo network in preferred wireless networks (MRU order).
    rc_pref, out_pref = _run("networksetup", "-listpreferredwirelessnetworks", iface)
    if rc_pref == 0:
        for line in out_pref.splitlines()[1:]:
            candidate = line.strip()
            if not candidate:
                continue
            low = candidate.lower()
            if low.startswith("osmo") or low.startswith("dji"):
                continue
            log.debug("Inferred previous Wi-Fi SSID from preferred list on %s: %s", iface, candidate)
            return candidate
    return None


def wait_for_camera_http(host: str = "192.168.2.1", timeout: float = 20.0) -> bool:
    """Wait until TCP port 80 on the camera's AP is reachable."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, 80), timeout=1.0):
                log.debug("Camera HTTP port %s:80 is reachable", host)
                return True
        except OSError:
            time.sleep(0.5)
    return False


def join_camera_ap(
    ssid: str,
    password: str,
    iface: str | None = None,
    camera_ip: str = "192.168.2.1",
    retries: int = 3,
) -> tuple[str, str | None, bool]:
    """Ensure Wi-Fi is on, save previous SSID, join camera AP, and verify 192.168.2.1."""
    if iface is None:
        iface = detect_wifi_interface()

    was_wifi_off = not is_wifi_power_on(iface)
    if was_wifi_off:
        log.info("Wi-Fi on %s is currently off; turning it on...", iface)
        _run("networksetup", "-setairportpower", iface, "on", timeout=10.0)
        time.sleep(2.0)

    previous_ssid = get_current_ssid(iface)
    log.info("Joining camera Wi-Fi '%s' on %s (previous SSID: %s)...", ssid, iface, previous_ssid or "none")

    for attempt in range(1, retries + 1):
        rc, out = _run("networksetup", "-setairportnetwork", iface, ssid, password, timeout=20.0)
        low_out = out.lower()
        if (
            rc == 0
            and "not find network" not in low_out
            and "error" not in low_out
            and "cannot join" not in low_out
            and "power is currently off" not in low_out
        ):
            if wait_for_camera_http(camera_ip, timeout=15.0):
                log.info("Connected to '%s' and %s:80 is reachable", ssid, camera_ip)
                return iface, previous_ssid, was_wifi_off
            log.debug("Associated with '%s' but %s:80 not yet reachable (attempt %d/%d)", ssid, camera_ip, attempt, retries)
        else:
            log.debug("networksetup join attempt %d/%d failed: %s", attempt, retries, out)
        time.sleep(2.5)

    raise RuntimeError(f"Failed to join camera Wi-Fi '{ssid}' and reach {camera_ip}:80")


def restore_wifi(
    iface: str,
    previous_ssid: str | None,
    camera_ssid: str | None = None,
    was_wifi_off: bool = False,
) -> None:
    """Remove temporary camera SSID from preferred networks and restore previous Wi-Fi state."""
    if camera_ssid:
        log.debug("Removing camera SSID '%s' from preferred networks on %s", camera_ssid, iface)
        _run("networksetup", "-removepreferredwirelessnetwork", iface, camera_ssid, timeout=10.0)

    if was_wifi_off:
        log.info("Turning Wi-Fi back off on %s (matching initial state)...", iface)
        _run("networksetup", "-setairportpower", iface, "off", timeout=10.0)
        return

    log.info("Restoring Wi-Fi on %s -> '%s'...", iface, previous_ssid or "auto")
    _run("networksetup", "-setairportpower", iface, "off", timeout=10.0)
    time.sleep(1.5)
    _run("networksetup", "-setairportpower", iface, "on", timeout=10.0)

    # Wait briefly for DHCP on the restored network
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        rc, ip = _run("ipconfig", "getifaddr", iface, timeout=5.0)
        if rc == 0 and ip and not ip.startswith("192.168.2."):
            log.info("Restored Wi-Fi on %s (IP: %s)", iface, ip)
            return
        time.sleep(0.5)

    if previous_ssid:
        rc, out = _run("networksetup", "-setairportnetwork", iface, previous_ssid, timeout=20.0)
        if rc == 0 and "error" not in out.lower() and "failed to join" not in out.lower():
            log.info("Restored Wi-Fi to '%s'", previous_ssid)
            return
    log.warning("Wi-Fi power cycled on %s; macOS may still be finishing association.", iface)
