import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ytrec.zoom_browser import JoinOptions
from ytrec.zoom_service import Meeting, ZoomRecorder, create_app

INVITE = "https://team.zoom.us/j/123456789?pwd=private-invite"


class ZoomJoinTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.recorder = ZoomRecorder(self.root / "output", self.root, config_dir=self.root / "config")
        token = self.root / "token"
        token.write_text("fixture", encoding="ascii")
        env = patch.dict(os.environ, {"ZOOM_TOKEN_FILE": str(token)})
        env.start()
        self.addCleanup(env.stop)
        self.client = create_app(self.recorder, self.root / "config").test_client()
        self.headers = {"Authorization": "Bearer fixture"}

    def test_scheduled_join_survives_restart_and_redacts_credentials(self):
        result = self.client.post("/api/schedule", headers=self.headers, json={
            "url": INVITE, "at": time.time() + 60, "passcode": "separate-secret",
            "record": True, "permission": True, "name": "Fixture Recorder",
        })
        self.assertEqual(201, result.status_code)
        data = result.get_json()
        self.assertNotIn("private", result.get_data(as_text=True))
        restarted = ZoomRecorder(self.recorder.output, self.root, config_dir=self.root / "config")
        self.assertEqual([data], restarted.state()["scheduled"])
        with patch.object(restarted, "_open") as open_meeting:
            restarted._run_schedule(data["at"] - 1)
            open_meeting.assert_not_called()
            restarted._run_schedule(data["at"] + 1)
        open_meeting.assert_called_once_with(INVITE, "123456789", JoinOptions("Fixture Recorder", "separate-secret", True))
        self.assertEqual([], restarted.state()["scheduled"])
        self.assertNotIn("secret", restarted.schedule.path.read_text(encoding="utf-8"))

    def test_join_can_be_canceled_and_recording_requires_permission(self):
        options = {"url": INVITE, "at": time.time() + 60, "record": True}
        self.assertEqual(400, self.client.post("/api/schedule", headers=self.headers, json=options).status_code)
        response = self.client.post("/api/schedule", headers=self.headers, json={**options, "permission": True})
        jid = response.get_json()["id"]
        self.assertEqual(200, self.client.delete(f"/api/schedule/{jid}", headers=self.headers, json={}).status_code)
        self.assertEqual([], self.recorder.state()["scheduled"])

    def test_auto_record_waits_for_computer_audio(self):
        debugger = Mock()
        debugger.join_step.side_effect = ["waiting", "in-meeting", "joined"]
        meeting = Meeting("session", "123456789", Mock(), Mock(), devtools=debugger, auto_join=JoinOptions(record=True))
        with patch.object(self.recorder, "_begin_recording") as capture:
            self.recorder._advance_join(meeting)
            self.recorder._advance_join(meeting)
            capture.assert_not_called()
            self.recorder._advance_join(meeting)
            capture.assert_called_once_with(meeting, 0)
        self.assertIsNone(meeting.auto_join)

    def test_only_authenticated_users_can_delete_a_published_recording(self):
        name = "2026-12-04_090000-123456789-abcd1234.mkv"
        path = self.recorder.output / name
        path.write_bytes(b"recording")
        version = self.recorder.state()["files_version"]
        self.assertEqual(401, self.client.delete(f"/api/files/{name}", json={}).status_code)
        self.assertTrue(path.is_file())
        self.assertEqual(200, self.client.delete(f"/api/files/{name}", headers=self.headers, json={}).status_code)
        self.assertFalse(path.exists())
        self.assertNotEqual(version, self.recorder.state()["files_version"])
        self.assertEqual(404, self.client.delete(f"/api/files/{name}", headers=self.headers, json={}).status_code)
