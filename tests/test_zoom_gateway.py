import os
import tempfile
import unittest
from email.message import Message
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from flask import Flask

from ytrec.auth import init_auth
from ytrec.zoom_gateway import register_zoom
from ytrec.zoom_service import create_app


class ZoomGatewayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.token_file = root / "private" / "token"
        environ = patch.dict(os.environ, {
            "YTREC_PASSWORD": "fixture", "YTREC_SECRET": "fixture-secret", "YTREC_SECURE_COOKIES": "0",
            "ZOOM_SERVICE_URL": "http://zoom-recorder:8766", "ZOOM_TOKEN_FILE": str(self.token_file),
        })
        environ.start()
        self.addCleanup(environ.stop)
        app = Flask(__name__)
        init_auth(app, root)
        self.assertTrue(register_zoom(app))
        self.client = app.test_client()
        self.worker = create_app(Mock(), root).test_client()

    @staticmethod
    def upstream(connection, status, content_type, content, headers=None):
        upstream = connection.return_value.getresponse.return_value
        upstream.status = status
        upstream.headers = Message()
        upstream.headers["Content-Type"] = content_type
        for name, value in (headers or {}).items():
            upstream.headers[name] = value
        upstream.read.side_effect = BytesIO(content).read

    def test_gateway_uses_main_login_and_only_forwards_the_worker_token(self):
        with patch("ytrec.zoom_gateway.HTTPConnection") as connection:
            self.assertEqual(401, self.client.get("/api/zoom/state").status_code)
            connection.assert_not_called()
            self.assertEqual(302, self.client.post("/login", data={"password": "fixture"}).status_code)
            self.upstream(connection, 201, "application/json", b'{"id":"example"}', {"Set-Cookie": "worker=value"})
            response = self.client.post("/api/zoom/session", json={"url": "fixture"},
                                        headers={"Authorization": "untrusted", "X-Forwarded-For": "192.0.2.2"})
            self.assertEqual(201, response.status_code)
            self.assertEqual({"id": "example"}, response.get_json())
            self.assertFalse(any(value.startswith("worker=") for value in response.headers.getlist("Set-Cookie")))
            method, path = connection.return_value.request.call_args.args
            self.assertEqual(("POST", "/api/session"), (method, path))
            self.assertEqual(
                {"Authorization": "Bearer " + self.token_file.read_text().strip(), "Content-Type": "application/json"},
                connection.return_value.request.call_args.kwargs["headers"],
            )
            response.close()

    def test_download_preserves_ranges_and_streams_the_file(self):
        self.client.post("/login", data={"password": "fixture"})
        with patch("ytrec.zoom_gateway.HTTPConnection") as connection:
            self.upstream(connection, 206, "video/x-matroska", b"abcd",
                          {"Content-Range": "bytes 0-3/10", "Content-Length": "4", "Accept-Ranges": "bytes"})
            response = self.client.get("/api/zoom/files/sample.mkv", headers={"Range": "bytes=0-3"})
            self.assertEqual(206, response.status_code)
            self.assertEqual("bytes 0-3/10", response.headers["Content-Range"])
            self.assertEqual('attachment; filename="sample.mkv"', response.headers["Content-Disposition"])
            self.assertEqual(b"abcd", response.data)
            self.assertEqual("bytes=0-3", connection.return_value.request.call_args.kwargs["headers"]["Range"])
            response.close()
            connection.return_value.close.assert_called()

    def test_worker_requires_token_and_gateway_only_allows_recording_routes(self):
        self.client.post("/login", data={"password": "fixture"})
        with patch("ytrec.zoom_gateway.HTTPConnection") as connection:
            self.assertEqual(404, self.client.get("/api/zoom/login").status_code)
            self.assertEqual(415, self.client.post("/api/zoom/session", data="url=test").status_code)
            for path in ("/session/" + "a" * 32, "/files/recording.mkv", "/schedule", "/signin"):
                self.assertEqual(405, self.client.patch("/api/zoom" + path, json={}).status_code, path)
            connection.assert_not_called()
        self.assertEqual(401, self.worker.get("/api/files").status_code)
        self.assertEqual(401, self.worker.get("/api/files", headers={"Authorization": "Bearer bad"}).status_code)
        authorized = {"Authorization": "Bearer " + self.token_file.read_text().strip()}
        self.assertEqual(404, self.worker.get("/", headers=authorized).status_code)

    def test_schedule_and_delete_are_forwarded_as_json(self):
        self.client.post("/login", data={"password": "fixture"})
        with patch("ytrec.zoom_gateway.HTTPConnection") as connection:
            for path, method in (("/schedule", "POST"), ("/schedule/" + "a" * 32, "PATCH"),
                                 ("/files/recording.mkv", "DELETE"), ("/signin", "POST"), ("/signin", "DELETE")):
                self.upstream(connection, 200, "application/json", b'{"ok":true}')
                response = self.client.open("/api/zoom" + path, method=method, json={})
                self.assertEqual({"ok": True}, response.get_json())
                self.assertNotIn("Content-Disposition", response.headers)
                self.assertEqual((method, "/api" + path), connection.return_value.request.call_args.args)
                response.close()
