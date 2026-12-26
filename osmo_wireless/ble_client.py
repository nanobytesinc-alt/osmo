"""BLE discovery, DUML pairing, and Wi-Fi credential retrieval for DJI Osmo cameras."""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from bleak import BleakClient, BleakScanner

from . import duml

log = logging.getLogger("osmo.ble")

UUID_FFF0 = "0000fff0-0000-1000-8000-00805f9b34fb"
UUID_FFF3 = "0000fff3-0000-1000-8000-00805f9b34fb"
UUID_FFF4 = "0000fff4-0000-1000-8000-00805f9b34fb"
UUID_FFF5 = "0000fff5-0000-1000-8000-00805f9b34fb"

DJI_COMPANY_IDS = {0x08AA, 0xAA08}

MODEL_NANO = 0x0019
MODEL_ACTION6 = 0x0018

MODEL_NAMES = {
    0x0015: "Osmo Action 5 Pro",
    0x0017: "Osmo 360",
    0x0018: "Osmo Action 6",
    0x0019: "Osmo Nano",
    0x0020: "Osmo Pocket 3",
    0x0021: "Osmo Pocket 4",
    0x0022: "Osmo Pocket 4 Pro",
}

NAME_MODELS: tuple[tuple[str, int, str], ...] = (
    ("OsmoNano", MODEL_NANO, "Osmo Nano"),
    ("OsmoAction6", MODEL_ACTION6, "Osmo Action 6"),
    ("OsmoAction5", 0x0015, "Osmo Action 5 Pro"),
    ("OsmoPocket4P", 0x0022, "Osmo Pocket 4 Pro"),
    ("OsmoPocket4", 0x0021, "Osmo Pocket 4"),
    ("OsmoPocket3", 0x0020, "Osmo Pocket 3"),
    ("Osmo360", 0x0017, "Osmo 360"),
)

DEVICE_ID_FILE = Path(__file__).resolve().parent.parent / ".osmo_device_id"


def get_or_create_identifier() -> str:
    """Persist a 15-digit app identifier so the camera remembers pairing."""
    if DEVICE_ID_FILE.exists():
        val = DEVICE_ID_FILE.read_text(encoding="utf-8").strip()
        if val:
            log.debug("Loaded persistent pairing identifier: %s", val)
            return val
    val = str(uuid.uuid4().int % (10**15)).zfill(15)
    DEVICE_ID_FILE.write_text(val + "\n", encoding="utf-8")
    log.debug("Created new persistent pairing identifier: %s", val)
    return val


@dataclass
class FoundCamera:
    address: str
    name: str
    rssi: int
    model_id: int | None
    model_name: str
    mfr_hex: str
    device: object


@dataclass
class WifiCredentials:
    ssid: str
    password: str
    mac: str | None
    was_already_paired: bool


def _resolve_model(mfr_data: dict[int, bytes], name: str) -> tuple[int | None, str]:
    for cid, payload in mfr_data.items():
        if cid in DJI_COMPANY_IDS and len(payload) >= 2:
            mid = payload[0] | (payload[1] << 8)
            if mid in MODEL_NAMES:
                return mid, MODEL_NAMES[mid]
    if name:
        compact = name.replace(" ", "").replace("-", "").lower()
        for prefix, mid, disp in NAME_MODELS:
            if compact.startswith(prefix.lower()):
                return mid, disp
        if "nano" in compact:
            return MODEL_NANO, "Osmo Nano"
        if "action6" in compact:
            return MODEL_ACTION6, "Osmo Action 6"
    return None, "Osmo (Unknown Model)"


def _is_dji_camera(name: str, mfr_data: dict[int, bytes], service_uuids: list[str]) -> bool:
    if name and name.lower().startswith("osmo"):
        return True
    if any(cid in DJI_COMPANY_IDS for cid in mfr_data):
        return True
    if any("fff0" in u.lower() for u in service_uuids):
        return True
    return False


async def scan_cameras(timeout: float = 5.0) -> list[FoundCamera]:
    """Scan BLE for nearby DJI Osmo cameras and log full advertisement details."""
    log.info("Scanning BLE for DJI Osmo cameras (%.1fs)...", timeout)
    discovered = await BleakScanner.discover(timeout=timeout, return_adv=True)

    cameras: list[FoundCamera] = []
    for addr, (dev, adv) in discovered.items():
        name = dev.name or adv.local_name or ""
        mfr_data = adv.manufacturer_data or {}
        svc_uuids = adv.service_uuids or []
        rssi = adv.rssi if adv.rssi is not None else -999

        if not _is_dji_camera(name, mfr_data, svc_uuids):
            continue

        model_id, model_name = _resolve_model(mfr_data, name)
        mfr_hex = "; ".join(f"0x{cid:04x}:{pl.hex()}" for cid, pl in mfr_data.items()) or "none"
        log.debug(
            "BLE match: name=%r model=%s (id=%s) addr=%s rssi=%d mfr=[%s] svcs=%s",
            name,
            model_name,
            f"0x{model_id:04x}" if model_id is not None else "None",
            addr,
            rssi,
            mfr_hex,
            svc_uuids,
        )
        cameras.append(
            FoundCamera(
                address=addr,
                name=name or model_name,
                rssi=rssi,
                model_id=model_id,
                model_name=model_name,
                mfr_hex=mfr_hex,
                device=dev,
            )
        )

    # Sort: Nano first, then strongest RSSI
    cameras.sort(key=lambda c: (0 if c.model_id == MODEL_NANO else 1, -c.rssi))
    return cameras


def select_camera(cameras: list[FoundCamera], target: str = "auto") -> FoundCamera:
    """Select which camera to connect to.

    target:
      - 'auto': default to Osmo Nano if present, else strongest RSSI camera
      - 'nano': require Osmo Nano
      - 'action6': require Osmo Action 6
      - 'pick': always prompt user if >= 1 cameras found
    """
    if not cameras:
        raise RuntimeError("No DJI Osmo cameras found over BLE. Make sure the camera is powered on.")

    target_l = target.lower()
    if target_l == "nano":
        matches = [c for c in cameras if c.model_id == MODEL_NANO or "nano" in c.name.lower()]
        if not matches:
            raise RuntimeError(f"Osmo Nano not found. Found: {[c.name for c in cameras]}")
        return matches[0]

    if target_l == "action6":
        matches = [c for c in cameras if c.model_id == MODEL_ACTION6 or "action6" in c.name.replace(" ", "").lower()]
        if not matches:
            raise RuntimeError(f"Osmo Action 6 not found. Found: {[c.name for c in cameras]}")
        return matches[0]

    if target_l == "pick" or (target_l == "auto" and len(cameras) > 1 and all(c.model_id != MODEL_NANO for c in cameras)):
        print("\nDetected DJI Osmo cameras:")
        for idx, cam in enumerate(cameras, start=1):
            print(f"  [{idx}] {cam.model_name} ({cam.name}) | RSSI {cam.rssi} dBm | {cam.address}")
        choice = input("Select camera number [1]: ").strip()
        if not choice:
            return cameras[0]
        return cameras[int(choice) - 1]

    # Default 'auto': Nano is already sorted first; if Nano is present, pick it automatically
    chosen = cameras[0]
    if len(cameras) > 1:
        log.info(
            "Multiple cameras detected (%s); defaulting to %s (%s)",
            ", ".join(f"{c.model_name} [{c.rssi} dBm]" for c in cameras),
            chosen.model_name,
            chosen.name,
        )
    return chosen


class BleLink:
    """Manages BLE connection, FFF4/FFF5 DUML transport, and 1 Hz keepalive."""

    def __init__(self, camera: FoundCamera):
        self.camera = camera
        self.client: BleakClient | None = None
        self._msg_id = 1
        self._waiters: list[tuple[Callable[[duml.DumlFrame], bool], asyncio.Future[duml.DumlFrame]]] = []
        self._ka_task: asyncio.Task[None] | None = None
        self._rx_buf = bytearray()

    def next_msg_id(self) -> int:
        mid = self._msg_id
        self._msg_id = (self._msg_id + 1) & 0xFFFF or 1
        return mid

    async def __aenter__(self) -> BleLink:
        log.info("Connecting BLE to %s (%s)...", self.camera.model_name, self.camera.address)
        self.client = BleakClient(self.camera.device, timeout=15.0)
        await self.client.connect()
        log.debug("BLE connected. Services:")
        for svc in self.client.services:
            chars = [f"{c.uuid} ({','.join(c.properties)})" for c in svc.characteristics]
            log.debug("  service %s -> %s", svc.uuid, chars)

        await self.client.start_notify(UUID_FFF4, self._on_notify_fff4)
        log.debug("Subscribed to FFF4 notifications")
        try:
            await self.client.start_notify(UUID_FFF5, self._on_notify_fff5)
            log.debug("Subscribed to FFF5 notifications")
        except Exception as e:
            log.debug("FFF5 notify subscription skipped/failed (non-fatal): %s", e)

        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.stop_keepalive()
        if self.client and self.client.is_connected:
            try:
                await self.client.disconnect()
                log.debug("BLE disconnected cleanly")
            except Exception as e:
                log.debug("BLE disconnect error (ignored): %s", e)

    def _handle_rx_bytes(self, source: str, data: bytes) -> None:
        log.debug("BLE RX [%s] (%dB): %s", source, len(data), data.hex())
        self._rx_buf.extend(data)
        frames = duml.iter_duml_frames(bytes(self._rx_buf))
        if frames:
            self._rx_buf.clear()
        elif len(self._rx_buf) > 4096:
            self._rx_buf = self._rx_buf[-512:]

        for frame in frames:
            log.debug(
                "DUML RX [%s]: id=%d flags=0x%02x cmd=0x%02x/0x%02x src=0x%02x dst=0x%02x pl=%s",
                source,
                frame.msg_id,
                frame.flags,
                frame.cmd_set,
                frame.cmd_id,
                frame.sender,
                frame.receiver,
                frame.payload.hex(),
            )
            still_waiting = []
            for pred, fut in self._waiters:
                if not fut.done() and pred(frame):
                    fut.set_result(frame)
                elif not fut.done():
                    still_waiting.append((pred, fut))
            self._waiters = still_waiting

    def _on_notify_fff4(self, _sender, data: bytearray) -> None:
        self._handle_rx_bytes("FFF4", bytes(data))

    def _on_notify_fff5(self, _sender, data: bytearray) -> None:
        self._handle_rx_bytes("FFF5", bytes(data))

    async def send(self, frame: duml.DumlFrame) -> None:
        assert self.client is not None
        raw = frame.encode()
        log.debug(
            "DUML TX [FFF5]: id=%d flags=0x%02x cmd=0x%02x/0x%02x dst=0x%02x pl=%s raw=%s",
            frame.msg_id,
            frame.flags,
            frame.cmd_set,
            frame.cmd_id,
            frame.receiver,
            frame.payload.hex(),
            raw.hex(),
        )
        await self.client.write_gatt_char(UUID_FFF5, raw, response=False)

    def wait_for(
        self, predicate: Callable[[duml.DumlFrame], bool], timeout: float
    ) -> asyncio.Future[duml.DumlFrame]:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[duml.DumlFrame] = loop.create_future()
        self._waiters.append((predicate, fut))

        async def _timeout_guard() -> None:
            await asyncio.sleep(timeout)
            if not fut.done():
                fut.set_exception(asyncio.TimeoutError())

        asyncio.create_task(_timeout_guard())
        return fut

    async def request(self, frame: duml.DumlFrame, timeout: float = 3.0) -> duml.DumlFrame:
        fut = self.wait_for(
            lambda f: f.key == frame.key and (f.flags & 0x80) != 0,
            timeout,
        )
        await self.send(frame)
        return await fut

    async def request_retry(
        self,
        builder: Callable[[int], duml.DumlFrame],
        timeout: float = 3.0,
        attempts: int = 3,
    ) -> duml.DumlFrame:
        last_err: Exception | None = None
        for attempt in range(1, attempts + 1):
            frame = builder(self.next_msg_id())
            try:
                return await self.request(frame, timeout=timeout)
            except asyncio.TimeoutError as e:
                last_err = e
                log.debug("BLE request 0x%02x/0x%02x attempt %d/%d timed out", frame.cmd_set, frame.cmd_id, attempt, attempts)
        raise last_err or asyncio.TimeoutError()

    def start_keepalive(self, interval: float = 1.0) -> None:
        if self._ka_task is not None:
            return

        async def _loop() -> None:
            while True:
                await asyncio.sleep(interval)
                try:
                    await self.send(duml.session_keepalive(self.next_msg_id()))
                except Exception as e:
                    log.debug("BLE keepalive error: %s", e)
                    break

        self._ka_task = asyncio.create_task(_loop())
        log.debug("Started BLE 1Hz session keepalive")

    def stop_keepalive(self) -> None:
        if self._ka_task is not None:
            self._ka_task.cancel()
            self._ka_task = None


async def pair_and_get_credentials(
    link: BleLink,
    identifier: str,
    approval_timeout: float = 90.0,
) -> WifiCredentials:
    """Run BLE session open -> pairing -> wake -> retrieve Wi-Fi SSID & password."""
    log.info("Opening BLE DUML session...")
    await link.send(duml.session_open(link.next_msg_id()))
    await asyncio.sleep(0.25)

    approval_waiter = link.wait_for(
        lambda f: f.key == (0x07, 0x46) and (f.flags & 0xE0) == duml.FLAGS_REQUEST,
        approval_timeout,
    )

    reply = await link.request_retry(
        lambda mid: duml.set_pairing_pin(mid, identifier),
        timeout=3.0,
        attempts=4,
    )
    status = reply.payload[1] if len(reply.payload) >= 2 else None
    already = status == 0x01
    log.info(
        "Pairing status: %s (%s)",
        f"0x{status:02x}" if status is not None else "?",
        "already paired" if already else "approval required on camera screen",
    )

    if already:
        approval_waiter.cancel()
    else:
        print("\n>>> Please tap APPROVE / CONFIRM on the camera screen... <<<\n")
        try:
            req = await approval_waiter
        except asyncio.TimeoutError:
            raise TimeoutError("Timed out waiting for pairing approval on camera screen.") from None
        await link.send(duml.pairing_approval_ack(req.msg_id))
        log.info("Pairing approved on camera (0x07/0x46 payload=%s)", req.payload.hex())

    link.start_keepalive(interval=1.0)

    try:
        wreply = await link.request(duml.wake(link.next_msg_id()), timeout=2.5)
        log.debug("Wake reply: %s", wreply.payload.hex())
    except asyncio.TimeoutError:
        log.debug("Wake timed out (non-fatal)")

    await asyncio.sleep(0.5)
    ssid_reply = await link.request_retry(duml.get_wifi_ssid, timeout=3.0)
    _, ssid = duml.parse_packed_string_reply(ssid_reply.payload)
    log.info("Camera Wi-Fi SSID: %s", ssid)

    await asyncio.sleep(0.5)
    pass_reply = await link.request_retry(duml.get_wifi_password, timeout=3.0)
    _, password = duml.parse_packed_string_reply(pass_reply.payload)
    log.debug("Camera Wi-Fi password retrieved (len=%d)", len(password))

    mac = None
    try:
        await asyncio.sleep(0.5)
        mac_reply = await link.request_retry(duml.get_wifi_mac, timeout=3.0, attempts=2)
        if len(mac_reply.payload) >= 7:
            mac = ":".join(f"{b:02x}" for b in mac_reply.payload[1:7])
            log.debug("Camera Wi-Fi MAC: %s", mac)
    except asyncio.TimeoutError:
        log.debug("No Wi-Fi MAC reply (non-fatal)")

    return WifiCredentials(ssid=ssid, password=password, mac=mac, was_already_paired=already)
