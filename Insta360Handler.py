import os
import re
import time
from pathlib import Path
from tqdm import tqdm
from colorama import Fore
import insta360_rs


class Insta360Handler:
    # Matches Insta360 X4 filenames like VID_20260315_123456_00_001.insv
    FILENAME_PATTERN = re.compile(
        r"^VID_(\d{8})_(\d{6})_(\d{2})_(\d+)\.insv$", re.IGNORECASE
    )
    DEFAULT_SCRATCH_MASKS = (
        Path(__file__).resolve().parent / "masks" / "x4_guard_stream0.png",
        Path(__file__).resolve().parent / "masks" / "x4_guard_stream1.png",
    )

    def __init__(
        self,
        quality: int = 90,  # Video export quality (1-100; higher = better quality, 90 is near-lossless)
        stabilization: insta360_rs.Stabilization = insta360_rs.Stabilization.FLOW_STATE,  # Stabilization mode (FLOW_STATE, DIRECTION_LOCK, or OFF)
        seam_mode: insta360_rs.SeamMode = insta360_rs.SeamMode.OPTICAL_FLOW,  # Stitch seam mode (OPTICAL_FLOW, AI, DYNAMIC, or FIXED)
        backend: insta360_rs.ProcessingBackend = insta360_rs.ProcessingBackend.GPU,  # Compute backend (AUTO, GPU via Metal, or CPU)
        acceleration: insta360_rs.MediaAcceleration = insta360_rs.MediaAcceleration.HARDWARE,  # Video encoder acceleration (AUTO, HARDWARE/VideoToolbox, or SOFTWARE)
        width: int | None = 1920,  # Output equirectangular width in pixels (must be paired with height, or None for source resolution)
        height: int | None = 960,  # Output equirectangular height in pixels (2:1 equirectangular with width, or None for source resolution)
        scratch_masks: tuple[str | Path | None, str | Path | None] | None = None,  # Optional (stream0, stream1) fisheye scratch masks
        delete_raw_after_convert: bool = False,  # Remove local raw .insv files once equirectangular output succeeds
    ):
        self.quality = quality
        self.stabilization = stabilization
        self.seam_mode = seam_mode
        self.backend = backend
        self.acceleration = acceleration
        self.width = width
        self.height = height
        self.scratch_masks = (
            self.default_scratch_masks() if scratch_masks is None else scratch_masks
        )
        self.delete_raw_after_convert = delete_raw_after_convert

    # ------------------------------------------------------------------
    # High-Level Pipeline
    # ------------------------------------------------------------------

    def process_footage(self, footage_list: list) -> list[str]:
        # Gather local paths of copied .insv files and exit early if none exist
        insv_paths = self.collect_insv_destinations(footage_list)
        if not insv_paths:
            return []

        # Group dual-track or paired lens files into logical clips
        clips = self.group_insv_clips(insv_paths)
        self.total_clips = len(clips)
        print(Fore.LIGHTBLUE_EX + f"\nProcessing {self.total_clips} Insta360 X4 clip(s)...")

        outputs: list[str] = []
        for index, clip_paths in enumerate(clips, start=1):
            self.current_clip = index
            outputs.append(self.process_single_clip(clip_paths))
        return outputs

    def process_single_clip(self, clip_paths: list[str]) -> str:
        # Stitch and stabilize the .insv clip in one pass via insta360_rs
        output_path = self.build_equirect_output_path(clip_paths[0])
        self.export_equirectangular(clip_paths, output_path)

        # Remove local raw .insv files only if the output file was created
        if self.delete_raw_after_convert and os.path.exists(output_path):
            self.cleanup_raw_files(clip_paths)

        return output_path

    # ------------------------------------------------------------------
    # Discovery & Clip Pairing
    # ------------------------------------------------------------------

    @staticmethod
    def is_insv(footage) -> bool:
        return getattr(footage, "type", "").lower() == ".insv"

    def collect_insv_destinations(self, footage_list: list) -> list[str]:
        return [f.destination for f in footage_list if self.is_insv(f) and f.destination]

    @classmethod
    def parse_clip_metadata(cls, insv_path: str) -> tuple[str, str] | None:
        match = cls.FILENAME_PATTERN.match(Path(insv_path).name)
        if not match:
            return None

        date_str, time_str, lens_id, clip_num = match.groups()
        return f"{date_str}_{time_str}_{clip_num}", lens_id

    def group_insv_clips(self, insv_paths: list[str]) -> list[list[str]]:
        grouped: dict[str, dict[str, str]] = {}
        ungrouped: list[list[str]] = []

        # Bucket each .insv file by its clip timestamp/ID and lens ID ("00" front, "10" back)
        for path in sorted(insv_paths):
            parsed = self.parse_clip_metadata(path)
            if not parsed:
                ungrouped.append([path])
                continue
            clip_key, lens_id = parsed
            grouped.setdefault(clip_key, {})[lens_id] = path

        # Pair matching "00" + "10" lens files together; keep single-file clips as 1-element lists
        clips: list[list[str]] = []
        for clip_key in sorted(grouped.keys()):
            lenses = grouped[clip_key]
            if "00" in lenses and "10" in lenses:
                clips.append([lenses["00"], lenses["10"]])
            else:
                clips.extend([lenses[lens_id]] for lens_id in sorted(lenses.keys()))

        # Append any files whose names didn't match the standard X4 pattern as standalone clips
        clips.extend(ungrouped)
        return clips

    @classmethod
    def find_lrv_companion(cls, insv_location: str) -> str | None:
        p = Path(insv_location)
        match = cls.FILENAME_PATTERN.match(p.name)
        if not match:
            return None

        date_str, time_str, lens_id, clip_num = match.groups()
        lrv_lens = "01" if lens_id == "00" else "11"
        lrv_path = p.with_name(f"LRV_{date_str}_{time_str}_{lrv_lens}_{clip_num}.lrv")
        return str(lrv_path) if lrv_path.exists() else None

    # ------------------------------------------------------------------
    # Stitching & Stabilization (insta360_rs)
    # ------------------------------------------------------------------

    @classmethod
    def build_equirect_output_path(cls, primary_insv_path: str) -> str:
        p = Path(primary_insv_path)
        match = cls.FILENAME_PATTERN.match(p.name)

        # Format as YYYYMMDD_HHMMSS_<clip_num>_Insta360.mp4 so it sorts chronologically
        if match:
            date_str, time_str, _, clip_num = match.groups()
            return str(p.with_name(f"{date_str}_{time_str}_{clip_num}_Insta360.mp4"))

        # Fallback if the .insv filename doesn't match the standard X4 pattern
        stem = re.sub(r"_(00|10)_", "_", p.stem)
        return str(p.with_name(f"{stem}_Insta360.mp4"))

    @classmethod
    def default_scratch_masks(cls) -> tuple[str | None, str | None] | None:
        masks = tuple(str(p) if p.exists() else None for p in cls.DEFAULT_SCRATCH_MASKS)
        return (masks[0], masks[1]) if any(masks) else None

    def build_stitch_config(self) -> insta360_rs.StitchConfig:
        return insta360_rs.StitchConfig(
            stabilization=self.stabilization,
            seam_mode=self.seam_mode,
            lens_accessory=insta360_rs.LensAccessory.NONE,
            backend=self.backend,
            width=self.width,
            height=self.height,
            scratch_masks=self.scratch_masks,
        )

    def get_bar_format(self, output_name: str) -> str:
        current = getattr(self, "current_clip", 1)
        total = getattr(self, "total_clips", 1)
        return (
            f"({current:03d}/{total:03d})\t"
            + Fore.LIGHTBLUE_EX + "{percentage:3.0f}%"
            + Fore.WHITE + " |{bar:30}| "
            + Fore.LIGHTBLACK_EX + f"{output_name}"
        )

    @staticmethod
    def format_backend_report(backend) -> str:
        if backend is None:
            return "unknown"
        parts = [f"selected={backend.selected} (requested={backend.requested})"]
        if backend.adapter is not None:
            parts.append(f"adapter={backend.adapter.name} ({backend.adapter.backend})")
        if backend.fallback is not None:
            parts.append(
                f"fallback={backend.fallback.code} [{backend.fallback.stage}]: {backend.fallback.message}"
            )
        return ", ".join(parts)

    def export_equirectangular(self, clip_paths: list[str], output_path: str) -> str:
        clip_input = clip_paths[0] if len(clip_paths) == 1 else clip_paths
        config = self.build_stitch_config()
        bar_format = self.get_bar_format(Path(output_path).name)

        # Start async export job so we can poll progress for the tqdm bar
        job = insta360_rs.start_export_video(
            clip_input,
            output_path,
            config=config,
            quality=self.quality,
            audio=insta360_rs.AudioPolicy.COPY,
            acceleration=self.acceleration,
        )

        # Poll ExportJob progress until rendering completes
        last_pct = 0.0
        with tqdm(
            total=100.0,
            bar_format=bar_format,
            colour="blue",
            ascii="▓▒░",
        ) as progress:
            while not job.is_finished():
                prog = job.progress()
                if prog is not None and prog.total and prog.total > 0:
                    pct = min(100.0, (prog.completed / prog.total) * 100.0)
                    delta = max(0.0, pct - last_pct)
                    if delta > 0:
                        progress.update(delta)
                        last_pct = pct
                time.sleep(0.1)

            # Wait on the job to surface any export errors, then top off the progress bar
            result = job.wait()
            if last_pct < 100.0:
                progress.update(100.0 - last_pct)

        print("Backend:", self.format_backend_report(result.backend))
        return output_path

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    @staticmethod
    def cleanup_raw_files(clip_paths: list[str]) -> None:
        for raw_path in clip_paths:
            if os.path.exists(raw_path):
                os.remove(raw_path)
