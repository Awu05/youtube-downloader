"""Flask dashboard + JSON API."""
from __future__ import annotations

from dataclasses import asdict

from flask import Flask, abort, jsonify, render_template, request

from .monitor import Monitor, live_url_for, probe
from .recorder import AUDIO_FORMATS, VIDEO_FORMATS, DownloadOptions, LiveOptions, RecordingManager
from .config import ConfigStore


def _live_url(url: str) -> str:
    """Channel / @handle -> its /live URL; video URLs pass through unchanged."""
    return live_url_for(url) if url.startswith("@") or "youtube.com/@" in url else url


def create_app(store: ConfigStore, manager: RecordingManager, monitor: Monitor) -> Flask:
    app = Flask(__name__)

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/state")
    def state():
        s = asdict(store.settings)
        for ch in s["channels"]:
            ch["status"] = monitor.status.get(ch["url"], {})
        return jsonify(settings=s, recordings=[r.to_dict() for r in manager.list()])

    @app.post("/api/record")
    def record():
        data = dict(request.json or {})
        url = data.pop("url", "").strip()
        if not url:
            abort(400, "url required")
        known = LiveOptions.__dataclass_fields__
        try:
            opts = LiveOptions(**{k: v for k, v in data.items() if k in known}).validate()
        except (ValueError, TypeError) as e:
            return jsonify(error=str(e)), 400
        return jsonify(manager.start(_live_url(url), opts=opts).to_dict())

    @app.post("/api/probe")
    def probe_stream():
        url = (request.json or {}).get("url", "").strip()
        if not url:
            return jsonify(error="paste a URL first"), 400
        try:
            return jsonify(probe(_live_url(url), store.settings.cookies_file))
        except Exception as e:  # yt-dlp DownloadError etc.
            msg = str(e).replace("ERROR: ", "")
            return jsonify(error=msg.splitlines()[0] if msg else "could not read that URL"), 400

    @app.post("/api/download")
    def download():
        data = dict(request.json or {})
        url = data.pop("url", "").strip()
        if not url:
            abort(400, "url required")
        known = DownloadOptions.__dataclass_fields__
        try:
            opts = DownloadOptions(**{k: v for k, v in data.items() if k in known})
            return jsonify(manager.download(url, opts).to_dict())
        except (ValueError, TypeError) as e:
            return jsonify(error=str(e)), 400

    @app.get("/api/formats")
    def formats():
        return jsonify(video=VIDEO_FORMATS, audio=AUDIO_FORMATS)

    @app.post("/api/recordings/<rid>/stop")
    def stop(rid):
        return jsonify(ok=manager.stop(rid))

    @app.delete("/api/recordings/<rid>")
    def remove(rid):
        return jsonify(ok=manager.remove(rid))

    @app.post("/api/channels")
    def add_channel():
        data = request.json or {}
        if not data.get("url"):
            abort(400, "url required")
        ch = store.add_channel(data["url"], data.get("name", ""))
        monitor.check_now()
        return jsonify(asdict(ch))

    @app.delete("/api/channels")
    def del_channel():
        return jsonify(ok=store.remove_channel(request.args.get("url", "")))

    @app.patch("/api/channels")
    def toggle_channel():
        data = request.json or {}
        store.toggle_channel(data.get("url", ""), bool(data.get("enabled")))
        return jsonify(ok=True)

    @app.post("/api/check")
    def check():
        monitor.check_now()
        return jsonify(ok=True)

    @app.patch("/api/settings")
    def settings():
        store.update(**(request.json or {}))
        return jsonify(asdict(store.settings))

    return app
