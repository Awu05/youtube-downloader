"""FFmpeg capture settings and recovery of unfinished recordings."""
from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path

WIDTH, HEIGHT, FPS = 1920, 1080, 30
VIDEO_SIZE = f"{WIDTH}x{HEIGHT}"
SEGMENT_SECONDS = 60
RENDER_DEVICE = Path("/dev/dri/renderD128")
RECORDING = re.compile(r"\d{4}-\d{2}-\d{2}_\d{6}-[a-zA-Z0-9._-]+-[a-f0-9]{8}\.mkv")
SEGMENT = re.compile(r"segment-(\d{6,})\.mkv")
ENCODER_NAMES = {"vaapi": "VAAPI", "nvenc": "NVENC", "cpu": "CPU"}
INVALID_MEDIA = {-1094995529, -541478725}  # FFmpeg invalid-data and EOF error codes
LOG = logging.getLogger(__name__)


def encoder_options(encoder: str) -> tuple[list[str], list[str]]:
    common = ["-b:v", "3200k", "-maxrate", "4200k", "-bufsize", "6400k",
              "-profile:v", "high", "-g", str(2 * FPS), "-bf", "0"]
    if encoder == "vaapi":
        return ["-vaapi_device", str(RENDER_DEVICE)], [
            "-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi", "-rc_mode", "VBR", *common,
        ]
    if encoder == "nvenc":
        return [], ["-c:v", "h264_nvenc", "-pix_fmt", "yuv420p", "-preset", "p4", "-rc", "vbr",
                    "-forced-idr", "1", *common]
    return [], ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "superfast", "-threads:v", "4", *common]


def capture_command(display: str, source: str, encoder: str, folder: Path, seconds: int | None) -> list[str]:
    device, video = encoder_options(encoder)
    args = [
        "ffmpeg", "-hide_banner", "-v", "error", *device,
        "-thread_queue_size", "16", "-f", "x11grab", "-framerate", str(FPS), "-video_size", VIDEO_SIZE,
        "-i", display, "-thread_queue_size", "128", "-f", "pulse", "-i", source,
        "-map", "0:v:0", "-map", "1:a:0", *video, "-r", str(FPS), "-fps_mode", "cfr",
        "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SECONDS})",
        "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
    ]
    if seconds is not None:
        args += ["-t", str(seconds)]
    return [*args, "-f", "segment", "-segment_format", "matroska", "-segment_time", str(SEGMENT_SECONDS),
            "-segment_time_delta", f"{0.5 / FPS:.6f}", "-reset_timestamps", "1",
            "-segment_format_options", "cluster_time_limit=1000:flush_packets=1",
            str(folder / "segment-%06d.mkv")]


def packet_counts(path: Path) -> tuple[int, int]:
    probe = subprocess.run([
        "ffprobe", "-v", "error", "-count_packets", "-show_error",
        "-show_entries", "stream=codec_type,nb_read_packets:error=code", "-of", "json", str(path),
    ], capture_output=True, check=False, timeout=60)
    try:
        result = json.loads(probe.stdout)
        if result.get("error", {}).get("code") in INVALID_MEDIA:
            return 0, 0
        if not probe.returncode and all(
            b"File ended prematurely" in line for line in probe.stderr.splitlines()
        ):
            packets = {"video": 0, "audio": 0}
            for stream in result.get("streams", []):
                kind = stream.get("codec_type")
                if kind in packets:
                    packets[kind] += int(stream.get("nb_read_packets", 0))
            return packets["video"], packets["audio"]
    except (ValueError, TypeError, KeyError):
        pass
    raise OSError(f"Could not verify recording packets in {path.name}.")


class SegmentStore:
    def __init__(self, output: Path):
        self.output = output
        self.staging = output / ".segments"
        self.unverified = output / ".unverified"

    def recoverable(self) -> list[Path]:
        return sorted(path for path in self.staging.glob("*")
                      if RECORDING.fullmatch(path.name + ".mkv") and path.is_dir())

    def publish(self, folder: Path) -> int:
        final = self.output / (folder.name + ".mkv")
        manifest = folder / "segments.ffconcat"
        joined = folder / "joined.tmp"
        publishing_parts = folder / "publish-parts"
        segments = sorted(path for path in folder.glob("segment-*.mkv") if SEGMENT.fullmatch(path.name))
        count = 1
        if not final.is_file():
            playable = {}
            deferred = False
            for path in segments:
                try:
                    packets = packet_counts(path)
                except (OSError, subprocess.SubprocessError):
                    deferred = True
                    LOG.warning("Recording segment %s could not be read. Retained for retry.", path)
                    continue
                if packets[0]:
                    playable[path] = packets
                elif path.stat().st_size:
                    self._retain_unverified(path, f"{folder.name}-{path.name}")
            if not deferred and not publishing_parts.exists() and self._join(playable, manifest, joined):
                joined.replace(final)
            else:
                publishing_parts.touch()
                count = self._publish_parts(folder, playable)
            if deferred:
                raise OSError("Some recording segments could not be read.")
        for path in (*segments, manifest, joined, publishing_parts):
            path.unlink(missing_ok=True)
        folder.rmdir()
        return count

    @staticmethod
    def _join(parts: dict[Path, tuple[int, int]], manifest: Path, joined: Path) -> bool:
        if not parts:
            return False
        manifest.write_text("ffconcat version 1.0\n" + "".join(f"file {p.name}\n" for p in parts), encoding="ascii")
        ffmpeg = subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-y", "-f", "concat", "-safe", "1", "-i", str(manifest),
            "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", "-f", "matroska", str(joined),
        ], stdout=subprocess.DEVNULL, check=False)
        if ffmpeg.returncode:
            return False
        expected = tuple(map(sum, zip(*parts.values())))
        try:
            return packet_counts(joined) == expected
        except (OSError, subprocess.SubprocessError):
            return False

    def _publish_parts(self, folder: Path, parts: dict[Path, tuple[int, int]]) -> int:
        if parts:
            LOG.warning("Could not assemble %s. Saving the readable segments individually.", folder.name)
        prefix, _, suffix = folder.name.rpartition("-")
        failure = None
        for part in parts:
            number = SEGMENT.fullmatch(part.name)[1]
            try:
                part.open("rb").close()
                part.replace(self.output / f"{prefix}-segment-{number}-{suffix}.mkv")
            except OSError as error:
                failure = error
        if failure:
            raise failure
        return len(parts)

    def _retain_unverified(self, path: Path, name: str) -> None:
        self.unverified.mkdir(exist_ok=True)
        path.replace(self.unverified / name)
        LOG.warning("Retained unverified recording data in %s", name)

    def recover_legacy(self) -> int:
        count = 0
        for path in self.output.glob("*.mkv.part"):
            if not RECORDING.fullmatch(path.stem):
                continue
            final = path.with_suffix("")
            if final.is_file():
                path.unlink()
                continue
            try:
                if packet_counts(path)[0]:
                    path.replace(final)
                    count += 1
                elif path.stat().st_size:
                    self._retain_unverified(path, path.stem)
                else:
                    path.unlink()
            except (OSError, subprocess.SubprocessError):
                LOG.exception("Could not recover legacy recording %s", path.name)
        return count
