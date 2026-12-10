"""Standalone Zoom recorder with a browser and capture running on the server."""
from __future__ import annotations

import hmac
import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from queue import Queue
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

from flask import Flask, Response, jsonify, render_template, request, send_file

from .auth import init_auth
from .zoom_browser import ZOOM_HOST, DevToolsPipe, JoinOptions
from .zoom_capture import (
    ENCODER_NAMES, FPS, HEIGHT, RECORDING, RENDER_DEVICE, VIDEO_SIZE, WIDTH,
    SegmentStore, capture_command, encoder_options,
)
from .zoom_schedule import LATE_WINDOW, JoinSchedule, ScheduledJoin

DISPLAY = ":99"
SINK = "zoom_output"
MIC = "zoom_microphone"
STALL_SECONDS = 20
ZOOM_PATH = re.compile(r"/(?:(?:j|w|wc/join)/([0-9]{9,11})|my/([a-zA-Z0-9._-]{1,100}))/?")
KEYS = {
    "Return", "Tab", "shift+Tab", "Escape", "BackSpace", "Delete", "Left", "Right",
    "Up", "Down", "Home", "End", "Page_Up", "Page_Down", "ctrl+a",
    "alt+Left",  # browser Back; the kiosk window has no toolbar
}
LOG = logging.getLogger(__name__)
SIGNIN_URL = "https://zoom.us/signin"
SIGNED_IN_MARKER = "ytrec-signed-in"
SIGNED_IN_WARNING = "Sign in to Zoom before your signed-in joins run, or they will stop at Zoom's sign-in page."


class ServiceError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def parse_invite(value: str) -> tuple[str, str]:
    if not isinstance(value, str) or len(value) > 4096:
        raise ServiceError("Paste a direct Zoom meeting invite.")
    try:
        url = urlsplit(value.strip())
        host = url.hostname or ""
    except ValueError:
        raise ServiceError("Paste a direct Zoom meeting invite.") from None
    path = ZOOM_PATH.fullmatch(url.path)
    if url.scheme != "https" or not ZOOM_HOST.fullmatch(host) or url.netloc.lower() != host or not path:
        raise ServiceError("Paste a direct Zoom meeting or webinar join link.")
    return urlunsplit(("https", host, url.path, url.query, "")), path[1] or path[2]


def join_options(data: dict) -> JoinOptions:
    name = data.get("name", "")
    passcode = data.get("passcode", "")
    if (not isinstance(name, str) or not isinstance(passcode, str) or len(name) > 64 or len(passcode) > 128
            or any(ord(char) < 32 for char in name + passcode)):
        raise ServiceError("Enter a valid display name and meeting passcode.")
    record = data.get("record", False) is True
    if record and data.get("permission") is not True:
        raise ServiceError("Confirm that you have permission to record.")
    return JoinOptions(name.strip() or "Meeting Recorder", passcode, record, data.get("signed_in", False) is True)


def check_join_time(at) -> None:
    if type(at) not in (int, float) or not time.time() < at < 253402300799:
        raise ServiceError("Choose a future join time.")


@dataclass
class Capture:
    process: subprocess.Popen
    folder: Path
    started_at: float
    deadline: float | None
    encoder: str
    last_progress: float = field(default_factory=time.monotonic)
    last_write: tuple[str, int] | None = None


@dataclass
class Meeting:
    id: str
    name: str
    launch_dir: tempfile.TemporaryDirectory
    browser: subprocess.Popen
    capture: Capture | None = None
    devtools: DevToolsPipe | None = None
    auto_join: JoinOptions | None = None
    join_status: str = ""
    saved_profile: bool = False
    signing_in: bool = False
    stopped_at_signin: bool = False


class ZoomRecorder:
    def __init__(self, output: Path, runtime: Path, desktop_failed: Callable[[], None] | None = None,
                 config_dir: Path | None = None):
        self.output = output.resolve()
        self.output.mkdir(parents=True, exist_ok=True)
        self.runtime = runtime
        self.desktop_failed = desktop_failed
        self.encoder = os.environ.get("ZOOM_ENCODER", "auto").strip().lower()
        if self.encoder != "auto" and self.encoder not in ENCODER_NAMES:
            raise ValueError("ZOOM_ENCODER must be auto, vaapi, nvenc, or cpu.")
        self.env = {k: v for k, v in os.environ.items() if k not in {"YTREC_PASSWORD", "YTREC_SECRET"}}
        self.env.update(DISPLAY=DISPLAY, XDG_RUNTIME_DIR=str(runtime), PULSE_SINK=SINK,
                        PULSE_SOURCE=MIC)
        self.desktop: list[subprocess.Popen] = []
        self.meeting: Meeting | None = None
        self.notice = ""
        self.schedule_notice = ""
        self.schedule = JoinSchedule((config_dir or runtime) / "zoom-schedule.json")
        self.profile_dir = (config_dir or runtime) / "zoom-profile"
        self.lock = threading.Lock()
        self.shutdown = threading.Event()
        self.watchdog: threading.Thread | None = None
        self.store = SegmentStore(self.output)
        self.jobs: Queue[Path | None] = Queue()
        self.saving = 0
        self.files_version = str(time.time_ns())

    def _spawn(self, args: list[str], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL) -> subprocess.Popen:
        return subprocess.Popen(args, env=self.env, stdin=stdin, stdout=subprocess.DEVNULL,
                                stderr=stderr, start_new_session=True)

    def _run(self, args: list[str], timeout: float = 4, input_data: bytes | None = None) -> bytes:
        return subprocess.run(args, env=self.env, check=True, capture_output=True, timeout=timeout,
                              input=input_data).stdout

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                return
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                continue
            return

    def _wait_until_ready(self, args: list[str], name: str) -> None:
        for _ in range(40):
            try:
                self._run(args, timeout=1)
                return
            except (subprocess.SubprocessError, OSError):
                time.sleep(0.1)
        raise RuntimeError(f"Could not start {name}.")

    def start_desktop(self) -> None:
        self.desktop.append(self._spawn(["Xvfb", DISPLAY, "-screen", "0", f"{VIDEO_SIZE}x24", "-nolisten", "tcp"]))
        self._wait_until_ready(["xdotool", "getdisplaygeometry"], "virtual display")
        self.desktop.append(self._spawn(["openbox"]))
        self.desktop.append(self._spawn([
            "pulseaudio", "--daemonize=no", "--exit-idle-time=-1",
            "--load=module-null-sink sink_name=zoom_output",
            "--load=module-null-sink sink_name=zoom_silent_mic",
            f"--load=module-remap-source source_name={MIC} master=zoom_silent_mic.monitor",
        ]))
        self._wait_until_ready(["pactl", "set-default-sink", SINK], "virtual audio")
        self._wait_until_ready(["pactl", "set-default-source", MIC], "silent microphone")
        legacy_count = self.store.recover_legacy()
        if legacy_count:
            self.notice = "Recovered an unfinished recording." if legacy_count == 1 else "Recovered unfinished recordings."
        for folder in self.store.recoverable():
            self._queue_save(folder)
        threading.Thread(target=self._save_recordings, daemon=True).start()
        self.watchdog = threading.Thread(target=self._watch, daemon=True)
        self.watchdog.start()

    def healthy(self) -> bool:
        return bool(self.desktop) and all(proc.poll() is None for proc in self.desktop)

    def _watch(self) -> None:
        while not self.shutdown.wait(1):
            if not self.healthy():
                LOG.error("A server display or audio process exited.")
                if self.desktop_failed:
                    self.desktop_failed()
                return
            with self.lock:
                try:
                    if self.meeting and self.meeting.browser.poll() is not None:
                        self._leave("The meeting browser closed.")
                    if self.meeting and self.meeting.capture:
                        self._watch_capture(self.meeting)
                    if self.meeting and self.meeting.auto_join:
                        self._advance_join(self.meeting)
                    if self.schedule.entries:
                        self._run_schedule(time.time())
                except (OSError, subprocess.SubprocessError, ServiceError):
                    self.notice = "The recorder could not complete the current operation."
                    LOG.exception("Could not update the Zoom recorder")

    def _require(self, session_id: str) -> Meeting:
        if not self.meeting or self.meeting.id != session_id:
            raise ServiceError("This Zoom session is no longer open.", 404)
        return self.meeting

    def open(self, url: str, options: JoinOptions | None = None, saved_profile: bool = False) -> str:
        invite, name = parse_invite(url)
        with self.lock:
            return self._open(invite, name, options, saved_profile=saved_profile)

    def _prepare_profile(self) -> Path:
        self.profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.profile_dir, 0o700)
        # Chromium refuses a profile whose locks name a previous container
        for lock in self.profile_dir.glob("Singleton*"):
            lock.unlink(missing_ok=True)
        return self.profile_dir

    def _open(self, invite: str, name: str, options: JoinOptions | None, *,
              saved_profile: bool = False, signing_in: bool = False) -> str:
        if self.meeting:
            raise ServiceError("Leave the current meeting before opening another invite.", 409)
        if not self.healthy():
            raise ServiceError("The server browser display or audio is unavailable.", 503)
        launch_dir = tempfile.TemporaryDirectory(prefix="browser-", dir=self.runtime)
        debugger = None
        try:
            profile = self._prepare_profile() if saved_profile else Path(launch_dir.name) / "profile"
            launch_page = Path(launch_dir.name) / "join.html"
            target = json.dumps(invite).replace("<", r"\u003c")
            launch_page.write_text(
                '<meta name="referrer" content="no-referrer">'
                f"<script>location.replace({target})</script>", encoding="utf-8",
            )
            args = [
                "chromium", "--disable-setuid-sandbox", "--no-first-run", "--no-default-browser-check",
                "--disable-sync", "--disable-gpu", "--kiosk", "--lang=en-US", f"--window-size={WIDTH},{HEIGHT}",
                f"--user-data-dir={profile}", f"--app={launch_page.as_uri()}",
            ]
            # only automated joins get a DevTools pipe: it sets navigator.webdriver, and Google refuses
            # to sign in such a browser, so a person-driven session must not have one
            if options:
                browser, debugger = DevToolsPipe.launch(args, self.env)
            else:
                browser = self._spawn(args)
        except OSError:
            launch_dir.cleanup()
            raise ServiceError("Could not launch the server browser.", 503) from None
        self.meeting = Meeting(uuid.uuid4().hex, name, launch_dir, browser, devtools=debugger, auto_join=options,
                               saved_profile=saved_profile, signing_in=signing_in)
        if options:
            self.meeting.join_status = "Opening Zoom for automatic join."
        self.notice = ""
        return self.meeting.id

    def _advance_join(self, meeting: Meeting) -> None:
        options = meeting.auto_join
        try:
            step = meeting.devtools.join_step(options)
        except (OSError, ValueError):
            meeting.join_status = "Automation is waiting for the browser. You can use the preview."
            return
        meeting.join_status = {
            "waiting": "Waiting for Zoom’s host to start the call or admit the recorder.",
            "passcode": "Enter the meeting passcode in the preview.",
            "manual": "Zoom may need input. Check the browser preview.",
            "joining": "Joining Zoom and connecting to computer audio.",
            "in-meeting": "Joined Zoom. Connect to computer audio in the preview.",
            "joined": "Joined Zoom with computer audio.",
            "signin": "Zoom wants a signed-in account. Sign in through the preview, or for Google sign-in leave and use Sign in to Zoom." if options.signed_in
            else "This meeting needs a signed-in Zoom account. Schedule it with Join signed in.",
        }.get(step, "Check the browser preview for Zoom’s current status.")
        if step == "signin":
            meeting.stopped_at_signin = True
        elif meeting.stopped_at_signin and step in ("waiting", "passcode", "in-meeting", "joined"):
            # the owner signed in through the preview, and the saved profile now keeps that login
            meeting.stopped_at_signin = False
            if meeting.saved_profile:
                self._mark_signed_in()
        if step == "joined":
            meeting.auto_join = None
            if options.record and not meeting.capture:
                try:
                    self._begin_recording(meeting, 0)
                except OSError:
                    self.notice = "Joined Zoom. Start recording manually once the recording disk is available."
                    LOG.exception("Could not automatically start Zoom recording")

    def schedule_join(self, url: str, at: float, options: JoinOptions) -> dict:
        invite, name = parse_invite(url)
        check_join_time(at)
        entry = ScheduledJoin(uuid.uuid4().hex, name, at, invite, options)
        with self.lock:
            self.schedule.save({**self.schedule.entries, entry.id: entry})
            self.schedule_notice = ""
        return entry.summary()

    def edit_join(self, jid: str, changes: dict) -> dict:
        """Change a pending join. Fields missing from `changes` keep their saved values."""
        with self.lock:
            entry = self.schedule.entries.get(jid)
            if not entry:
                raise ServiceError("This scheduled join is no longer pending.", 404)
            url, meeting = parse_invite(changes["url"]) if "url" in changes else (entry.invite, entry.name)
            if "at" in changes:
                check_join_time(changes["at"])
            saved = entry.options
            options = join_options({
                "name": changes.get("name", saved.name),
                # a passcode belongs to one meeting, so a different meeting starts without it
                "passcode": changes.get("passcode", saved.passcode if meeting == entry.name else ""),
                "record": changes.get("record", saved.record),
                # recording that stays on was already permitted when the join was scheduled
                "permission": changes.get("permission") if "record" in changes else True,
                "signed_in": changes.get("signed_in", saved.signed_in),
            })
            entry = ScheduledJoin(jid, meeting, changes.get("at", entry.at), url, options)
            self.schedule.save({**self.schedule.entries, jid: entry})
        return entry.summary()

    def sign_in(self) -> str:
        with self.lock:
            return self._open(SIGNIN_URL, "Zoom sign-in", None, saved_profile=True, signing_in=True)

    def sign_out(self) -> None:
        with self.lock:
            if self.meeting and self.meeting.saved_profile:
                raise ServiceError("Close the signed-in Zoom browser before signing out.", 409)
            if self.profile_dir.exists():
                shutil.rmtree(self.profile_dir)

    def _profile_saved(self) -> bool:
        # a profile left by a signed-in join that never signed in doesn't count
        return (self.profile_dir / SIGNED_IN_MARKER).is_file()

    def _mark_signed_in(self) -> None:
        try:
            (self.profile_dir / SIGNED_IN_MARKER).touch()
        except OSError:
            LOG.exception("Could not record the Zoom sign-in")

    def _signed_in_warning(self) -> str:
        pending = any(entry.options.signed_in for entry in self.schedule.entries.values())
        return SIGNED_IN_WARNING if pending and not self._profile_saved() else ""

    def cancel_join(self, jid: str) -> None:
        with self.lock:
            if jid not in self.schedule.entries:
                raise ServiceError("This scheduled join is no longer pending.", 404)
            self.schedule.save({key: entry for key, entry in self.schedule.entries.items() if key != jid})

    def _run_schedule(self, now: float) -> None:
        for entry in sorted(self.schedule.entries.values(), key=lambda item: item.at):
            if entry.at > now:
                return
            if now - entry.at >= LATE_WINDOW:
                self.schedule.save({key: job for key, job in self.schedule.entries.items() if key != entry.id})
                self.schedule_notice = f"Missed scheduled join for meeting {entry.name}."
            elif not self.meeting:
                self._open(entry.invite, entry.name, entry.options, saved_profile=entry.options.signed_in)
                self.schedule.save({key: job for key, job in self.schedule.entries.items() if key != entry.id})
                return

    def preview(self, session_id: str) -> bytes:
        with self.lock:
            self._require(session_id)
            return self._run([
                "ffmpeg", "-nostdin", "-v", "error", "-f", "x11grab", "-video_size", VIDEO_SIZE, "-i", DISPLAY,
                "-frames:v", "1", "-threads", "1", "-c:v", "mjpeg", "-f", "image2pipe", "-",
            ])

    def input(self, session_id: str, data: dict) -> None:
        action = data.get("action")
        text_input = None
        if action in ("click", "wheel"):
            x, y = data.get("x"), data.get("y")
            if type(x) is not int or type(y) is not int or not (0 <= x < WIDTH and 0 <= y < HEIGHT):
                raise ServiceError("Invalid pointer position.")
            button = "1" if action == "click" else "5" if data.get("down") is True else "4"
            args = ["mousemove", str(x), str(y), "click", button]
        elif action == "key" and isinstance(data.get("key"), str) and data["key"] in KEYS:
            args = ["key", "--clearmodifiers", data["key"]]
        elif action == "text" and isinstance(data.get("text"), str) and data["text"].isprintable():
            if not 0 < len(data["text"]) <= 1024:
                raise ServiceError("Enter between 1 and 1024 characters.")
            args = ["type", "--clearmodifiers", "--delay", "0", "--file", "-"]
            text_input = data["text"].encode("utf-8")
        else:
            raise ServiceError("Unsupported browser input.")
        with self.lock:
            meeting = self._require(session_id)
            if args[-1] == "alt+Left" and meeting.capture:
                raise ServiceError("Stop recording before going back: it would leave the meeting.", 409)
            try:
                self._run(["xdotool", *args], input_data=text_input)
            except (subprocess.SubprocessError, OSError):
                raise ServiceError("Could not send input to the server browser.", 503) from None

    def record(self, session_id: str, minutes: int) -> None:
        if type(minutes) is not int or minutes not in (0, 15, 30, 60, 120, 240):
            raise ServiceError("Choose an available recording duration.")
        with self.lock:
            meeting = self._require(session_id)
            if meeting.signing_in:
                raise ServiceError("Finish signing in to Zoom before recording.", 409)
            self._begin_recording(meeting, minutes)

    def _begin_recording(self, meeting: Meeting, minutes: int) -> None:
        if meeting.capture:
            return
        if meeting.browser.poll() is not None:
            raise ServiceError("Open the meeting browser before recording.", 409)
        encoder, fallback = self._select_encoder()
        deadline = time.monotonic() + minutes * 60 if minutes else None
        self._start_capture(meeting, encoder, time.time(), deadline)
        self.notice = "Hardware encoding is unavailable. Recording with the CPU." if fallback else ""

    def _select_encoder(self) -> tuple[str, bool]:
        if self.encoder == "auto":
            candidates = []
            if RENDER_DEVICE.exists():
                candidates.append("vaapi")
            if Path("/dev/nvidiactl").exists():
                candidates.append("nvenc")
        else:
            candidates = [self.encoder] if self.encoder != "cpu" else []
        for encoder in candidates:
            device, video = encoder_options(encoder)
            try:
                self._run([
                    "ffmpeg", "-nostdin", "-v", "error", *device, "-f", "lavfi",
                    "-i", f"color=c=black:s={VIDEO_SIZE}:r={FPS}", *video, "-frames:v", "4", "-f", "null", "-",
                ], timeout=8)
            except (OSError, subprocess.SubprocessError):
                LOG.warning("%s encoder probe failed.", ENCODER_NAMES[encoder])
            else:
                return encoder, False
        return "cpu", bool(candidates)

    def _start_capture(self, meeting: Meeting, encoder: str, started_at: float, deadline: float | None) -> None:
        stamp = time.strftime("%Y-%m-%d_%H%M%S", time.localtime())
        folder = self.store.staging / f"{stamp}-{meeting.name}-{uuid.uuid4().hex[:8]}"
        folder.mkdir(parents=True)
        seconds = max(1, math.ceil(deadline - time.monotonic())) if deadline is not None else None
        args = capture_command(DISPLAY, f"{SINK}.monitor", encoder, folder, seconds)
        try:
            process = self._spawn(args, stdin=subprocess.PIPE, stderr=None)
        except OSError:
            folder.rmdir()
            raise
        meeting.capture = Capture(process, folder, started_at, deadline, encoder)

    @staticmethod
    def _capture_stalled(capture: Capture, now: float) -> bool:
        latest = max(capture.folder.glob("segment-*.mkv"), default=None)
        if latest is not None:
            try:
                current = (latest.name, latest.stat().st_size)
            except FileNotFoundError:
                current = None
            if current and current[1] and current != capture.last_write:
                capture.last_write = current
                capture.last_progress = now
        return now - capture.last_progress >= STALL_SECONDS

    def _watch_capture(self, meeting: Meeting) -> None:
        capture = meeting.capture
        if capture.process.poll() is not None:
            self._capture_exited(meeting)
            return
        now = time.monotonic()
        stalled = self._capture_stalled(capture, now)
        if capture.deadline is not None and now >= capture.deadline:
            self._finish(meeting, terminate=stalled)
        elif stalled:
            self._capture_exited(meeting, stalled=True)

    def _capture_exited(self, meeting: Meeting, stalled: bool = False) -> None:
        capture = meeting.capture
        self._finish(meeting, terminate=stalled)
        if not stalled and not capture.process.returncode:
            return
        if capture.encoder != "cpu" and (capture.deadline is None or capture.deadline > time.monotonic()):
            self._start_capture(meeting, "cpu", capture.started_at, capture.deadline)
            self.notice = "Hardware encoding stopped. Recording continues on the CPU."
            return
        self.notice = "Capture stopped unexpectedly. Saving the recoverable segments."

    def _queue_save(self, folder: Path) -> None:
        self.saving += 1
        self.jobs.put(folder)

    def _save_recordings(self) -> None:
        while not self.shutdown.is_set() and (folder := self.jobs.get()) is not None:
            try:
                saved = self.store.publish(folder)
                message = {
                    0: "No video was captured.",
                    1: "Recording saved.",
                }.get(saved, "Recording segments saved individually.")
            except (OSError, subprocess.SubprocessError):
                message = "Could not finish saving. The service will retry recovery on restart."
                LOG.exception("Could not save recording %s", folder.name)
            with self.lock:
                self.saving -= 1
                self.files_version = str(time.time_ns())
                if not self.meeting or not self.meeting.capture:
                    self.notice = message

    def _finish(self, meeting: Meeting, terminate: bool = False) -> None:
        capture = meeting.capture
        if not capture:
            return
        proc = capture.process
        if terminate:
            self._terminate(proc)
        elif proc.poll() is None:
            try:
                proc.stdin.write(b"q\n")
                proc.stdin.flush()
            except BrokenPipeError:
                pass
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self._terminate(proc)
        proc.stdin.close()
        self.notice = "Saving recording."
        meeting.capture = None
        self._queue_save(capture.folder)

    def stop(self, session_id: str) -> None:
        with self.lock:
            meeting = self._require(session_id)
            meeting.auto_join = None
            meeting.join_status = ""
            self._finish(meeting)

    def _leave(self, message: str = "") -> None:
        if not self.meeting:
            return
        meeting = self.meeting
        self._finish(meeting)
        if meeting.saved_profile and meeting.browser.poll() is None:
            self._close_saved_browser(meeting)
        self._terminate(meeting.browser)
        if meeting.devtools:
            meeting.devtools.close()
        meeting.launch_dir.cleanup()
        self.meeting = None
        if message:
            self.notice = " ".join(filter(None, (message, self.notice)))

    def _close_saved_browser(self, meeting: Meeting) -> None:
        """A signal kills Chromium before it writes a fresh login to the profile; a normal close saves it."""
        if meeting.devtools:
            steps = [(lambda: meeting.devtools.call("Browser.close"), 10)]
        else:
            # the shortcut closes only the focused window, such as a sign-in popup, so repeat it
            steps = [(lambda: self._run(["xdotool", "key", "--clearmodifiers", "ctrl+shift+w"]), 3)] * 3
        for close, timeout in steps:
            try:
                close()
            except (OSError, ValueError, subprocess.SubprocessError):
                pass  # Chromium can drop the pipe before replying while it shuts down
            try:
                meeting.browser.wait(timeout=timeout)
                return
            except subprocess.TimeoutExpired:
                continue
        LOG.warning("Chromium did not close cleanly; the saved Zoom profile may miss recent changes")

    def leave(self, session_id: str) -> None:
        with self.lock:
            meeting = self._require(session_id)
            self._leave()
            # Done ends a sign-in session; a browser that exits by itself proves no sign-in
            if meeting.signing_in:
                self._mark_signed_in()

    def state(self) -> dict:
        with self.lock:
            meeting = self.meeting
            capture = meeting.capture if meeting else None
            return {
                "session": meeting.id if meeting else None,
                "meeting": meeting.name if meeting else None,
                "recording": capture.started_at if capture else None,
                "recording_for": max(0, time.time() - capture.started_at) if capture else None,
                "encoder": ENCODER_NAMES[capture.encoder] if capture else None,
                "saving": self.saving,
                "files_version": self.files_version,
                "message": self.notice,
                "join_status": meeting.join_status if meeting else "",
                "scheduled": [entry.summary() for entry in sorted(self.schedule.entries.values(), key=lambda item: item.at)],
                "schedule_notice": self.schedule_notice or self._signed_in_warning(),
                "zoom_signed_in": self._profile_saved(),
                "signing_in": bool(meeting and meeting.signing_in),
                "saved_profile_open": bool(meeting and meeting.saved_profile),
            }

    def files(self) -> list[dict]:
        files = []
        for path in sorted(self.output.glob("*.mkv"), reverse=True):
            if RECORDING.fullmatch(path.name) and path.is_file():
                try:
                    files.append({"name": path.name, "size": path.stat().st_size})
                except FileNotFoundError:
                    continue
        return files

    def recording_path(self, name: str) -> Path:
        path = self.output / name
        if not RECORDING.fullmatch(name) or not path.is_file() or not path.resolve().is_relative_to(self.output):
            raise ServiceError("Recording not found.", 404)
        return path

    def delete_recording(self, name: str) -> None:
        with self.lock:
            try:
                self.recording_path(name).unlink()
            except FileNotFoundError:
                raise ServiceError("Recording not found.", 404) from None
            self.files_version = str(time.time_ns())

    def close(self) -> None:
        self.shutdown.set()
        self.jobs.put(None)
        if self.watchdog:
            self.watchdog.join()
        try:
            with self.lock:
                self._leave()
        finally:
            for proc in reversed(self.desktop):
                self._terminate(proc)


def create_app(recorder: ZoomRecorder, config_dir: Path) -> Flask:
    token_path = os.environ.get("ZOOM_TOKEN_FILE", "")
    app = Flask(__name__)
    app.config.update(RECORDER_NAME="Zoom Recorder", SESSION_COOKIE_NAME="zoom_recorder_session",
                      MAX_CONTENT_LENGTH=16 * 1024)
    if token_path:
        @app.before_request
        def require_worker_token():
            if request.endpoint == "health":
                return None
            try:
                token = Path(token_path).read_text(encoding="ascii").strip()
            except FileNotFoundError:
                return jsonify(error="The dashboard is starting."), 503
            if not token or not hmac.compare_digest(
                request.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()
            ):
                return jsonify(error="login required"), 401
    else:
        if not os.environ.get("YTREC_PASSWORD", "").strip():
            raise RuntimeError("Set ZOOM_PASSWORD before starting the standalone recorder.")
        init_auth(app, config_dir)

        @app.get("/")
        def index():
            return render_template("zoom_service.html", zoom_base="/api", width=WIDTH, height=HEIGHT)

    def json_body() -> dict:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ServiceError("Expected a JSON object.")
        return data

    @app.errorhandler(ServiceError)
    def service_error(error):
        return jsonify(error=str(error)), error.status

    @app.errorhandler(OSError)
    @app.errorhandler(subprocess.SubprocessError)
    def process_error(error):
        LOG.warning("Server recorder operation failed (%s)", type(error).__name__)
        return jsonify(error="The recorder could not complete the operation."), 503

    @app.after_request
    def prevent_cache(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/healthz")
    def health():
        ok = recorder.healthy()
        return jsonify(ok=ok), 200 if ok else 503

    @app.get("/api/state")
    def state():
        return jsonify(**recorder.state())

    @app.post("/api/session")
    def open_session():
        data = json_body()
        options = join_options(data) if data.get("auto") is True else None
        return jsonify(id=recorder.open(data.get("url", ""), options, data.get("signed_in") is True)), 201

    @app.post("/api/schedule")
    def schedule_session():
        data = json_body()
        return jsonify(recorder.schedule_join(data.get("url", ""), data.get("at"), join_options(data))), 201

    @app.patch("/api/schedule/<jid>")
    def edit_scheduled_session(jid):
        return jsonify(recorder.edit_join(jid, json_body()))

    @app.delete("/api/schedule/<jid>")
    def cancel_session(jid):
        json_body()
        recorder.cancel_join(jid)
        return jsonify(ok=True)

    @app.get("/api/session/<sid>/preview")
    def preview(sid):
        return Response(recorder.preview(sid), mimetype="image/jpeg")

    @app.post("/api/session/<sid>/input")
    def browser_input(sid):
        recorder.input(sid, json_body())
        return jsonify(ok=True)

    @app.post("/api/session/<sid>/record")
    def record(sid):
        data = json_body()
        if data.get("permission") is not True:
            raise ServiceError("Confirm that you have permission to record.")
        recorder.record(sid, data.get("minutes", 0))
        return jsonify(ok=True)

    @app.post("/api/signin")
    def sign_in():
        json_body()
        return jsonify(id=recorder.sign_in()), 201

    @app.delete("/api/signin")
    def sign_out():
        json_body()
        recorder.sign_out()
        return jsonify(ok=True)

    @app.post("/api/session/<sid>/stop")
    def stop(sid):
        json_body()
        recorder.stop(sid)
        return jsonify(ok=True)

    @app.delete("/api/session/<sid>")
    def leave(sid):
        json_body()
        recorder.leave(sid)
        return jsonify(ok=True)

    @app.get("/api/files")
    def files():
        return jsonify(recorder.files())

    @app.get("/api/files/<name>")
    def download(name):
        return send_file(recorder.recording_path(name), as_attachment=True, download_name=name, conditional=True)

    @app.delete("/api/files/<name>")
    def delete_recording(name):
        json_body()
        recorder.delete_recording(name)
        return jsonify(ok=True)

    return app


def main() -> None:
    from waitress import serve

    def stop_service(signum, _frame):
        raise SystemExit(int(signum == signal.SIGUSR1))

    signal.signal(signal.SIGTERM, stop_service)
    signal.signal(signal.SIGUSR1, stop_service)
    proxy = os.environ.get("ZOOM_TRUSTED_PROXY", "").strip()
    proxy_options = {
        "trusted_proxy": str(ip_address(proxy)),
        "trusted_proxy_count": 1,
        "trusted_proxy_headers": {"x-forwarded-for", "x-forwarded-proto"},
        "clear_untrusted_proxy_headers": True,
    } if proxy else {}
    with tempfile.TemporaryDirectory(prefix="zoom-runtime-") as runtime:
        config_dir = Path("/data")
        recorder = ZoomRecorder(Path("/recordings"), Path(runtime),
                                desktop_failed=lambda: os.kill(os.getpid(), signal.SIGUSR1), config_dir=config_dir)
        app = create_app(recorder, config_dir)
        try:
            recorder.start_desktop()
            serve(app, host="0.0.0.0", port=8766, threads=8, ident="zoom-recorder", **proxy_options)
        finally:
            recorder.close()


if __name__ == "__main__":
    main()
