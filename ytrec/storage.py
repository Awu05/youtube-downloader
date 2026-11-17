"""Files on the server: listing, deleting, and automatic cleanup after N days.

The recordings folder is treated as a cache: anything older than the retention period is
deleted, except files that belong to a recording or download that is still running.
Only media files and yt-dlp's own side/working files are ever listed, served, or deleted,
so pointing the output folder somewhere shared can't wipe unrelated files.
"""
from __future__ import annotations

import logging
import shutil
import threading
import time
from pathlib import Path

log = logging.getLogger("ytrec.storage")

CLEAN_EVERY = 30 * 60   # seconds between automatic cleanup passes

# what the app produces: recordings/downloads and their side files (chat, subs, thumbnails)
MEDIA_SUFFIXES = {".mkv", ".mp4", ".webm", ".m4a", ".mp3", ".opus", ".ogg", ".flac", ".wav", ".aac",
                  ".ts", ".mov", ".json", ".srt", ".vtt", ".ass", ".lrc", ".jpg", ".jpeg", ".png", ".webp"}
# yt-dlp / ffmpeg working files: never listed, cleaned up once stale
TEMP_SUFFIXES = (".part", ".ytdl", ".temp", ".tmp")


def _is_temp(p: Path) -> bool:
    n = p.name
    return n.endswith(TEMP_SUFFIXES) or ".part-Frag" in n or ".cut." in n


def _is_managed(p: Path) -> bool:
    return _is_temp(p) or p.suffix.lower() in MEDIA_SUFFIXES


def _age_ts(st) -> float:
    """When the file appeared here. mtime alone can't be trusted: downloaders may set it from the
    server's Last-Modified header (years ago). ctime is when the file was written/moved here."""
    return max(st.st_mtime, st.st_ctime)


class Storage:
    def __init__(self, settings_getter, manager):
        self._settings = settings_getter
        self._manager = manager
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_cleanup: dict = {}

    # -- paths ----------------------------------------------------------------
    @property
    def root(self) -> Path:
        return Path(self._settings().output_dir).expanduser().resolve()

    def resolve(self, rel: str) -> Path | None:
        """A managed file inside the recordings folder, or None (blocks ../ escapes and other files)."""
        if not rel:
            return None
        root = self.root
        p = (root / rel).resolve()
        if p == root or not p.is_relative_to(root) or not _is_managed(p):
            return None
        return p

    def _busy_ids(self) -> set[str]:
        """Video ids and job ids with an active job: their files are never deleted."""
        busy = set()
        for r in self._manager.list():
            if r.active:
                busy.add(r.id)            # download scratch dir: <root>/.tmp/<job id>/
                if r.video_id:
                    busy.add(r.video_id)  # file names end in "[<video id>].ext"
        return busy

    def _is_busy(self, p: Path, busy: set[str]) -> bool:
        if any(f"[{vid}]" in p.name for vid in busy):
            return True
        try:
            parts = p.relative_to(self.root).parts
        except ValueError:
            return False
        return len(parts) > 2 and parts[0] == ".tmp" and parts[1] in busy

    def _scan(self) -> list[tuple[Path, object]]:
        """(path, stat) for every managed file. yt-dlp creates and deletes fragment files all the
        time during a recording, so files that vanish mid-walk are simply skipped."""
        root, out = self.root, []
        if not root.is_dir():
            return out
        for p in root.rglob("*"):
            if not _is_managed(p):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if p.is_file():
                out.append((p, st))
        return out

    # -- queries --------------------------------------------------------------
    def snapshot(self) -> dict:
        """Everything the Files panel needs, from a single walk of the folder."""
        root, days = self.root, self._settings().retention_days
        root.mkdir(parents=True, exist_ok=True)
        busy = self._busy_ids()
        files, used = [], 0
        for p, st in self._scan():
            used += st.st_size
            rel = p.relative_to(root)
            if _is_temp(p) or rel.parts[0] == ".tmp":
                continue
            added = _age_ts(st)
            files.append({
                "path": rel.as_posix(),
                "name": p.name,
                "folder": rel.parent.as_posix() if len(rel.parts) > 1 else "",
                "bytes": st.st_size,
                "modified": added,
                "expires": added + days * 86400 if days > 0 else None,
                "busy": self._is_busy(p, busy),
            })
        files.sort(key=lambda f: f["modified"], reverse=True)
        du = shutil.disk_usage(root)
        return {"files": files,
                "usage": {"recordings_bytes": used, "disk_total": du.total, "disk_free": du.free,
                          "retention_days": days, "last_cleanup": self.last_cleanup}}

    # -- deleting -------------------------------------------------------------
    def delete(self, rel: str) -> tuple[bool, str]:
        p = self.resolve(rel)
        if not p or not p.is_file():
            return False, "file not found"
        if self._is_busy(p, self._busy_ids()):
            return False, "a recording or download for this video is still running"
        with self._lock:
            p.unlink(missing_ok=True)
            self._prune_dirs(p.parent)
        log.info("deleted %s", rel)
        return True, ""

    def delete_all(self) -> dict:
        return self._sweep(max_age=None)

    def cleanup(self) -> dict:
        days = self._settings().retention_days
        if days <= 0:
            return {"deleted": 0, "freed": 0, "skipped": "retention is off"}
        return self._sweep(max_age=days * 86400)

    def _sweep(self, max_age: float | None) -> dict:
        """Delete managed files older than max_age seconds (None = all), skipping active jobs."""
        busy, now = self._busy_ids(), time.time()
        deleted, freed, kept = 0, 0, 0
        emptied: set[Path] = set()
        with self._lock:
            for p, st in self._scan():
                if max_age is not None and now - _age_ts(st) < max_age:
                    continue
                if self._is_busy(p, busy):
                    kept += 1
                    continue
                try:
                    p.unlink()
                    deleted += 1
                    freed += st.st_size
                    emptied.add(p.parent)
                except OSError as e:
                    log.warning("could not delete %s: %s", p, e)
            # only folders this sweep emptied (deepest first), never unrelated empty folders
            for d in sorted(emptied, key=lambda q: len(q.parts), reverse=True):
                self._prune_dirs(d)
        result = {"deleted": deleted, "freed": freed, "kept_busy": kept, "at": now}
        if deleted:
            log.info("cleanup: deleted %d file(s), freed %.1f MB", deleted, freed / 1048576)
        return result

    def _prune_dirs(self, d: Path) -> None:
        """Remove now-empty folders up to (not including) the recordings root."""
        root = self.root
        while d != root and d.is_relative_to(root):
            try:
                d.rmdir()   # only succeeds when empty
            except OSError:
                return
            d = d.parent

    # -- background cleanup ---------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, name="ytrec-cleanup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.last_cleanup = self.cleanup()
            except Exception:   # never let the janitor thread die
                log.exception("cleanup failed")
            self._stop.wait(CLEAN_EVERY)
