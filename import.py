"""Wireless DJI Osmo importer entrypoint, mirroring videoimporter/import.py."""

from __future__ import annotations

import argparse
import asyncio
import logging

from FootageFinder import Footage, FootageFinder
from FootageMover import FootageMover
from osmo_wireless.ble_client import scan_cameras
from osmo_wireless.debug_log import is_debug_enabled, setup_logging

# Global defaults (can be overridden via CLI flags)
DEFAULT_PROJECT: str | None = None
DEFAULT_MODE: str = "auto"  # "auto" (USB first, then wireless), "usb", or "wireless"
DEFAULT_CAMERA: str = "auto"  # "auto" (prefers Nano), "nano", "action6", or "pick"
DEFAULT_DELETE: bool = True
DEFAULT_SCAN_ONLY: bool = False
DEFAULT_DEBUG: bool = False
DEFAULT_VERBOSE: bool = False


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="DJI Osmo & Insta360 footage importer (USB first, wireless fallback)")
    parser.add_argument("--project", type=str, default=DEFAULT_PROJECT, help="Project folder name (skips prompt)")
    parser.add_argument(
        "--mode",
        choices=["auto", "usb", "wireless"],
        default=DEFAULT_MODE,
        help="Transfer mode (default: auto = USB/SD first, wireless fallback)",
    )
    parser.add_argument(
        "--camera",
        choices=["auto", "nano", "action6", "pick"],
        default=DEFAULT_CAMERA,
        help="Camera selection mode (default: auto, prefers Osmo Nano)",
    )
    parser.add_argument(
        "--no-delete",
        dest="delete",
        action="store_false",
        default=DEFAULT_DELETE,
        help="Keep original files on camera after download",
    )
    parser.add_argument(
        "--scan-only",
        action="store_true",
        default=DEFAULT_SCAN_ONLY,
        help="Only scan BLE for DJI cameras and exit",
    )
    debug_group = parser.add_mutually_exclusive_group()
    debug_group.add_argument("--debug", dest="debug", action="store_true", default=None, help="Enable debug logging to file")
    debug_group.add_argument("--no-debug", dest="debug", action="store_false", help="Disable debug logging")
    parser.add_argument(
        "--verbose",
        action="store_true",
        default=DEFAULT_VERBOSE,
        help="Print INFO/DEBUG logs to console",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    debug_flag = DEFAULT_DEBUG if args.debug is None else args.debug
    debug_on = is_debug_enabled(debug_flag)
    log_path = setup_logging(debug=debug_on, console_debug=args.verbose)
    log = logging.getLogger("osmo.main")

    if log_path and args.verbose:
        print(f"[debug] Post-mortem log: {log_path}")

    if args.scan_only:
        cameras = asyncio.run(scan_cameras(timeout=5.0))
        if not cameras:
            print("No DJI Osmo cameras found over BLE.")
            return 1
        print(f"\nFound {len(cameras)} DJI Osmo camera(s):")
        for idx, cam in enumerate(cameras, start=1):
            print(f"  [{idx}] {cam.model_name} | name={cam.name!r} | rssi={cam.rssi} dBm | addr={cam.address} | mfr={cam.mfr_hex}")
        return 0

    project_name = args.project
    if project_name is None:
        user_input = input("Enter project name (or press Enter to skip): ").strip()
        project_name = user_input if user_input else None

    print("\n\nMoving footage to local disk")
    finder = FootageFinder(target_camera=args.camera, mode=args.mode)

    try:
        project_files = finder.find_footage()
        if not project_files:
            print("No footage found.")
            return 0

        mover = FootageMover(http_client=finder.http, session=finder.session)
        time_to_copy = mover.copy_footage(project_files, project_name)
        speed = mover.total_bytes_copied / time_to_copy

        print(f"Time spent moving files: {time_to_copy:.4f} seconds")
        print(f"Total bytes moved: {Footage.size_to_str(mover.total_bytes_copied)}")
        print(f"Speed: {Footage.size_to_str(speed)} /s")

        if any(f.type == ".insv" for f in project_files):
            try:
                from Insta360Handler import Insta360Handler

                insta360 = Insta360Handler()
                converted_files = insta360.process_footage(project_files)
                if converted_files:
                    print(f"Converted {len(converted_files)} Insta360 X4 clip(s) to equirectangular.")
            except ImportError as e:
                log.warning("Skipping Insta360 X4 conversion (missing dependency: %s)", e)

        if args.delete:
            mover.delete_originals(project_files)
        else:
            print("Skipping deletion (--no-delete).")
    except Exception:
        log.exception("Import failed")
        raise
    finally:
        finder.cleanup()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
