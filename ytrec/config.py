"""Persistent settings and watch-list stored as JSON."""
from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

DEFAULT_PATH = Path.home() / ".ytrec" / "config.json"


@dataclass
class Channel:
    url: str                 # channel URL, @handle URL, or /live URL
    name: str = ""
    enabled: bool = True


@dataclass
class Settings:
    output_dir: str = str(Path.home() / "ytrec-recordings")
    poll_interval: int = 60          # seconds between live checks
    quality: str = "bv*+ba/b"        # yt-dlp format selector (live video+audio are separate streams)
    container: str = "mkv"           # mkv survives interruptions better than mp4
    live_from_start: bool = False    # grab the DVR buffer from the beginning
    cookies_file: str = ""           # for members-only / age-restricted streams
    retention_days: int = 3          # delete files older than this from the server (0 = keep forever)
    channels: list[Channel] = field(default_factory=list)


def _safe_output_dir(v: str) -> str:
    """The recordings folder is cleaned up automatically, so it must be a dedicated folder,
    not a drive root or the home directory itself."""
    p = Path(v or "").expanduser().resolve()
    if not str(v).strip() or p == Path(p.anchor) or p == Path.home().resolve():
        raise ValueError("output folder must be a dedicated folder (not a drive root or your home folder)")
    return str(v).strip()


class ConfigStore:
    def __init__(self, path: Path = DEFAULT_PATH):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.locked: set[str] = set()   # settings fixed by the server (e.g. output_dir via -o), not editable
        self.settings = self._load()

    def _load(self) -> Settings:
        if not self.path.exists():
            return Settings()
        data = json.loads(self.path.read_text())
        # Configs from before automatic cleanup existed keep it off: never start deleting
        # someone's files after an upgrade without them choosing a retention period.
        data.setdefault("retention_days", 0)
        channels = [Channel(**c) for c in data.pop("channels", [])]
        known = Settings.__dataclass_fields__
        return Settings(**{k: v for k, v in data.items() if k in known}, channels=channels)

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(asdict(self.settings), indent=2))
            tmp.replace(self.path)

    def update(self, **values) -> Settings:
        for k, v in values.items():
            if k in Settings.__dataclass_fields__ and k != "channels" and k not in self.locked:
                cur = getattr(self.settings, k)
                if isinstance(cur, bool):
                    v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
                else:
                    v = type(cur)(v)
                if k in ("retention_days", "poll_interval"):
                    v = max(0, v)
                if k == "output_dir":
                    v = _safe_output_dir(v)
                setattr(self.settings, k, v)
        self.save()
        return self.settings

    def add_channel(self, url: str, name: str = "") -> Channel:
        url = url.strip().rstrip("/")
        for c in self.settings.channels:
            if c.url == url:
                return c
        ch = Channel(url=url, name=name or url.rsplit("/", 1)[-1])
        self.settings.channels.append(ch)
        self.save()
        return ch

    def remove_channel(self, url: str) -> bool:
        before = len(self.settings.channels)
        self.settings.channels = [c for c in self.settings.channels if c.url != url]
        self.save()
        return len(self.settings.channels) != before

    def toggle_channel(self, url: str, enabled: bool) -> None:
        for c in self.settings.channels:
            if c.url == url:
                c.enabled = enabled
        self.save()
