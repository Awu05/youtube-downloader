"""Recording jobs: each one is a yt-dlp subprocess writing a live stream to disk."""
from __future__ import annotations

import collections
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .config import Settings

PROGRESS_RE = re.compile(r"\[download\]\s+(?P<size>[\d.]+\s*\w+iB)?.*?(?:at\s+(?P<speed>[\d.]+\s*\w+iB/s))?")
DEST_RE = re.compile(r"(?:Destination|Merging formats into|Writing video to):\s*\"?(?P<path>.+?)\"?$")
MOVE_RE = re.compile(r'\[MoveFiles\] Moving file ".+?" to "(?P<path>.+)"$')
DONE_RE = re.compile(r"\[download\]\s+(?P<path>.+?) has already been downloaded")
PCT_RE = re.compile(r"\[download\]\s+(?P<pct>[\d.]+)%(?:\s+of\s+~?\s*(?P<total>[\d.]+\s*\w+iB))?"
                    r"(?:.*?at\s+(?P<speed>[\d.]+\s*\w+iB/s))?(?:.*?ETA\s+(?P<eta>[\d:]+))?")
ITEM_RE = re.compile(r"\[download\] Downloading item (?P<n>\d+) of (?P<total>\d+)")

ACTIVE = ("starting", "waiting", "recording", "downloading", "processing")
VIDEO_FORMATS = ("mp4", "mkv", "webm")
AUDIO_FORMATS = ("mp3", "m4a", "opus", "flac", "wav")


@dataclass
class DownloadOptions:
    mode: str = "video"        # video | audio
    format: str = "mp4"        # container (video) or codec (audio)
    max_height: int = 0        # 0 = best; e.g. 1080, 720
    audio_quality: str = "0"   # yt-dlp VBR scale 0 (best)–10, or bitrate like "192K"
    playlist: bool = False     # download whole playlist if URL is one
    subtitles: bool = False
    thumbnail: bool = True

    def validate(self) -> "DownloadOptions":
        if self.mode not in ("video", "audio"):
            raise ValueError("mode must be 'video' or 'audio'")
        allowed = VIDEO_FORMATS if self.mode == "video" else AUDIO_FORMATS
        if self.format not in allowed:
            raise ValueError(f"format for {self.mode} must be one of {', '.join(allowed)}")
        self.max_height = int(self.max_height or 0)
        return self


@dataclass
class Recording:
    id: str
    url: str
    video_id: str = ""
    title: str = ""
    channel: str = ""
    status: str = "starting"   # starting | waiting | recording | finished | stopped | failed
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    output_file: str = ""
    size: str = ""
    speed: str = ""
    return_code: int | None = None
    log: collections.deque = field(default_factory=lambda: collections.deque(maxlen=200))
    kind: str = "live"         # live | download
    label: str = ""            # e.g. "MP3 audio", "MP4 1080p"
    progress: float | None = None
    eta: str = ""
    item: str = ""             # "3/12" for playlists
    _proc: subprocess.Popen | None = None
    _stop_requested: bool = False

    def to_dict(self) -> dict:
        end = self.ended_at or time.time()
        return {
            "id": self.id, "url": self.url, "video_id": self.video_id,
            "title": self.title, "channel": self.channel, "status": self.status,
            "started_at": self.started_at, "ended_at": self.ended_at,
            "duration": int(end - self.started_at), "output_file": self.output_file,
            "size": self.size, "speed": self.speed, "return_code": self.return_code,
            "log_tail": list(self.log)[-15:], "kind": self.kind, "label": self.label,
            "progress": self.progress, "eta": self.eta, "item": self.item,
        }

    @property
    def active(self) -> bool:
        return self.status in ACTIVE


def ytdlp_command() -> list[str]:
    exe = shutil.which("yt-dlp")
    return [exe] if exe else [sys.executable, "-m", "yt_dlp"]


def build_command(url: str, s: Settings) -> list[str]:
    out = Path(s.output_dir).expanduser()
    template = str(out / "%(channel,uploader|Unknown)s" / "%(upload_date>%Y-%m-%d)s %(title).150B [%(id)s].%(ext)s")
    cmd = ytdlp_command() + [
        url,
        "-f", s.quality,
        "--merge-output-format", s.container,
        "-o", template,
        "--wait-for-video", "15-120",   # if stream is scheduled, wait for it to start
        "--no-playlist",
        "--hls-use-mpegts",             # keeps a playable file even if cut off mid-stream
        "--newline",
        "--no-colors",
        "--print", "before_dl:__META__%(id)s\t%(channel)s\t%(title)s",
        "--no-quiet",
        "--embed-metadata",
    ]
    if s.live_from_start:
        cmd.append("--live-from-start")
    if s.cookies_file:
        cmd += ["--cookies", os.path.expanduser(s.cookies_file)]
    return cmd


def build_download_command(url: str, s: Settings, o: DownloadOptions, job_id: str = "job") -> list[str]:
    """Command for a regular (non-live) video, playlist, or audio-only download."""
    out = Path(s.output_dir).expanduser() / "downloads" / ("audio" if o.mode == "audio" else "video")
    name = "%(title).150B [%(id)s].%(ext)s"
    template = ("%(playlist_title,channel,uploader|Unknown)s/%(playlist_index|)s%(playlist_index& - |)s"
                + name) if o.playlist else name
    cmd = ytdlp_command() + [
        url, "-o", template, "--newline",
        # per-job scratch dir so parallel jobs for the same video never collide
        "-P", f"home:{out}",
        "-P", f"temp:{Path(s.output_dir).expanduser() / '.tmp' / job_id}", "--no-colors", "--no-quiet", "--embed-metadata",
        "--print", "before_dl:__META__%(id)s\t%(channel,uploader|)s\t%(title)s",
        "--yes-playlist" if o.playlist else "--no-playlist",
        "--ignore-errors" if o.playlist else "--abort-on-error",
    ]
    h = f"[height<={o.max_height}]" if o.max_height else ""
    if o.mode == "audio":
        cmd += ["-f", "ba/b", "-x", "--audio-format", o.format, "--audio-quality", o.audio_quality]
    else:
        if o.format == "mp4":   # prefer H.264/AAC so the file plays everywhere
            fmt = f"bv*{h}[vcodec^=avc]+ba[ext=m4a]/bv*{h}+ba/b{h}/b"
        elif o.format == "webm":
            fmt = f"bv*{h}[ext=webm]+ba[ext=webm]/bv*{h}+ba/b{h}/b"
        else:
            fmt = f"bv*{h}+ba/b{h}/b"
        cmd += ["-f", fmt, "--merge-output-format", o.format]
        if o.format != "webm":   # guarantee the container even when no merge happens
            cmd += ["--remux-video", o.format]
        if o.subtitles:
            cmd += ["--write-subs", "--sub-langs", "en.*,-live_chat", "--embed-subs"]
    if o.thumbnail and o.format not in ("wav", "webm"):
        cmd.append("--embed-thumbnail")
    if s.cookies_file:
        cmd += ["--cookies", os.path.expanduser(s.cookies_file)]
    return cmd


def describe(o: DownloadOptions) -> str:
    if o.mode == "audio":
        return f"{o.format.upper()} audio"
    return f"{o.format.upper()} {f'{o.max_height}p' if o.max_height else 'best'}"


class RecordingManager:
    def __init__(self, settings_getter):
        self._settings = settings_getter
        self._lock = threading.Lock()
        self.recordings: dict[str, Recording] = {}

    # -- queries --------------------------------------------------------
    def list(self) -> list[Recording]:
        with self._lock:
            return sorted(self.recordings.values(), key=lambda r: r.started_at, reverse=True)

    def get(self, rid: str) -> Recording | None:
        return self.recordings.get(rid)

    def is_recording_video(self, video_id: str) -> bool:
        return any(r.active and r.video_id == video_id for r in self.recordings.values())

    # -- control ----------------------------------------------------------
    def start(self, url: str, video_id: str = "", title: str = "", channel: str = "") -> Recording:
        """Record a live stream."""
        with self._lock:
            if video_id and self.is_recording_video(video_id):
                return next(r for r in self.recordings.values() if r.active and r.video_id == video_id)
            rec = Recording(id=uuid.uuid4().hex[:8], url=url, video_id=video_id, title=title,
                            channel=channel, label="live")
            self.recordings[rec.id] = rec
        return self._launch(rec, build_command(url, self._settings()))

    def download(self, url: str, opts: DownloadOptions | None = None) -> Recording:
        """Download a regular video / playlist, as video or audio only."""
        opts = (opts or DownloadOptions()).validate()
        rec = Recording(id=uuid.uuid4().hex[:8], url=url, kind="download", label=describe(opts))
        with self._lock:
            self.recordings[rec.id] = rec
        return self._launch(rec, build_download_command(url, self._settings(), opts, rec.id))

    def _launch(self, rec: Recording, cmd: list[str]) -> Recording:
        Path(self._settings().output_dir).expanduser().mkdir(parents=True, exist_ok=True)
        kwargs = {"start_new_session": True} if os.name != "nt" else {
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        try:
            rec._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         text=True, bufsize=1, errors="replace", **kwargs)
        except OSError as e:
            rec.status, rec.ended_at = "failed", time.time()
            rec.log.append(f"failed to launch yt-dlp: {e}")
            return rec
        threading.Thread(target=self._pump, args=(rec,), daemon=True).start()
        return rec

    def stop(self, rid: str) -> bool:
        rec = self.recordings.get(rid)
        if not rec or not rec.active or not rec._proc:
            return False
        rec._stop_requested = True
        # SIGINT lets yt-dlp/ffmpeg finalise the file cleanly.
        try:
            if os.name == "nt":
                rec._proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(rec._proc.pid, signal.SIGINT)
        except ProcessLookupError:
            pass
        threading.Thread(target=self._kill_later, args=(rec,), daemon=True).start()
        return True

    def stop_all(self) -> None:
        for r in list(self.recordings.values()):
            self.stop(r.id)

    def remove(self, rid: str) -> bool:
        with self._lock:
            rec = self.recordings.get(rid)
            if rec and not rec.active:
                del self.recordings[rid]
                return True
        return False

    # -- internals --------------------------------------------------------
    def _kill_later(self, rec: Recording, grace: float = 20) -> None:
        try:
            rec._proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            rec.log.append("did not exit after SIGINT; terminating")
            rec._proc.terminate()

    def _pump(self, rec: Recording) -> None:
        proc = rec._proc
        for raw in proc.stdout:
            line = raw.rstrip()
            if not line:
                continue
            if line.startswith("__META__"):
                parts = line[8:].split("\t", 2) + ["", "", ""]
                rec.video_id, rec.channel, rec.title = (parts[0] or rec.video_id,
                                                        parts[1] or rec.channel, parts[2] or rec.title)
                continue
            rec.log.append(line)
            if rec.kind == "download":
                self._parse_download(rec, line)
                continue
            low = line.lower()
            if "waiting for" in low or ("remaining" in low and "wait" in low):
                rec.status = "waiting"
            if m := DEST_RE.search(line):
                rec.output_file = m.group("path")
                rec.status = "recording"
            if line.startswith("[download]") or line.startswith("frame=") or "size=" in line:
                rec.status = "recording"
                if m := re.search(r"size=\s*(\S+)", line):
                    rec.size = m.group(1)
                elif m := PROGRESS_RE.search(line):
                    rec.size = m.group("size") or rec.size
                    rec.speed = m.group("speed") or rec.speed
                if m := re.search(r"bitrate=\s*(\S+)", line):
                    rec.speed = m.group(1)
        rec.return_code = proc.wait()
        if rec.kind == "download":
            shutil.rmtree(Path(self._settings().output_dir).expanduser() / ".tmp" / rec.id, ignore_errors=True)
            if rec.return_code == 0:
                rec.progress = 100.0
        rec.ended_at = time.time()
        if rec._stop_requested:
            rec.status = "stopped"
        elif rec.return_code == 0:
            rec.status = "finished"
        else:
            rec.status = "failed"

    @staticmethod
    def _parse_download(rec: Recording, line: str) -> None:
        if m := ITEM_RE.search(line):
            rec.item = f"{m['n']}/{m['total']}"
        if m := MOVE_RE.search(line):
            rec.output_file = m["path"]
        elif m := DONE_RE.search(line):
            rec.output_file, rec.progress = m["path"], 100.0
        elif m := DEST_RE.search(line):
            rec.output_file = m["path"]
        if m := PCT_RE.search(line):
            rec.status = "downloading"
            rec.progress = float(m["pct"])
            rec.size = m["total"] or rec.size
            rec.speed = m["speed"] or rec.speed
            rec.eta = m["eta"] or ""
        elif line.startswith(("[Merger]", "[VideoRemuxer]", "[ExtractAudio]", "[EmbedThumbnail]", "[Metadata]",
                              "[VideoConvertor]", "[FixupM3u8]")):
            rec.status = "processing"
        elif rec.status == "starting" and line.startswith("[download]"):
            rec.status = "downloading"
