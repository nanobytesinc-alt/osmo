"""DJI Osmo & Insta360 footage discovery: USB/SD first, wireless BLE/Wi-Fi fallback."""

from __future__ import annotations

import asyncio
import logging
import math
import os
from datetime import datetime
from pathlib import Path

from osmo_wireless.ble_client import (
    BleLink,
    FoundCamera,
    get_or_create_identifier,
    pair_and_get_credentials,
    scan_cameras,
    select_camera,
)
from osmo_wireless.datalink import CameraSession, MediaRecord
from osmo_wireless.http_media import CameraHttp
from osmo_wireless.macos_wifi import join_camera_ap, restore_wifi

log = logging.getLogger("osmo.finder")


class Footage:
    def __init__(
        self,
        record: MediaRecord | None = None,
        storage: int | None = None,
        remote_path: str | None = None,
        size: int | None = None,
        *,
        file_location: str | None = None,
        source: str = "wireless",
    ):
        self.source = source
        self.destination = ""
        self.verified_downloaded = False

        if source == "usb":
            if file_location is None:
                raise ValueError("file_location is required for USB footage")
            file_path = Path(file_location)
            stat = file_path.stat()
            self.record = None
            self.name = file_path.name
            self.size = stat.st_size
            self.type = file_path.suffix.lower()
            self.location = file_location
            self.storage = None
            self.handle = None
            self.last_modified = stat.st_mtime
        else:
            if record is None or remote_path is None or size is None or storage is None:
                raise ValueError("record, storage, remote_path, and size are required for wireless footage")
            self.record = record
            self.name = record.name
            self.size = size
            self.type = Path(record.name).suffix.lower()
            self.location = remote_path
            self.storage = storage
            self.handle = record.handle
            self.last_modified = datetime.now().timestamp()

    def set_destination_path(self, destination: str) -> None:
        self.destination = os.path.join(destination, self.build_destination_filename())

    def build_destination_filename(self) -> str:
        # Keep raw .insv filenames intact so Insta360Handler can pair _00_/_10_ lenses
        if self.type == ".insv":
            return self.name

        parts = Path(self.name).stem.split("_")

        # DJI: DJI_YYYYMMDDHHMMSS_0001_D.MP4 -> YYYYMMDD_HHMMSS_0001_DJI.mp4
        if self.name.startswith("DJI_") and len(parts) >= 3 and len(parts[1]) >= 14:
            ts = parts[1]
            return f"{ts[:8]}_{ts[8:14]}_{parts[2]}_DJI{self.type}"

        # Insta360 GO3S: PRO_VID_YYYYMMDD_HHMMSS_00_001.mp4 -> YYYYMMDD_HHMMSS_001_GO3S.mp4
        if self.name.startswith("PRO_") and len(parts) >= 6:
            return f"{parts[2]}_{parts[3]}_{parts[5]}_GO3S{self.type}"

        # Fallback for other cameras/audio: prefix with file modified timestamp
        ts = datetime.fromtimestamp(self.last_modified).strftime("%Y%m%d_%H%M%S")
        return f"{ts}_{Path(self.name).stem}{self.type}"

    @staticmethod
    def size_to_str(size_in_bytes: float) -> str:
        if size_in_bytes <= 0:
            return "0B"
        size_name = ("b", "kb", "mb", "gb", "tb", "pb", "eb", "zb", "Yyb")
        index = int(math.floor(math.log(size_in_bytes, 1024)))
        return "%s%s" % (round(size_in_bytes / math.pow(1024, index), 2), size_name[index])

    def date_of_capture(self) -> str:
        if "DJI" in self.name:
            parts = self.name.split("_")
            if len(parts) > 1 and len(parts[1]) >= 8 and parts[1][:8].isdigit():
                date_str = parts[1][:8]
                ymd = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"
                date_obj = datetime.strptime(ymd, "%Y-%m-%d")
                return f"{date_obj.strftime('%b')}_{date_obj.day}"
        if "PRO" in self.name:
            parts = self.name.split("_")
            if len(parts) > 2 and len(parts[2]) == 8 and parts[2].isdigit():
                date_str = parts[2]
                ymd = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"
                date_obj = datetime.strptime(ymd, "%Y-%m-%d")
                return f"{date_obj.strftime('%b')}_{date_obj.day}"
        if self.type == ".insv" or self.name.startswith("VID_"):
            parts = self.name.split("_")
            if len(parts) > 1 and len(parts[1]) == 8 and parts[1].isdigit():
                date_str = parts[1]
                ymd = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:]}"
                date_obj = datetime.strptime(ymd, "%Y-%m-%d")
                return f"{date_obj.strftime('%b')}_{date_obj.day}"
        date_obj = datetime.fromtimestamp(self.last_modified)
        return f"{date_obj.strftime('%b')}_{date_obj.day}"


class FootageFinder:
    """Checks mounted USB/SD cards first, then falls back to wireless BLE/Wi-Fi."""

    def __init__(self, target_camera: str = "auto", ble_timeout: float = 5.0, mode: str = "auto"):
        self.target_camera = target_camera
        self.ble_timeout = ble_timeout
        self.mode = mode  # "auto" (USB first, then wireless), "usb", or "wireless"
        self.active_source: str | None = None
        self.camera: FoundCamera | None = None
        self.session: CameraSession | None = None
        self.http: CameraHttp | None = None
        self.wifi_iface: str | None = None
        self.previous_ssid: str | None = None
        self.camera_ssid: str | None = None
        self.was_wifi_off: bool = False

    # ------------------------------------------------------------------
    # USB / SD Card Discovery (mirrors videoimporter)
    # ------------------------------------------------------------------

    @staticmethod
    def _files_in_directory(directory: str) -> int:
        return sum(len(files) for _r, _d, files in os.walk(directory))

    def find_sd_cards(self) -> list[str]:
        sd_cards: list[str] = []
        volumes_dir = "/Volumes"
        if not os.path.exists(volumes_dir):
            return sd_cards

        for entry in sorted(os.listdir(volumes_dir)):
            dcim_path = os.path.join(volumes_dir, entry, "DCIM")
            if os.path.isdir(dcim_path) and self._files_in_directory(dcim_path) > 0:
                log.info("Found SD card / USB camera at: %s", dcim_path)
                print(f"Found SD card at: {dcim_path}")
                sd_cards.append(dcim_path)
        return sd_cards

    def find_usb_directories(self) -> list[str]:
        directories: list[str] = []
        for source_directory in self.find_sd_cards():
            for filename in os.listdir(source_directory):
                if "GOPRO" in filename or "Camera01" in filename or "DJI" in filename:
                    full_path = os.path.join(source_directory, filename)
                    if os.path.isdir(full_path):
                        directories.append(full_path)
        return directories

    def find_usb_footage(self) -> list[Footage]:
        footage: list[Footage] = []
        for directory in self.find_usb_directories():
            for filename in sorted(os.listdir(directory)):
                if filename.startswith("."):
                    continue
                lower_name = filename.lower()
                if lower_name.endswith((".mp4", ".mov", ".wav", ".insv")):
                    footage.append(Footage(file_location=os.path.join(directory, filename), source="usb"))
        return footage

    # ------------------------------------------------------------------
    # Wireless BLE -> Wi-Fi -> UDP/HTTP Discovery
    # ------------------------------------------------------------------

    async def _ble_connect_and_get_wifi(self):
        cameras = await scan_cameras(timeout=self.ble_timeout)
        self.camera = select_camera(cameras, target=self.target_camera)
        print(f"Selected camera: {self.camera.model_name} ({self.camera.name}, RSSI {self.camera.rssi} dBm)")

        identifier = get_or_create_identifier()
        async with BleLink(self.camera) as link:
            creds = await pair_and_get_credentials(link, identifier)
        return creds

    def find_wireless_footage(self) -> list[Footage]:
        try:
            creds = asyncio.run(self._ble_connect_and_get_wifi())
        except RuntimeError as e:
            if "No DJI Osmo cameras found" in str(e):
                log.info("%s", e)
                print("No cameras found.")
                return []
            raise
        self.camera_ssid = creds.ssid

        self.wifi_iface, self.previous_ssid, self.was_wifi_off = join_camera_ap(creds.ssid, creds.password)
        model_id = self.camera.model_id if self.camera else None

        self.session = CameraSession(host="192.168.2.1", model_id=model_id)
        self.session.open()
        records = self.session.list_media()

        self.http = CameraHttp(host="192.168.2.1")
        footage: list[Footage] = []
        for rec in records:
            ext = rec.ext.lower()
            if ext not in ("mp4", "mov", "wav"):
                log.debug("Skipping non-video record: %s", rec.name)
                continue

            remote_path = f"{rec.media_path}.{rec.ext}"
            probed = self.http.probe_storage(remote_path)
            if probed is None:
                log.warning("Could not HEAD %s on camera HTTP server (skipping)", remote_path)
                continue
            storage, http_size = probed
            size = http_size if http_size > 0 else rec.size
            log.debug("Found wireless footage: %s (storage=%d, size=%d, handle=0x%08x)", remote_path, storage, size, rec.handle)
            footage.append(Footage(rec, storage=storage, remote_path=remote_path, size=size, source="wireless"))

        return footage

    # ------------------------------------------------------------------
    # Entrypoint
    # ------------------------------------------------------------------

    def find_footage(self) -> list[Footage]:
        if self.mode in ("auto", "usb"):
            usb_footage = self.find_usb_footage()
            if usb_footage:
                self.active_source = "usb"
                print(f"Using USB/SD transfer ({len(usb_footage)} file(s) found).")
                return usb_footage
            if self.mode == "usb":
                return []
            print("No USB/SD camera found; trying wireless connection...")

        self.active_source = "wireless"
        return self.find_wireless_footage()

    def cleanup(self) -> None:
        if self.http is not None:
            self.http.close()
            self.http = None
        if self.session is not None:
            self.session.close()
            self.session = None
        if self.wifi_iface is not None:
            restore_wifi(
                self.wifi_iface,
                self.previous_ssid,
                camera_ssid=self.camera_ssid,
                was_wifi_off=self.was_wifi_off,
            )
            self.wifi_iface = None
