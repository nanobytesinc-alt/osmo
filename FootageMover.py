"""DJI Osmo & Insta360 footage mover (supports both USB/SD copy and wireless HTTP)."""

from __future__ import annotations

import errno
import logging
import os
import time
from pathlib import Path

from colorama import Fore
from tqdm import tqdm

from FootageFinder import Footage
from osmo_wireless.datalink import CameraSession
from osmo_wireless.http_media import CameraHttp

log = logging.getLogger("osmo.mover")


class FootageMover:
    vlog_directory = "~/Movies/Vlogs"

    def __init__(self, http_client: CameraHttp | None = None, session: CameraSession | None = None):
        self.http = http_client
        self.session = session
        self.project_name: str | None = None
        self.current_file = 1
        self.total_files = 0
        self.total_bytes = 0
        self.total_bytes_copied = 0
        self.transfer_start_time = 0.0

    def copy_footage(self, footage: list[Footage], project_name: str | None = None) -> float:
        self.project_name = project_name
        self.current_file = 1
        self.total_files = len(footage)
        self.total_bytes = sum(file.size for file in footage)
        self.total_bytes_copied = 0
        self.transfer_start_time = time.time()

        try:
            for index, file in enumerate(footage, start=1):
                self.current_file = index
                self.copy_single_file(file)
        except OSError as e:
            if e.errno == errno.ENOSPC:
                print(Fore.LIGHTRED_EX + "\n\nNOT ENOUGH SPACE ON DRIVE!\n\n")
            else:
                raise
        end_time = time.time()
        return max(end_time - self.transfer_start_time, 1e-6)

    def copy_single_file(self, footage: Footage, buffer: int = 1024 * 1024) -> None:
        output_directory = self.build_output_folder(footage)
        footage.set_destination_path(output_directory)

        if not self.transfer_start_time:
            self.transfer_start_time = time.time()

        file_bytes_copied = 0
        file_total_gb = footage.size / (1024**3)
        dest_path = Path(footage.destination)

        with tqdm(
            unit="B",
            total=footage.size,
            unit_scale=True,
            bar_format=self.get_bar_format(),
            colour="green",
            ascii="▓▒░",
        ) as progress:

            def _on_chunk(chunk_len: int) -> None:
                nonlocal file_bytes_copied
                file_bytes_copied += chunk_len
                self.total_bytes_copied += chunk_len
                elapsed = max(time.time() - self.transfer_start_time, 1e-6)
                avg_speed = Footage.size_to_str(self.total_bytes_copied / elapsed)
                file_copied_gb = file_bytes_copied / (1024**3)
                progress.set_description_str(
                    f"{avg_speed}/s\t|\t{file_copied_gb:.2f}/{file_total_gb:.2f} GB",
                    refresh=False,
                )
                progress.update(chunk_len)

            if footage.source == "usb":
                with open(footage.location, "rb") as fsrc, open(dest_path, "wb") as fdst:
                    while chunk := fsrc.read(buffer):
                        fdst.write(chunk)
                        _on_chunk(len(chunk))
                downloaded = file_bytes_copied
            else:
                if self.http is None:
                    self.http = CameraHttp()
                downloaded = self.http.download_file(
                    storage=footage.storage,
                    path=footage.location,
                    dest=dest_path,
                    expected_size=footage.size,
                    chunk_size=buffer,
                    on_chunk=_on_chunk,
                )

        if dest_path.exists() and dest_path.stat().st_size == footage.size and downloaded == footage.size:
            footage.verified_downloaded = True
            log.debug("Verified %s (%d bytes)", dest_path, downloaded)
        else:
            raise RuntimeError(f"Size verification failed for {dest_path} (expected {footage.size}, got {downloaded})")

    def get_bar_format(self) -> str:
        return (
            f"({self.current_file:03d}/{self.total_files:03d})\t"
            + Fore.LIGHTGREEN_EX
            + "{percentage:3.0f}%"
            + Fore.WHITE
            + " |{bar:30}| "
            + Fore.LIGHTBLACK_EX
            + "{desc}"
        )

    def determine_output_folder(self, footage: Footage) -> str:
        subfolder = self.project_name if self.project_name is not None else footage.date_of_capture()
        return os.path.join(os.path.expanduser(self.vlog_directory), subfolder)

    def build_output_folder(self, footage: Footage) -> str:
        destination_path = self.determine_output_folder(footage)
        if not os.path.exists(destination_path):
            os.makedirs(destination_path)
        return destination_path

    def delete_originals(self, footage: list[Footage]) -> None:
        if not footage:
            return

        usb_files = [f for f in footage if f.source == "usb"]
        wireless_files = [f for f in footage if f.source != "usb"]

        if usb_files:
            print(Fore.LIGHTRED_EX + f"Deleting {len(usb_files)} verified clip(s) from USB/SD card...")
            for file in usb_files:
                if not file.verified_downloaded:
                    log.warning("Skipping delete for unverified USB file: %s", file.location)
                    continue
                self.delete_local_file(file.location)
                if "mp4" in file.type:
                    lrf_path = file.location.replace(".MP4", ".LRF").replace(".mp4", ".LRF")
                    if os.path.exists(lrf_path):
                        self.delete_local_file(lrf_path)
                elif file.type == ".insv":
                    lrv_path = self._find_lrv_companion(file.location)
                    if lrv_path:
                        self.delete_local_file(lrv_path)

        if wireless_files:
            if self.session is None:
                raise RuntimeError("Cannot delete wireless originals: no active CameraSession")
            verified_handles = [f.handle for f in wireless_files if f.verified_downloaded and f.handle]
            if len(verified_handles) != len(wireless_files):
                raise RuntimeError(
                    f"Refusing to delete: only {len(verified_handles)}/{len(wireless_files)} files passed size verification"
                )
            print(Fore.LIGHTRED_EX + f"Deleting {len(verified_handles)} verified clip(s) from camera...")
            status = self.session.delete_files(verified_handles)
            if status == 0x0000:
                print(Fore.GREEN + "Camera confirmed deletion of all imported clips.")
            elif status is None:
                log.warning("No reply to delete command; re-listing camera to verify...")
                remaining = {r.handle for r in self.session.list_media()}
                still_there = [h for h in verified_handles if h in remaining]
                if still_there:
                    log.warning("%d handle(s) still present on camera after delete", len(still_there))
                else:
                    print(Fore.GREEN + "Verified: all imported clips removed from camera.")
            else:
                log.warning("Camera delete returned status 0x%04x", status)

    @staticmethod
    def _find_lrv_companion(insv_location: str) -> str | None:
        try:
            from Insta360Handler import Insta360Handler

            return Insta360Handler.find_lrv_companion(insv_location)
        except ImportError:
            return None

    @staticmethod
    def delete_local_file(file_path: str) -> None:
        try:
            os.remove(file_path)
        except FileNotFoundError:
            print(f"{file_path} does not exist.")
        except PermissionError:
            print(f"Permission denied: {file_path}")
        except Exception as e:
            print(f"Error occurred deleting {file_path}: {e}")
