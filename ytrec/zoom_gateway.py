"""Forward authenticated dashboard requests to the private Zoom worker."""
from __future__ import annotations

import os
import re
import secrets
import tempfile
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import quote, urlsplit

from flask import Flask, Response, abort, jsonify, request

ROUTES = (
    (r"state|files", {"GET"}, "application/json"),
    (r"session|schedule", {"POST"}, "application/json"),
    (r"signin", {"POST", "DELETE"}, "application/json"),
    (r"schedule/[0-9a-f]{32}", {"PATCH", "DELETE"}, "application/json"),
    (r"session/[0-9a-f]{32}", {"DELETE"}, "application/json"),
    (r"session/[0-9a-f]{32}/(?:input|record|stop)", {"POST"}, "application/json"),
    (r"session/[0-9a-f]{32}/preview", {"GET"}, "image/jpeg"),
    (r"files/[a-zA-Z0-9._-]+\.mkv", {"GET", "DELETE"}, "application/octet-stream"),
)
CONDITIONAL_HEADERS = ("Range", "If-Range", "If-Match", "If-None-Match", "If-Modified-Since", "If-Unmodified-Since")
FILE_HEADERS = ("Accept-Ranges", "Content-Range", "ETag", "Last-Modified")
MAX_BODY = 16 * 1024


def _token(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
        token = secrets.token_hex(32)
        with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=path.parent, delete=False) as temp:
            tmp = Path(temp.name)
            temp.write(token + "\n")
        try:
            if os.name != "nt":
                tmp.chmod(0o444)
            try:
                path.hardlink_to(tmp)
            except FileExistsError:
                pass
        finally:
            tmp.unlink(missing_ok=True)
        return path.read_text(encoding="ascii").strip()


def register_zoom(app: Flask) -> bool:
    configured = os.environ.get("ZOOM_SERVICE_URL", "").strip()
    if not configured:
        return False
    upstream = urlsplit(configured)
    if (upstream.scheme != "http" or not upstream.hostname or upstream.username is not None
            or upstream.path not in ("", "/") or upstream.query or upstream.fragment):
        raise ValueError("ZOOM_SERVICE_URL must identify the private Zoom worker HTTP origin.")
    host, port = upstream.hostname, upstream.port
    token_path = os.environ.get("ZOOM_TOKEN_FILE", "")
    if not token_path:
        raise ValueError("Set ZOOM_TOKEN_FILE to the shared Zoom worker token file.")
    token = _token(Path(token_path))
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ValueError("The Zoom worker token file is invalid.")

    @app.route("/api/zoom/<path:resource>", methods=["GET", "POST", "PATCH", "DELETE"])
    def zoom_request(resource):
        method = "GET" if request.method == "HEAD" else request.method
        route = next((item for item in ROUTES if re.fullmatch(item[0], resource)), None)
        if route is None:
            abort(404)
        if method not in route[1]:
            abort(405)
        content_type = route[2] if method == "GET" else "application/json"
        headers = {"Authorization": f"Bearer {token}"}
        body = None
        if method != "GET":
            if not request.is_json:
                return jsonify(error="Expected a JSON object."), 415
            if request.content_length is not None and request.content_length > MAX_BODY:
                return jsonify(error="Request is too large."), 413
            body = request.stream.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                return jsonify(error="Request is too large."), 413
            headers["Content-Type"] = "application/json"
        if content_type == "application/octet-stream":
            headers.update((name, request.headers[name]) for name in CONDITIONAL_HEADERS if name in request.headers)

        conn = HTTPConnection(host, port, timeout=30)
        try:
            conn.request(request.method, "/api/" + quote(resource, safe="/"), body=body, headers=headers)
            upstream_response = conn.getresponse()
        except (OSError, HTTPException):
            conn.close()
            return jsonify(error="The Zoom recorder is unavailable. Try again shortly."), 503

        status = upstream_response.status
        if status == 401 or (300 <= status < 400 and status != 304):
            conn.close()
            return jsonify(error="The dashboard could not connect to the Zoom recorder."), 502
        response_headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if status >= 400:
            if upstream_response.headers.get_content_type() != "application/json":
                conn.close()
                return (jsonify(error="The Zoom recorder could not complete the request."), status,
                        {name: upstream_response.headers[name] for name in FILE_HEADERS
                         if name in upstream_response.headers})
            content_type = "application/json"
        elif content_type == "application/octet-stream":
            response_headers["Content-Disposition"] = f'attachment; filename="{resource.split("/")[-1]}"'
        for name in ("Content-Length", *FILE_HEADERS):
            if name in upstream_response.headers:
                response_headers[name] = upstream_response.headers[name]

        def stream():
            try:
                while chunk := upstream_response.read(64 * 1024):
                    yield chunk
            finally:
                conn.close()

        response = Response(stream(), status=status, headers=response_headers, content_type=content_type)
        response.call_on_close(conn.close)
        return response

    return True
