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
LIVE_MODES = ("now", "full", "range")
TIME_RE = re.compile(r"^\d{1,3}(:\d{1,2}){0,2}$")


def to_seconds(t: str) -> int:
    """'1:02:03' / '02:03' / '45' -> seconds."""
    total = 0
    for part in t.split(":"):
        total = total * 60 + int(part)
    return total


def fmt_secs(s: int) -> str:
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


@dataclass
class LiveOptions:
    mode: str = "now"          # now: from the current moment | full: from broadcast start | range: a segment
    duration: int = 0          # mode "now": stop after this many seconds (0 = until the stream ends)
    start: str = "00:00:00"    # mode "range": offsets from the broadcast start
    end: str = ""
    max_height: int = 0        # 0 = Settings quality, -1 = audio only, else e.g. 1080
    chat: bool = False         # also save the live chat (.live_chat.json)
    stamp: str = ""            # set by validate(); shared by the video and chat file names

    def validate(self) -> "LiveOptions":
        if self.mode not in LIVE_MODES:
            raise ValueError(f"mode must be one of {', '.join(LIVE_MODES)}")
        self.duration = max(0, int(self.duration or 0))
        self.max_height = int(self.max_height or 0)
        self.chat = bool(self.chat)
        self.stamp = time.strftime("%Y-%m-%d %H_%M_%S")
        if self.mode == "range":
            self.start, self.end = (self.start or "0").strip(), (self.end or "").strip()
            if not TIME_RE.match(self.start) or not TIME_RE.match(self.end):
                raise ValueError("time range must be HH:MM:SS")
            if to_seconds(self.end) <= to_seconds(self.start):
                raise ValueError("time range end must be after its start")
        return self

    def describe(self) -> str:
        if self.mode == "range":
            parts = [f"{fmt_secs(to_seconds(self.start))} → {fmt_secs(to_seconds(self.end))}"]
        elif self.mode == "full":
            parts = ["full stream"]
        else:
            d = self.duration
            parts = ["from now" + ((f" · {d // 60} min" if d >= 60 else f" · {d}s") if d else "")]
        parts.append({0: "", -1: "audio only"}.get(self.max_height, f"{self.max_height}p"))
        if self.chat:
            parts.append("chat")
        return " · ".join(p for p in parts if p)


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
    _stop_after: int = 0       # seconds of recording before an automatic stop
    _auto_stopped: bool = False
    _timer_started: bool = False
    _range: tuple[int, int] | None = None   # (start, end) seconds for a time-range clip
    _released: float = 0.0                  # broadcast start (unix time), if known
    _done: bool = False                     # pump thread finished (file finalised, history saved)
    _tag: str = ""                          # unique part of a from-start recording's file name
    position: int | None = None             # from-start: seconds of the broadcast fetched so far
    behind: int | None = None               # from-start: seconds behind the live edge
    _chat_proc: subprocess.Popen | None = None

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
            "position": self.position, "behind": self.behind,
        }

    @property
    def active(self) -> bool:
        return self.status in ACTIVE


# --no-mtime: files are dated when saved here (automatic cleanup ages files by that).
# Files often land on a Windows disk (e.g. a Docker bind mount), where a folder or file name may not
# end in a space or dot, nor contain : ? < > | * ". Channel names like "fxalexg " broke this.
SAFE_NAMES = ["--windows-filenames", "--no-mtime",
              "--replace-in-metadata", "title,channel,uploader,playlist_title", r"^\s+|\s+$", ""]


def ytdlp_command() -> list[str]:
    exe = shutil.which("yt-dlp")
    return ([exe] if exe else [sys.executable, "-m", "yt_dlp"]) + SAFE_NAMES


def live_template(s: Settings, o: LiveOptions | None = None) -> str:
    out = Path(s.output_dir).expanduser()
    suffix = ""
    if o and o.mode in ("full", "range"):
        # yt-dlp only appends a timestamp to live titles when recording from now; from-start titles are
        # bare, so a second full/range recording of the same stream would hit "already downloaded".
        suffix = f" (recorded {o.stamp or time.strftime('%Y-%m-%d %H_%M_%S')})"
    if o and o.mode == "range":   # no ':' so the name is valid on Windows too
        suffix = (f" (clip {fmt_secs(to_seconds(o.start)).replace(':', '.')}-"
                  f"{fmt_secs(to_seconds(o.end)).replace(':', '.')})" + suffix)
    return str(out / "%(channel,uploader|Unknown)s" / f"%(upload_date>%Y-%m-%d)s %(title).150B{suffix} [%(id)s].%(ext)s")


def live_format(s: Settings, o: LiveOptions) -> str:
    if o.max_height == -1:
        return "ba/b"
    if o.max_height > 0:
        h = f"[height<={o.max_height}]"
        return f"bv*{h}+ba/b{h}/bv*+ba/b"
    return "bv*+ba/b" if s.quality in ("", "best") else s.quality


def build_command(url: str, s: Settings, o: LiveOptions | None = None) -> list[str]:
    o = o or LiveOptions(mode="full" if s.live_from_start else "now")
    cmd = ytdlp_command() + [
        url,
        "-f", live_format(s, o),
        "--merge-output-format", s.container,
        "-o", live_template(s, o),
        "--wait-for-video", "15-120",   # if stream is scheduled, wait for it to start
        "--no-playlist",
        "--hls-use-mpegts",             # keeps a playable file even if cut off mid-stream
        "--newline",
        "--no-colors",
        "--print", "before_dl:__META__%(id)s\t%(channel)s\t%(title)s\t%(release_timestamp|)s",
        "--no-quiet",
        "--embed-metadata",
    ]
    if o.max_height == -1:   # YouTube live audio is AAC; name it .m4a, not .mp4
        cmd += ["--remux-video", "aac>m4a/mp4>m4a"]
    if o.mode in ("full", "range"):
        # Range: yt-dlp can't partially download a live-from-start stream, so the manager records from
        # the broadcast start, stops once past the end, then cuts the segment out with ffmpeg.
        cmd.append("--live-from-start")
    if s.cookies_file:
        cmd += ["--cookies", os.path.expanduser(s.cookies_file)]
    return cmd


def build_chat_command(url: str, s: Settings, o: LiveOptions | None = None) -> list[str]:
    """Separate process that saves the live chat (runs alongside the video recording)."""
    cmd = ytdlp_command() + [url, "--skip-download", "--write-subs", "--sub-langs", "live_chat",
                             "-o", live_template(s, o), "--no-playlist", "--no-colors"]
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
    def __init__(self, settings_getter, on_finished=None):
        self._settings = settings_getter
        self._on_finished = on_finished   # called with rec.to_dict() when a job ends (history)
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
    def start(self, url: str, video_id: str = "", title: str = "", channel: str = "",
              opts: LiveOptions | None = None) -> Recording:
        """Record a live stream."""
        s = self._settings()
        opts = (opts or LiveOptions(mode="full" if s.live_from_start else "now")).validate()
        with self._lock:
            if video_id and self.is_recording_video(video_id):
                return next(r for r in self.recordings.values() if r.active and r.video_id == video_id)
            rec = Recording(id=uuid.uuid4().hex[:8], url=url, video_id=video_id, title=title,
                            channel=channel, label=opts.describe())
            rec._stop_after = opts.duration if opts.mode == "now" else 0
            if opts.mode == "range":
                rec._range = (to_seconds(opts.start), to_seconds(opts.end))
            self.recordings[rec.id] = rec
        self._launch(rec, build_command(url, s, opts))
        if opts.mode in ("full", "range") and rec._proc:
            rec._tag = f"(recorded {opts.stamp})"
            threading.Thread(target=self._watch_from_start, args=(rec,), daemon=True).start()
        if opts.chat and rec._proc:
            try:
                rec._chat_proc = subprocess.Popen(build_chat_command(url, s, opts), stdout=subprocess.DEVNULL,
                                                  stderr=subprocess.DEVNULL, **self._popen_kwargs())
                rec.log.append("[chat] saving live chat alongside the recording")
            except OSError as e:
                rec.log.append(f"[chat] could not start: {e}")
        return rec

    @staticmethod
    def _popen_kwargs() -> dict:
        return {"start_new_session": True} if os.name != "nt" else {
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}

    @staticmethod
    def _interrupt(proc: subprocess.Popen) -> None:
        """SIGINT lets yt-dlp/ffmpeg finalise the file cleanly."""
        try:
            if os.name == "nt":
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(proc.pid, signal.SIGINT)
        except (ProcessLookupError, OSError):
            pass

    def _auto_stop(self, rec: Recording, reason: str = "") -> None:
        if rec.active:
            rec.log.append(f"[ytrec] {reason or f'time limit of {rec._stop_after // 60} min reached'}; stopping")
            rec._auto_stopped = True
            self.stop(rec.id)

    def _watch_from_start(self, rec: Recording) -> None:
        """Track a from-start recording's position in the broadcast: shows catch-up progress,
        and for a time range, stops once every stream has been fetched past the range end.

        yt-dlp keeps '<file>.f<format>.<ext>.ytdl' state files with the current fragment index;
        YouTube live fragments are a fixed length, estimated from the broadcast's age.
        """
        import json
        end = rec._range[1] + 10 if rec._range else None   # slack so the cut has data to land on
        spf = 0.0
        while rec._proc.poll() is None:
            time.sleep(3)
            if not rec.video_id:
                continue
            folder = Path(rec.output_file).parent if rec.output_file else None
            if not folder or not folder.is_dir():
                continue
            states = [p for p in folder.glob("*.ytdl") if f"[{rec.video_id}]" in p.name and rec._tag in p.name]
            idx, count = [], 0
            for p in states:
                try:
                    d = json.loads(p.read_text())["downloader"]
                    idx.append(d["current_fragment"]["index"])
                    count = max(count, d.get("fragment_count") or 0)
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            if not idx:
                continue
            if not spf:   # fragment length, measured once: broadcast age / fragments available
                spf = (time.time() - rec._released) / count if rec._released and count else 5.0
                if not 0.5 <= spf <= 10:
                    spf = 5.0
            rec.position = int(min(idx) * spf)
            edge = time.time() - rec._released if rec._released else max(count, max(idx)) * spf
            rec.behind = max(0, int(edge - rec.position))
            if end is not None and rec.position >= end:
                self._auto_stop(rec, f"reached {fmt_secs(rec._range[1])}")
                return

    def _finalise_chat(self, rec: Recording) -> None:
        """An interrupted chat download is left as '.live_chat.json.part' (+ '-FragN' scraps).
        Every line is a complete JSON object, so just give it its final name."""
        if not rec.video_id:
            return
        tag = f"[{rec.video_id}]"
        for p in Path(self._settings().output_dir).expanduser().rglob("*.live_chat.json.part*"):
            if tag not in p.name:
                continue
            if p.name.endswith(".part"):
                final = p.with_name(p.name[:-5])
                if not final.exists():
                    p.replace(final)
                    rec.log.append(f"[chat] saved {final.name}")
            else:
                p.unlink(missing_ok=True)

    def _cut_range(self, rec: Recording) -> None:
        """Trim a from-start recording down to the requested range (stream copy, no re-encode)."""
        src = Path(rec.output_file) if rec.output_file else None
        if not src or not src.exists():
            stem = f"[{rec.video_id}]"
            found = [p for p in Path(self._settings().output_dir).expanduser().rglob("*")
                     if stem in p.name and "(clip " in p.name and p.suffix not in (".part", ".ytdl")]
            src = max(found, key=lambda p: p.stat().st_mtime) if found else None
        if not src or not src.exists():
            rec.log.append("[ytrec] nothing was recorded to cut")
            return
        start, end = rec._range
        tmp = src.with_name(src.stem + ".cut" + src.suffix)
        rec.status = "processing"
        rec.log.append(f"[ytrec] cutting {fmt_secs(start)} → {fmt_secs(end)}")
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(start), "-to", str(end), "-i", str(src),
                            "-map", "0", "-c", "copy", str(tmp)], capture_output=True, text=True)
        if r.returncode == 0 and tmp.exists() and tmp.stat().st_size > 0:
            tmp.replace(src)
            rec.output_file = str(src)
            rec.size = f"{src.stat().st_size / 1048576:.1f}MiB"
        else:
            tmp.unlink(missing_ok=True)
            rec.log.append(f"[ytrec] cut failed, kept the full recording: {r.stderr.strip()[-300:]}")

    def download(self, url: str, opts: DownloadOptions | None = None) -> Recording:
        """Download a regular video / playlist, as video or audio only."""
        opts = (opts or DownloadOptions()).validate()
        rec = Recording(id=uuid.uuid4().hex[:8], url=url, kind="download", label=describe(opts))
        with self._lock:
            self.recordings[rec.id] = rec
        return self._launch(rec, build_download_command(url, self._settings(), opts, rec.id))

    def _launch(self, rec: Recording, cmd: list[str]) -> Recording:
        Path(self._settings().output_dir).expanduser().mkdir(parents=True, exist_ok=True)
        try:
            rec._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         text=True, bufsize=1, errors="replace", **self._popen_kwargs())
        except OSError as e:
            rec.status, rec.ended_at = "failed", time.time()
            rec.log.append(f"failed to launch yt-dlp: {e}")
            self._finished(rec)
            return rec
        threading.Thread(target=self._pump, args=(rec,), daemon=True).start()
        return rec

    def stop(self, rid: str) -> bool:
        rec = self.recordings.get(rid)
        if not rec or not rec.active or not rec._proc:
            return False
        rec._stop_requested = True
        self._interrupt(rec._proc)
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
                parts = line[8:].split("\t", 3) + ["", "", "", ""]
                rec.video_id, rec.channel, rec.title = (parts[0] or rec.video_id,
                                                        parts[1] or rec.channel, parts[2] or rec.title)
                if parts[3].strip().isdigit():
                    rec._released = float(parts[3])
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
                if rec._stop_after and not rec._timer_started:
                    # count the time limit from when data actually starts flowing, not while waiting
                    rec._timer_started = True
                    t = threading.Timer(rec._stop_after, self._auto_stop, args=(rec,))
                    t.daemon = True
                    t.start()
                rec.status = "recording"
                if m := re.search(r"size=\s*(\S+)", line):
                    rec.size = m.group(1)
                elif m := PROGRESS_RE.search(line):
                    rec.size = m.group("size") or rec.size
                    rec.speed = m.group("speed") or rec.speed
                if m := re.search(r"bitrate=\s*(\S+)", line):
                    rec.speed = m.group(1)
        rec.return_code = proc.wait()
        if rec._chat_proc and rec._chat_proc.poll() is None:
            self._interrupt(rec._chat_proc)
            try:
                rec._chat_proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                rec._chat_proc.terminate()
        if rec.kind == "live" and rec.output_file and not Path(rec.output_file).exists():
            # an interrupted from-start recording only logs the per-format file (….f140.mkv),
            # which is deleted once yt-dlp merges it into the final file
            base = re.sub(r"\.f\d+\.\w+$", "", rec.output_file)
            exts = [self._settings().container, "mkv", "mp4", "webm", "m4a", "ts", "mp3", "opus"]
            merged = next((Path(f"{base}.{e}") for e in dict.fromkeys(exts) if Path(f"{base}.{e}").is_file()), None)
            if merged:
                rec.output_file = str(merged)
        if rec.output_file and re.search(r"\.f\d+\.\w+$", rec.output_file):
            # stopped before yt-dlp merged video + audio: don't offer a video-only/audio-only piece
            # as "the" file (auto-download would send it); the pieces stay under Files on server
            rec.log.append("[ytrec] stopped before video and audio were merged; partial files kept on the server")
            rec.output_file = ""
        if rec._chat_proc:
            self._finalise_chat(rec)
        if rec._range:
            self._cut_range(rec)
        if rec.kind == "download":
            shutil.rmtree(Path(self._settings().output_dir).expanduser() / ".tmp" / rec.id, ignore_errors=True)
            if rec.return_code == 0:
                rec.progress = 100.0
        rec.ended_at = time.time()
        if rec._auto_stopped:
            rec.status = "finished"
        elif rec._stop_requested:
            rec.status = "stopped"
        elif rec.return_code == 0:
            rec.status = "finished"
        elif rec.kind == "live" and self._ended_cleanly(rec):
            # When a stream ends yt-dlp may exit non-zero ("Video is no longer live ... giving up")
            # even though it merged and saved the complete file.
            rec.status = "finished"
            rec.log.append(f"[ytrec] yt-dlp exited with code {rec.return_code}, but the recording was saved")
        else:
            rec.status = "failed"
        self._finished(rec)

    def _finished(self, rec: Recording) -> None:
        if self._on_finished:
            try:
                self._on_finished(rec.to_dict())
            except Exception as e:  # history must never break a recording
                rec.log.append(f"[ytrec] could not save to history: {e}")
        rec._done = True

    @staticmethod
    def _ended_cleanly(rec: Recording) -> bool:
        """Non-zero exit, but the stream had ended and yt-dlp merged a real output file."""
        f = Path(rec.output_file) if rec.output_file else None
        if not f or not f.is_file() or f.stat().st_size == 0 or re.search(r"\.f\d+\.\w+$", f.name):
            return False   # nothing, or only an unmerged per-format file
        lines = list(rec.log)
        ended = any("no longer live" in line or "live event has ended" in line.lower() for line in lines)
        return ended and not any(line.startswith("ERROR:") for line in lines)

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
