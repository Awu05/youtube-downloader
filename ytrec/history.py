"""Persistent history of finished recordings and downloads (JSON next to config.json)."""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

MAX_ENTRIES = 1000
FIELDS = ("id", "url", "video_id", "title", "channel", "kind", "label", "status",
          "started_at", "ended_at", "duration", "output_file", "size")


class HistoryStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._entries: list[dict] = self._load()

    def _load(self) -> list[dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._entries, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def add(self, rec: dict) -> None:
        entry = {k: rec.get(k) for k in FIELDS}
        f = entry.get("output_file") or ""
        if f and os.path.isfile(f):
            entry["bytes"] = os.path.getsize(f)
        if entry["status"] == "failed":   # keep the error to see why
            entry["log_tail"] = (rec.get("log_tail") or [])[-8:]
        with self._lock:
            self._entries = [e for e in self._entries if e.get("id") != entry["id"]]
            self._entries.insert(0, entry)
            del self._entries[MAX_ENTRIES:]
            self._save()

    def list(self) -> list[dict]:
        with self._lock:
            entries = [dict(e) for e in self._entries]
        for e in entries:
            e["file_exists"] = bool(e.get("output_file")) and os.path.isfile(e["output_file"])
        return entries

    def get(self, hid: str) -> dict | None:
        with self._lock:
            return next((dict(e) for e in self._entries if e.get("id") == hid), None)

    def remove(self, hid: str) -> bool:
        with self._lock:
            before = len(self._entries)
            self._entries = [e for e in self._entries if e.get("id") != hid]
            changed = len(self._entries) != before
            if changed:
                self._save()
            return changed

    def clear(self) -> None:
        with self._lock:
            self._entries = []
            self._save()
