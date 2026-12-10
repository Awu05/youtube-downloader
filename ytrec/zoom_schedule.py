"""Persistent Zoom joins. Invite details stay in the worker's private settings."""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from .zoom_browser import JoinOptions

LATE_WINDOW = 600


@dataclass(frozen=True)
class ScheduledJoin:
    id: str
    name: str
    at: float
    invite: str
    options: JoinOptions

    def summary(self) -> dict:
        return {"id": self.id, "meeting": self.name, "at": self.at, "name": self.options.name,
                "record": self.options.record, "signed_in": self.options.signed_in}


class JoinSchedule:
    def __init__(self, path: Path):
        self.path = path
        try:
            items = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            items = []
        self.entries = {}
        for item in items:
            options = JoinOptions(**item.pop("options"))
            entry = ScheduledJoin(**item, options=options)
            self.entries[entry.id] = entry

    def save(self, entries: dict[str, ScheduledJoin]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, encoding="utf-8", delete=False) as file:
            tmp = Path(file.name)
            try:
                json.dump([asdict(item) for item in entries.values()], file)
                file.flush()
                os.fsync(file.fileno())
            except BaseException:
                file.close()
                tmp.unlink(missing_ok=True)
                raise
        try:
            tmp.replace(self.path)
        finally:
            tmp.unlink(missing_ok=True)
        self.entries = entries
