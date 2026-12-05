"""Flask dashboard + JSON API."""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from flask import Flask, Response, abort, jsonify, render_template, request, send_file

from .monitor import Monitor, live_url_for, probe
from .recorder import AUDIO_FORMATS, VIDEO_FORMATS, DownloadOptions, LiveOptions, RecordingManager
from .config import ConfigStore
from .history import HistoryStore
from .storage import Storage
from .auth import init_auth
from .zoom_capture import HEIGHT, WIDTH
from .zoom_gateway import register_zoom

# the red recording dot, used as the browser tab icon
FAVICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
           '<circle cx="16" cy="16" r="12" fill="#d8322b"/></svg>')


def _live_url(url: str) -> str:
    """Channel / @handle -> its /live URL; video URLs pass through unchanged."""
    return live_url_for(url) if url.startswith("@") or "youtube.com/@" in url else url


def create_app(store: ConfigStore, manager: RecordingManager, monitor: Monitor,
               history: HistoryStore, storage: Storage) -> Flask:
    app = Flask(__name__)
    init_auth(app, store.path.parent)
    zoom_enabled = register_zoom(app)
    if zoom_enabled:
        app.config["RECORDER_NAME"] = "Recorder"

    def send_download(f: Path):
        """Serve a recordings file as a download (supports resume / range requests)."""
        if not f or not f.is_file() or not f.resolve().is_relative_to(storage.root):
            abort(404)
        return send_file(f, as_attachment=True, download_name=f.name, conditional=True, max_age=0)

    @app.get("/")
    def index():
        return render_template("index.html", auth=app.config["AUTH_ENABLED"], zoom_enabled=zoom_enabled,
                               zoom_base="/api/zoom", width=WIDTH, height=HEIGHT)

    @app.get("/healthz")
    def healthz():
        return jsonify(ok=True)

    @app.get("/favicon.svg")
    @app.get("/favicon.ico")
    def favicon():
        return Response(FAVICON, mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/api/state")
    def state():
        s = asdict(store.settings)
        s["locked"] = sorted(store.locked)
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

    @app.get("/api/recordings/<rid>/file")
    def recording_file(rid):
        rec = manager.get(rid)
        if not rec or not rec.output_file:
            abort(404)
        return send_download(Path(rec.output_file))

    # -- files on the server ----------------------------------------------------
    @app.get("/api/files")
    def files_list():
        return jsonify(storage.snapshot())

    @app.get("/api/files/download")
    def files_download():
        return send_download(storage.resolve(request.args.get("path", "")))

    @app.delete("/api/files")
    def files_delete():
        ok, err = storage.delete(request.args.get("path", ""))
        return (jsonify(ok=True), 200) if ok else (jsonify(error=err), 400)

    @app.post("/api/files/cleanup")
    def files_cleanup():
        storage.last_cleanup = storage.cleanup()
        return jsonify(storage.last_cleanup)

    @app.post("/api/files/delete-all")
    def files_delete_all():
        return jsonify(storage.delete_all())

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

    @app.get("/api/history")
    def history_list():
        return jsonify(history.list())

    @app.delete("/api/history/<hid>")
    def history_remove(hid):
        return jsonify(ok=history.remove(hid))

    @app.delete("/api/history")
    def history_clear():
        history.clear()
        return jsonify(ok=True)

    @app.get("/api/history/<hid>/file")
    def history_file(hid):
        entry = history.get(hid)
        if not entry or not entry.get("output_file"):
            abort(404)
        return send_download(Path(entry["output_file"]))

    @app.patch("/api/settings")
    def settings():
        try:
            store.update(**(request.json or {}))
        except (ValueError, TypeError) as e:
            return jsonify(error=str(e)), 400
        return jsonify(asdict(store.settings))

    return app
