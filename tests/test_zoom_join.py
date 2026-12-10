import dataclasses
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ytrec.zoom_browser import JoinOptions
from ytrec.zoom_service import SIGNED_IN_MARKER, SIGNED_IN_WARNING, Meeting, ZoomRecorder, create_app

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
        open_meeting.assert_called_once_with(INVITE, "123456789", JoinOptions("Fixture Recorder", "separate-secret", True),
                                             saved_profile=False)
        self.assertEqual([], restarted.state()["scheduled"])
        self.assertNotIn("secret", restarted.schedule.path.read_text(encoding="utf-8"))

    def test_join_can_be_canceled_and_recording_requires_permission(self):
        options = {"url": INVITE, "at": time.time() + 60, "record": True}
        self.assertEqual(400, self.client.post("/api/schedule", headers=self.headers, json=options).status_code)
        response = self.client.post("/api/schedule", headers=self.headers, json={**options, "permission": True})
        jid = response.get_json()["id"]
        self.assertEqual(200, self.client.delete(f"/api/schedule/{jid}", headers=self.headers, json={}).status_code)
        self.assertEqual([], self.recorder.state()["scheduled"])

    def schedule(self, **fields):
        response = self.client.post("/api/schedule", headers=self.headers, json={
            "url": INVITE, "at": time.time() + 60, "passcode": "old-pass", "name": "Old Name", **fields,
        })
        self.assertEqual(201, response.status_code)
        return response.get_json()

    def edit(self, jid, **fields):
        return self.client.patch(f"/api/schedule/{jid}", headers=self.headers, json=fields)

    def test_editing_a_join_changes_only_the_given_fields(self):
        entry = self.schedule()
        self.assertEqual("Old Name", entry["name"])
        new_at = time.time() + 3600
        response = self.edit(entry["id"], at=new_at, name="New Name")
        self.assertEqual(200, response.status_code)
        self.assertEqual({**entry, "at": new_at, "name": "New Name"}, response.get_json())
        saved = ZoomRecorder(self.recorder.output, self.root, config_dir=self.root / "config").schedule.entries
        self.assertEqual(JoinOptions("New Name", "old-pass", False), saved[entry["id"]].options)
        self.assertEqual(INVITE, saved[entry["id"]].invite)

    def test_editing_can_replace_the_invite_and_passcode(self):
        entry = self.schedule()
        other = "https://zoom.us/j/987654321?pwd=other"
        self.assertEqual("987654321", self.edit(entry["id"], url=other, passcode="new-pass").get_json()["meeting"])
        saved = self.recorder.schedule.entries[entry["id"]]
        self.assertEqual((other, "new-pass"), (saved.invite, saved.options.passcode))

    def test_a_different_meeting_does_not_inherit_the_old_passcode(self):
        entry = self.schedule()
        self.edit(entry["id"], url="https://zoom.us/j/123456789?pwd=rotated")
        self.assertEqual("old-pass", self.recorder.schedule.entries[entry["id"]].options.passcode)
        self.edit(entry["id"], url="https://zoom.us/j/222222222")
        self.assertEqual("", self.recorder.schedule.entries[entry["id"]].options.passcode)

    def test_a_saved_passcode_can_be_removed(self):
        entry = self.schedule()
        self.assertEqual(200, self.edit(entry["id"], passcode="").status_code)
        self.assertEqual("", self.recorder.schedule.entries[entry["id"]].options.passcode)

    def test_turning_on_recording_requires_permission_but_keeping_it_does_not(self):
        entry = self.schedule()
        self.assertEqual(400, self.edit(entry["id"], record=True).status_code)
        self.assertFalse(self.recorder.schedule.entries[entry["id"]].options.record)
        self.assertTrue(self.edit(entry["id"], record=True, permission=True).get_json()["record"])
        self.assertTrue(self.edit(entry["id"], name="Renamed").get_json()["record"])
        self.assertFalse(self.edit(entry["id"], record=False).get_json()["record"])

    def test_invalid_edits_leave_the_join_unchanged(self):
        entry = self.schedule()
        for fields in ({"at": time.time() - 60}, {"at": "soon"}, {"url": "https://example.com/j/1"}, {"name": "x" * 65}):
            self.assertEqual(400, self.edit(entry["id"], **fields).status_code, fields)
        self.assertEqual([entry], self.recorder.state()["scheduled"])

    def test_editing_a_join_that_already_ran_reports_it_is_gone(self):
        entry = self.schedule()
        with patch.object(self.recorder, "_open"):
            self.recorder._run_schedule(entry["at"] + 1)
        self.assertEqual(404, self.edit(entry["id"], name="Late").status_code)
        self.assertEqual(404, self.edit(entry["id"], url="https://example.com/j/1").status_code)
        self.assertEqual([], self.recorder.state()["scheduled"])

    def test_a_due_join_waiting_for_a_busy_browser_can_still_be_edited(self):
        entry = self.schedule()
        due = dataclasses.replace(self.recorder.schedule.entries[entry["id"]], at=time.time() - 60)
        self.recorder.schedule.save({entry["id"]: due})
        response = self.edit(entry["id"], name="Renamed")
        self.assertEqual(200, response.status_code)
        self.assertEqual((due.at, "Renamed"), (response.get_json()["at"], response.get_json()["name"]))
        self.assertEqual(400, self.edit(entry["id"], at=time.time() - 30).status_code)

    def test_state_reports_how_long_the_recording_has_run(self):
        self.assertIsNone(self.recorder.state()["recording_for"])
        capture = Mock(started_at=time.time() - 65, encoder="cpu")
        self.recorder.meeting = Mock(capture=capture, join_status="")
        self.assertAlmostEqual(65, self.recorder.state()["recording_for"], delta=2)

    def test_old_schedule_files_load_as_guest_joins(self):
        path = self.root / "config" / "zoom-schedule.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([{"id": "a" * 32, "name": "123456789", "at": time.time() + 60, "invite": INVITE,
                                     "options": {"name": "Old", "passcode": "", "record": False}}]), encoding="utf-8")
        restarted = ZoomRecorder(self.recorder.output, self.root, config_dir=self.root / "config")
        self.assertFalse(restarted.schedule.entries["a" * 32].options.signed_in)
        self.assertFalse(restarted.state()["scheduled"][0]["signed_in"])

    def test_signed_in_is_saved_kept_and_editable(self):
        entry = self.schedule(signed_in=True)
        self.assertTrue(entry["signed_in"])
        self.assertTrue(self.edit(entry["id"], name="Renamed").get_json()["signed_in"])
        self.assertFalse(self.edit(entry["id"], signed_in=False).get_json()["signed_in"])
        self.assertFalse(self.schedule(signed_in="yes")["signed_in"])

    def notice(self):
        return self.recorder.state()["schedule_notice"]

    def test_the_sign_in_warning_follows_pending_signed_in_joins(self):
        entry = self.schedule(signed_in=True)
        self.assertEqual(SIGNED_IN_WARNING, self.notice())
        self.schedule()
        self.assertEqual(SIGNED_IN_WARNING, self.notice(), "a guest join must not hide it")
        # a profile left behind by a join that never signed in isn't a saved sign-in
        (self.recorder.profile_dir / "Default").mkdir(parents=True)
        self.assertEqual(SIGNED_IN_WARNING, self.notice())
        marker = self.recorder.profile_dir / SIGNED_IN_MARKER
        marker.touch()
        self.assertEqual("", self.notice(), "signing in clears it")
        marker.unlink()
        self.edit(entry["id"], signed_in=False)
        self.assertEqual("", self.notice())
        self.edit(entry["id"], signed_in=True)
        self.assertEqual(SIGNED_IN_WARNING, self.notice())
        self.client.delete(f"/api/schedule/{entry['id']}", headers=self.headers, json={})
        self.assertEqual("", self.notice())

    def test_editing_a_join_keeps_an_unread_missed_join_notice(self):
        entry = self.schedule()
        self.recorder.schedule_notice = "Missed scheduled join for meeting 999999999."
        self.edit(entry["id"], name="Renamed")
        self.assertEqual("Missed scheduled join for meeting 999999999.", self.notice())

    def test_schedule_files_with_unknown_option_fields_still_load(self):
        path = self.root / "config" / "zoom-schedule.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps([{"id": "b" * 32, "name": "123456789", "at": time.time() + 60, "invite": INVITE,
                                     "options": {"name": "Next", "passcode": "", "record": False, "signed_in": True,
                                                 "added_in_a_later_version": 1}}]), encoding="utf-8")
        restarted = ZoomRecorder(self.recorder.output, self.root, config_dir=self.root / "config")
        self.assertEqual(JoinOptions("Next", "", False, True), restarted.schedule.entries["b" * 32].options)

    def test_leaving_a_saved_profile_closes_chromium_normally_first(self):
        # a signal kills Chromium before it writes a fresh login; a normal close saves it
        calls = []
        browser = Mock()
        browser.poll.return_value = None
        browser.wait.side_effect = lambda timeout: calls.append("wait")
        devtools = Mock()
        devtools.call.side_effect = lambda method: calls.append(method)
        def pipe_closes_first(method):
            calls.append(method)
            raise OSError("Chromium closed the DevTools pipe.")
        closing = Mock()
        closing.call.side_effect = pipe_closes_first
        with patch.object(self.recorder, "_terminate", side_effect=lambda proc: calls.append("terminate")), \
             patch.object(self.recorder, "_run", side_effect=lambda args, **kw: calls.append(" ".join(args))):
            for tools, saved, expected in ((devtools, True, ["Browser.close", "wait", "terminate"]),
                                           # Chromium may drop the pipe before replying; it is still shutting down
                                           (closing, True, ["Browser.close", "wait", "terminate"]),
                                           # the sign-in browser has no pipe, so close its window like a person would
                                           (None, True, ["xdotool key --clearmodifiers ctrl+shift+w", "wait", "terminate"]),
                                           (devtools, False, ["terminate"])):
                calls.clear()
                self.recorder.meeting = Meeting("s" * 32, "Zoom", Mock(), browser, devtools=tools, saved_profile=saved)
                self.recorder._leave()
                self.assertEqual(expected, calls)

    def launch(self, **kwargs):
        """Open a session with the browser stubbed out; returns the chromium argv."""
        with patch.object(self.recorder, "healthy", return_value=True), \
             patch("ytrec.zoom_service.DevToolsPipe.launch", return_value=(Mock(), Mock())) as pipe, \
             patch.object(self.recorder, "_spawn", return_value=Mock()) as spawn:
            self.recorder._open(INVITE, "123456789", kwargs.pop("options", None), **kwargs)
        return (pipe.call_args or spawn.call_args)[0][0]

    def data_dir(self, args):
        return Path(next(a for a in args if a.startswith("--user-data-dir=")).split("=", 1)[1])

    def test_guest_join_never_uses_the_saved_profile(self):
        self.recorder.profile_dir.mkdir(parents=True)
        args = self.launch(options=JoinOptions())
        self.assertNotEqual(self.recorder.profile_dir, self.data_dir(args))
        self.assertFalse(self.recorder.meeting.saved_profile)

    def test_signed_in_join_reuses_the_saved_profile_and_clears_stale_locks(self):
        profile = self.recorder.profile_dir
        profile.mkdir(parents=True)
        for lock in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            (profile / lock).write_text("old-container", encoding="ascii")
        args = self.launch(options=JoinOptions(signed_in=True), saved_profile=True)
        self.assertEqual(profile, self.data_dir(args))
        self.assertEqual([], list(profile.glob("Singleton*")))
        self.assertFalse((profile / "join.html").exists())
        launch_dir = Path(self.recorder.meeting.launch_dir.name)
        with patch.object(self.recorder, "_terminate"):
            self.recorder._leave()
        self.assertTrue(profile.is_dir())
        self.assertFalse(launch_dir.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks")
    def test_dangling_singleton_lock_is_removed(self):
        self.recorder.profile_dir.mkdir(parents=True)
        os.symlink("old-host-12345", self.recorder.profile_dir / "SingletonLock")
        self.launch(saved_profile=True)
        self.assertFalse(os.path.lexists(self.recorder.profile_dir / "SingletonLock"))

    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_saved_profile_is_private(self):
        self.launch(saved_profile=True)
        self.assertEqual(0o700, self.recorder.profile_dir.stat().st_mode & 0o777)

    def test_scheduled_and_manual_joins_pass_the_signed_in_choice(self):
        entry = self.schedule(signed_in=True)
        with patch.object(self.recorder, "_open") as open_meeting:
            self.recorder._run_schedule(entry["at"] + 1)
        self.assertTrue(open_meeting.call_args.kwargs["saved_profile"])
        with patch.object(self.recorder, "_open", return_value="b" * 32) as open_meeting:
            self.client.post("/api/session", headers=self.headers, json={"url": INVITE, "signed_in": True})
        self.assertTrue(open_meeting.call_args.kwargs["saved_profile"])

    def test_sign_in_session_opens_zoom_signin_without_automation_or_recording(self):
        with patch.object(self.recorder, "healthy", return_value=True), \
             patch("ytrec.zoom_service.DevToolsPipe.launch", return_value=(Mock(), Mock())) as pipe, \
             patch.object(self.recorder, "_spawn", return_value=Mock()) as spawn:
            sid = self.client.post("/api/signin", headers=self.headers, json={}).get_json()["id"]
        page = (Path(self.recorder.meeting.launch_dir.name) / "join.html").read_text(encoding="utf-8")
        self.assertIn('"https://zoom.us/signin"', page)
        self.assertIn(f"--user-data-dir={self.recorder.profile_dir}", spawn.call_args[0][0])
        state = self.recorder.state()
        self.assertTrue(state["signing_in"] and state["saved_profile_open"])
        # a DevTools pipe sets navigator.webdriver, and Google then refuses the sign-in as an insecure browser
        pipe.assert_not_called()
        self.assertIsNone(self.recorder.meeting.devtools)
        self.assertEqual(409, self.client.post(f"/api/session/{sid}/record", headers=self.headers,
                                               json={"permission": True}).status_code)
        self.assertEqual(409, self.client.delete("/api/signin", headers=self.headers, json={}).status_code)
        self.assertEqual(409, self.client.post("/api/signin", headers=self.headers, json={}).status_code)

    def test_done_keeps_the_sign_in_and_sign_out_removes_it(self):
        with patch.object(self.recorder, "healthy", return_value=True), \
             patch.object(self.recorder, "_spawn", return_value=Mock()):
            self.recorder.sign_in()
        (self.recorder.profile_dir / "Default").mkdir()
        self.assertFalse(self.recorder.state()["zoom_signed_in"])
        with patch.object(self.recorder, "_terminate"):
            self.recorder.leave(self.recorder.meeting.id)
        self.assertTrue(self.recorder.state()["zoom_signed_in"])
        self.assertEqual(200, self.client.delete("/api/signin", headers=self.headers, json={}).status_code)
        self.assertFalse(self.recorder.profile_dir.exists())
        self.assertFalse(self.recorder.state()["zoom_signed_in"])
        self.assertEqual(200, self.client.delete("/api/signin", headers=self.headers, json={}).status_code)

    def test_a_sign_in_browser_that_exits_by_itself_is_not_a_saved_sign_in(self):
        with patch.object(self.recorder, "healthy", return_value=True), \
             patch.object(self.recorder, "_spawn", return_value=Mock()):
            self.recorder.sign_in()
        with patch.object(self.recorder, "_terminate"):
            self.recorder._leave("The meeting browser closed.")
        self.assertFalse(self.recorder.state()["zoom_signed_in"])

    def test_signing_in_through_the_preview_during_a_join_is_remembered(self):
        self.recorder.profile_dir.mkdir(parents=True)
        for saved_profile, steps, remembered in ((True, ["waiting", "joined"], False),
                                                 (True, ["signin", "manual", "waiting"], True)):
            (self.recorder.profile_dir / SIGNED_IN_MARKER).unlink(missing_ok=True)
            debugger = Mock()
            debugger.join_step.side_effect = steps
            meeting = Meeting("session", "123456789", Mock(), Mock(), devtools=debugger,
                              auto_join=JoinOptions(signed_in=True), saved_profile=saved_profile)
            for step in steps[:-1]:
                self.recorder._advance_join(meeting)
                self.assertFalse(self.recorder.state()["zoom_signed_in"], step)
            self.recorder._advance_join(meeting)
            self.assertEqual(remembered, self.recorder.state()["zoom_signed_in"], steps)

    def test_signing_out_with_signed_in_joins_pending_warns(self):
        self.recorder.profile_dir.mkdir(parents=True)
        (self.recorder.profile_dir / SIGNED_IN_MARKER).touch()
        self.schedule(signed_in=True)
        self.assertEqual("", self.recorder.state()["schedule_notice"])
        self.recorder.sign_out()
        self.assertEqual(SIGNED_IN_WARNING, self.recorder.state()["schedule_notice"])

    def test_a_join_due_during_sign_in_waits(self):
        entry = self.schedule()
        self.recorder.meeting = Meeting("s" * 32, "Zoom sign-in", Mock(), Mock(), saved_profile=True, signing_in=True)
        with patch.object(self.recorder, "_open") as open_meeting:
            self.recorder._run_schedule(entry["at"] + 60)
        open_meeting.assert_not_called()
        self.assertIn(entry["id"], self.recorder.schedule.entries)

    def test_sign_in_page_is_reported_and_the_join_keeps_waiting(self):
        for signed_in, expected in ((True, "Zoom wants a signed-in account. Sign in through the preview, or for Google sign-in leave and use Sign in to Zoom."),
                                    (False, "This meeting needs a signed-in Zoom account. Schedule it with Join signed in.")):
            debugger = Mock()
            debugger.join_step.return_value = "signin"
            meeting = Meeting("session", "123456789", Mock(), Mock(), devtools=debugger,
                              auto_join=JoinOptions(signed_in=signed_in))
            self.recorder._advance_join(meeting)
            self.assertEqual(expected, meeting.join_status)
            self.assertIsNotNone(meeting.auto_join)

    def test_back_reaches_the_server_browser_but_other_alt_keys_do_not(self):
        self.recorder.meeting = Meeting("a" * 32, "Zoom sign-in", Mock(), Mock())
        with patch.object(self.recorder, "_run") as run:
            response = self.client.post(f"/api/session/{'a' * 32}/input", headers=self.headers,
                                        json={"action": "key", "key": "alt+Left"})
            self.assertEqual(200, response.status_code)
            run.assert_called_once_with(["xdotool", "key", "--clearmodifiers", "alt+Left"], input_data=None)
            for key in ("alt+F4", "alt+Right", "ctrl+w"):
                self.assertEqual(400, self.client.post(f"/api/session/{'a' * 32}/input", headers=self.headers,
                                                       json={"action": "key", "key": key}).status_code, key)
            run.assert_called_once()

    def test_back_is_refused_while_recording(self):
        # going back in a meeting leaves the call while the capture keeps running
        self.recorder.meeting = Meeting("a" * 32, "123456789", Mock(), Mock(), capture=Mock())
        with patch.object(self.recorder, "_run") as run:
            response = self.client.post(f"/api/session/{'a' * 32}/input", headers=self.headers,
                                        json={"action": "key", "key": "alt+Left"})
        self.assertEqual(409, response.status_code)
        run.assert_not_called()

    def test_done_repeats_the_close_shortcut_until_chromium_exits(self):
        # Ctrl+Shift+W closes only the focused window, e.g. a sign-in popup, so press it again
        calls = []
        browser = Mock()
        browser.poll.return_value = None
        waits = iter([subprocess.TimeoutExpired("chromium", 3), None])
        def wait(timeout):
            calls.append(f"wait {timeout}")
            outcome = next(waits)
            if outcome:
                raise outcome
        browser.wait.side_effect = wait
        self.recorder.meeting = Meeting("s" * 32, "Zoom sign-in", Mock(), browser, saved_profile=True)
        with patch.object(self.recorder, "_terminate", side_effect=lambda proc: calls.append("terminate")), \
             patch.object(self.recorder, "_run", side_effect=lambda args, **kw: calls.append(args[-1])):
            self.recorder._leave()
        self.assertEqual(["ctrl+shift+w", "wait 3", "ctrl+shift+w", "wait 3", "terminate"], calls)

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
