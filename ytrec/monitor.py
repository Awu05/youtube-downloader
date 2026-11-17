"""Background watcher: polls channels and starts a recording when one goes live."""
from __future__ import annotations

import logging
import threading
import time

from .config import Channel, ConfigStore
from .recorder import RecordingManager

log = logging.getLogger("ytrec.monitor")


def live_url_for(channel_url: str) -> str:
    """Turn a channel / @handle URL into its /live URL. Video URLs pass through."""
    u = channel_url.rstrip("/")
    if "watch?v=" in u or "/live/" in u or u.endswith("/live") or "youtu.be/" in u:
        return u
    if u.startswith("@"):
        u = "https://www.youtube.com/" + u
    elif not u.startswith("http"):
        u = "https://www.youtube.com/@" + u
    return u + "/live"


def _extract(url: str, cookies: str = "") -> dict:
    """Metadata for a video / live URL without downloading. Follows redirects such as a
    channel's /live page, which yt-dlp returns as a 'url' result pointing at the video."""
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
            "socket_timeout": 20}
    if cookies:
        opts["cookiefile"] = cookies
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False, process=False)
        for _ in range(3):
            if not info or info.get("_type") not in ("url", "url_transparent") or not info.get("url"):
                break
            info = ydl.extract_info(info["url"], download=False, process=False, ie_key=info.get("ie_key"))
    return info or {}


def check_live(url: str, cookies: str = "") -> dict | None:
    """Return {'id','title','channel','url'} if the URL is currently live, else None."""
    try:
        info = _extract(url, cookies)
    except Exception as e:  # not live, private, upcoming without wait, network...
        log.debug("check %s: %s", url, e)
        return None
    if info.get("live_status") != "is_live":
        return None
    return {"id": info.get("id", ""), "title": info.get("title", ""),
            "channel": info.get("channel") or info.get("uploader", ""),
            "url": info.get("webpage_url") or url}


def probe(url: str, cookies: str = "") -> dict:
    """Describe a stream for the dashboard's "Check stream" button. Raises on extraction errors."""
    info = _extract(url, cookies)
    return {"id": info.get("id", ""), "title": info.get("title", ""),
            "channel": info.get("channel") or info.get("uploader", ""),
            "url": info.get("webpage_url") or url,
            "thumbnail": info.get("thumbnail") or "",
            # is_live | is_upcoming | was_live | post_live | not_live
            "live_status": info.get("live_status") or "not_live",
            "started_at": info.get("release_timestamp") or info.get("timestamp")}


class Monitor:
    def __init__(self, store: ConfigStore, manager: RecordingManager):
        self.store, self.manager = store, manager
        self.status: dict[str, dict] = {}   # channel url -> {last_check, live, title}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="ytrec-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def check_now(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            for ch in list(self.store.settings.channels):
                if self._stop.is_set():
                    break
                if ch.enabled:
                    self._check(ch)
            self._wake.wait(timeout=max(15, self.store.settings.poll_interval))
            self._wake.clear()

    def _check(self, ch: Channel) -> None:
        s = self.store.settings
        info = check_live(live_url_for(ch.url), s.cookies_file)
        self.status[ch.url] = {"last_check": time.time(), "live": bool(info),
                               "title": info["title"] if info else ""}
        if info and not self.manager.is_recording_video(info["id"]):
            log.info("%s is live: %s — starting recording", ch.name, info["title"])
            self.manager.start(info["url"], video_id=info["id"], title=info["title"],
                               channel=info["channel"] or ch.name)
