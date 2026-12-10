# Zoom Sign-in Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the owner sign in to Zoom once from the dashboard, and let joins marked **Join signed in** (scheduled, automatic or manual) open in that saved browser profile.

**Architecture:** The Zoom worker keeps one persistent Chromium profile at `<config_dir>/zoom-profile/`. A sign-in session and signed-in joins launch Chromium with that folder as `--user-data-dir`. Guest joins keep a throwaway profile. The launch page moves into a per-launch temp folder that is always deleted. The dashboard reaches the new worker routes through the existing gateway allowlist.

**Tech Stack:** Python 3 / Flask (worker and dashboard), Chromium driven over the DevTools pipe, vanilla JS in `ytrec/templates/zoom_panel.html`, `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-09-zoom-sign-in-design.md`

## Global Constraints

- Saved profile path: `(config_dir or runtime) / "zoom-profile"`, created with mode `0o700`.
- Sign-in page: `https://zoom.us/signin`.
- `JoinOptions.signed_in: bool = False`, so schedule files written before this change still load.
- Guest joins never use the saved profile.
- Delete `Singleton*` entries in the saved profile before every launch that uses it. They can be dangling symlinks.
- Sign-in and sign-out are refused (409) while the saved profile is open in the browser.
- Expired-session status text, verbatim: `Zoom wants a signed-in account. Sign in through the preview.`
- A signed-in join with no saved sign-in is accepted. It only sets a schedule warning, never an error.
- Repo files use CRLF line endings. Edit with the Edit tool, not scripts that read with `newline=""`.
- Run tests with: `"$PY" -m unittest discover -s tests` (`$PY` is the project's test venv Python).
- Windows test runs: `os.killpg` does not exist, so tests that call `_leave` patch `ZoomRecorder._terminate`. Tests that launch patch `ytrec.zoom_service.DevToolsPipe.launch` and `ZoomRecorder._spawn`, and set `healthy` to return True.

## Review Focus

1. **A container restart leaves `SingletonLock` as a dangling symlink.** The next signed-in launch must still remove it. This is POSIX-only, so its test is skipped on Windows (Task 2).
2. **A guest join right after a sign-in session must not see the account.** Its `--user-data-dir` must not be the saved profile (Task 2).
3. **A scheduled join that comes due while the sign-in session is open waits.** It must not be opened or dropped before `LATE_WINDOW` (Task 3).
4. **Signing out while signed-in joins are still scheduled must leave a schedule warning.** Otherwise the owner learns about it only when the join stalls (Task 3).
5. **During single sign-on the browser is on a non-Zoom host** (for example `accounts.google.com`). The automation must report `manual` and click nothing there (Task 4 browser check).

---

### Task 1: `signed_in` join option, schedule and edit

**Files:**

- Modify: `ytrec/zoom_browser.py` (`JoinOptions`)
- Modify: `ytrec/zoom_service.py` (`join_options`, `schedule_join`, `edit_join`, new `_profile_saved`, `self.profile_dir` in `__init__`)
- Modify: `ytrec/zoom_schedule.py` (`ScheduledJoin.summary`)
- Test: `tests/test_zoom_join.py`

**Interfaces:**

- Produces:
  - `JoinOptions(name, passcode, record, signed_in=False)`
  - `ZoomRecorder.profile_dir: Path`
  - `ZoomRecorder._profile_saved() -> bool`, true when the folder exists and has any entry
  - `SIGNED_IN_WARNING`, a module constant in `zoom_service.py`
  - `summary()` gains `"signed_in": bool`

- [ ] **Step 1: Write the failing tests**

```python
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

def test_signed_in_join_without_a_saved_sign_in_warns(self):
    self.schedule(signed_in=True)
    self.assertEqual(SIGNED_IN_WARNING, self.recorder.state()["schedule_notice"])
    self.schedule()
    self.assertEqual("", self.recorder.state()["schedule_notice"])
    (self.recorder.profile_dir / "Default").mkdir(parents=True)
    self.schedule(signed_in=True)
    self.assertEqual("", self.recorder.state()["schedule_notice"])
```

Add `import json` and import `SIGNED_IN_WARNING` from `ytrec.zoom_service`.

- [ ] **Step 2: Run and confirm they fail**

Run: `"$PY" -m unittest tests.test_zoom_join -k signed_in -k guest_joins`
Expected: FAIL / ERROR (`signed_in` unknown, `SIGNED_IN_WARNING` missing).

- [ ] **Step 3: Implement**

- `JoinOptions` gets `signed_in: bool = False`.
- `join_options` sets `signed_in = data.get("signed_in", False) is True`.
- `edit_join` passes `"signed_in": changes.get("signed_in", saved.signed_in)`.
- `summary()` adds `"signed_in": self.options.signed_in`.
- In `__init__`, set `self.profile_dir = (config_dir or runtime) / "zoom-profile"`. Don't create it here.
- `SIGNED_IN_WARNING = "Saved. Sign in to Zoom before this join runs, or it will stop at Zoom's sign-in page."`
- `schedule_join` and `edit_join` set `self.schedule_notice` to `SIGNED_IN_WARNING` when the saved entry is signed-in and `not self._profile_saved()`, otherwise `""`. `edit_join` currently leaves the notice alone, so it changes too.

- [ ] **Step 4: Run the whole suite**

Run: `"$PY" -m unittest discover -s tests`
Expected: all pass.

- [ ] **Step 5: Commit** `Add a Join signed in option to Zoom joins`

---

### Task 2: Launch signed-in joins in the saved profile

**Files:**

- Modify: `ytrec/zoom_service.py`:
  - `Meeting`
  - `open`, `_open`, `_run_schedule`, `_leave`
  - `/api/session` route
- Test: `tests/test_zoom_join.py`

**Interfaces:**

- Consumes: `ZoomRecorder.profile_dir` (Task 1).
- Produces:
  - `Meeting` fields:
    - `launch_dir: tempfile.TemporaryDirectory`, renamed from `profile`; it keeps the same position
    - `saved_profile: bool = False`
    - `signing_in: bool = False`
  - `ZoomRecorder.open(url: str, options: JoinOptions | None = None, saved_profile: bool = False) -> str`
  - `ZoomRecorder._open(invite: str, name: str, options: JoinOptions | None, *, saved_profile: bool = False, signing_in: bool = False) -> str`
  - `ZoomRecorder._prepare_profile() -> Path`: creates `profile_dir` with mode `0o700`, removes `Singleton*`, returns the path.

- [ ] **Step 1: Write the failing tests**

```python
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

@unittest.skipUnless(hasattr(os, "symlink") and os.name == "posix", "POSIX symlinks")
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
```

Update `test_scheduled_join_survives_restart_and_redacts_credentials`: it now expects `open_meeting.assert_called_once_with(INVITE, "123456789", JoinOptions(...), saved_profile=False)`.

- [ ] **Step 2: Run and confirm they fail**

Run: `"$PY" -m unittest tests.test_zoom_join`
Expected: the new tests fail (no `saved_profile` keyword, `join.html` inside the profile).

- [ ] **Step 3: Implement**

`_open` always creates `launch_dir = tempfile.TemporaryDirectory(prefix="browser-", dir=self.runtime)` and writes `join.html` into it. `--user-data-dir` is:

- `self._prepare_profile()` when `saved_profile`;
- otherwise `Path(launch_dir.name) / "profile"`, a fresh profile inside the throwaway folder.

Other changes:

- Store `saved_profile` and `signing_in` on the `Meeting`.
- `_leave` cleans up `launch_dir` only.
- `_run_schedule` passes `saved_profile=entry.options.signed_in`.
- The `/api/session` route passes `saved_profile=data.get("signed_in") is True`. For automatic joins, use `options.signed_in`, which comes from the same field.
- `_prepare_profile` uses `mkdir(mode=0o700, parents=True, exist_ok=True)`, then `os.chmod(path, 0o700)`. For each `path.glob("Singleton*")`, call `entry.unlink(missing_ok=True)`, which also removes dangling symlinks. An `OSError` from it reaches the existing `except OSError` in `_open`, which cleans up `launch_dir`.

- [ ] **Step 4: Run the whole suite.** Expected: all pass. The POSIX-only tests are skipped on Windows.

- [ ] **Step 5: Commit** `Open signed-in Zoom joins in a saved browser profile`

---

### Task 3: Sign-in session, sign-out and state

**Files:**

- Modify: `ytrec/zoom_service.py` (new `sign_in`, `sign_out`; `record`; `state`; routes)
- Modify: `ytrec/zoom_gateway.py` (`ROUTES`)
- Test: `tests/test_zoom_join.py`, `tests/test_zoom_gateway.py`

**Interfaces:**

- Consumes: `_open(..., saved_profile=, signing_in=)`, `_prepare_profile()`, `_profile_saved()`, `SIGNED_IN_WARNING`.
- Produces:
  - `ZoomRecorder.sign_in() -> str` (session id)
  - `ZoomRecorder.sign_out() -> None`
  - `SIGNIN_URL = "https://zoom.us/signin"`
  - `state()` gains `zoom_signed_in: bool`, `signing_in: bool` and `saved_profile_open: bool`
  - Worker routes `POST /api/signin` (201, `{"id": ...}`) and `DELETE /api/signin` (`{"ok": true}`)
  - Gateway route entry `(r"signin", {"POST", "DELETE"}, "application/json")`
  - **Done** is the existing `DELETE /api/session/<id>`; no new route.

- [ ] **Step 1: Write the failing tests**

```python
def test_sign_in_session_opens_zoom_signin_without_automation_or_recording(self):
    with patch.object(self.recorder, "healthy", return_value=True), \
         patch.object(self.recorder, "_spawn", return_value=Mock()) as spawn:
        sid = self.client.post("/api/signin", headers=self.headers, json={}).get_json()["id"]
    page = (Path(self.recorder.meeting.launch_dir.name) / "join.html").read_text(encoding="utf-8")
    self.assertIn('"https://zoom.us/signin"', page)
    self.assertIn(f"--user-data-dir={self.recorder.profile_dir}", spawn.call_args[0][0])
    state = self.recorder.state()
    self.assertTrue(state["signing_in"] and state["saved_profile_open"])
    self.assertIsNone(self.recorder.meeting.devtools)
    self.assertEqual(409, self.client.post(f"/api/session/{sid}/record", headers=self.headers,
                                           json={"permission": True}).status_code)
    self.assertEqual(409, self.client.delete("/api/signin", headers=self.headers, json={}).status_code)
    self.assertEqual(409, self.client.post("/api/signin", headers=self.headers, json={}).status_code)

def test_done_keeps_the_sign_in_and_sign_out_removes_it(self):
    with patch.object(self.recorder, "healthy", return_value=True), patch.object(self.recorder, "_spawn"):
        self.recorder.sign_in()
    (self.recorder.profile_dir / "Default").mkdir()
    with patch.object(self.recorder, "_terminate"):
        self.recorder.leave(self.recorder.meeting.id)
    self.assertTrue(self.recorder.state()["zoom_signed_in"])
    self.assertEqual(200, self.client.delete("/api/signin", headers=self.headers, json={}).status_code)
    self.assertFalse(self.recorder.profile_dir.exists())
    self.assertFalse(self.recorder.state()["zoom_signed_in"])
    self.assertEqual(200, self.client.delete("/api/signin", headers=self.headers, json={}).status_code)

def test_signing_out_with_signed_in_joins_pending_warns(self):
    self.recorder.profile_dir.mkdir(parents=True)
    (self.recorder.profile_dir / "Default").mkdir()
    self.schedule(signed_in=True)
    self.recorder.sign_out()
    self.assertEqual(SIGNED_IN_WARNING, self.recorder.state()["schedule_notice"])

def test_a_join_due_during_sign_in_waits(self):
    entry = self.schedule()
    self.recorder.meeting = Meeting("s" * 32, "Zoom sign-in", Mock(), Mock(), saved_profile=True, signing_in=True)
    with patch.object(self.recorder, "_open") as open_meeting:
        self.recorder._run_schedule(entry["at"] + 60)
    open_meeting.assert_not_called()
    self.assertIn(entry["id"], self.recorder.schedule.entries)
```

In `tests/test_zoom_gateway.py`, add `("/signin", "POST")` and `("/signin", "DELETE")` to the forwarded list, and `"/signin"` with PATCH to the 405 list.

- [ ] **Step 2: Run and confirm they fail.** Expected: 404s on `/api/signin` and missing state keys.

- [ ] **Step 3: Implement**

- `sign_in()` takes the lock and returns `self._open(SIGNIN_URL, "Zoom sign-in", None, saved_profile=True, signing_in=True)`. The existing 409 covers an open meeting.
- `sign_out()` takes the lock:
  - If `self.meeting and self.meeting.saved_profile`, raise `ServiceError("Close the signed-in Zoom browser before signing out.", 409)`.
  - Otherwise `shutil.rmtree(self.profile_dir, ignore_errors=False)` when it exists.
  - Set `schedule_notice = SIGNED_IN_WARNING` if any pending entry has `options.signed_in`.
- `record()`: after `_require`, raise `ServiceError("Finish signing in to Zoom before recording.", 409)` when `meeting.signing_in`.
- State fields:
  - `zoom_signed_in` is `self._profile_saved()`
  - `signing_in` is `bool(meeting and meeting.signing_in)`
  - `saved_profile_open` is `bool(meeting and meeting.saved_profile)`

- [ ] **Step 4: Run the whole suite.** Expected: all pass.

- [ ] **Step 5: Commit** `Add a Zoom sign-in session and sign-out`

---

### Task 4: Recognize Zoom's sign-in page during a join

**Files:**

- Modify: `ytrec/zoom_browser.py` (`JOIN_STEP`)
- Modify: `ytrec/zoom_service.py` (`_advance_join` status map)
- Test: `tests/test_zoom_join.py`
- Check (not committed): a headless Edge script in the scratchpad

**Interfaces:**

- Produces: a new `JOIN_STEP` return value, `"signin"`.

- [ ] **Step 1: Write the failing test**

```python
def test_sign_in_page_is_reported_and_the_join_keeps_waiting(self):
    for signed_in, expected in ((True, "Zoom wants a signed-in account. Sign in through the preview."),
                                (False, "This meeting needs a signed-in Zoom account. Schedule it with Join signed in.")):
        debugger = Mock()
        debugger.join_step.return_value = "signin"
        meeting = Meeting("session", "123456789", Mock(), Mock(), devtools=debugger,
                          auto_join=JoinOptions(signed_in=signed_in))
        self.recorder._advance_join(meeting)
        self.assertEqual(expected, meeting.join_status)
        self.assertIsNotNone(meeting.auto_join)
```

The guest-join wording is my call: the design gives one message, and a guest needs a different next step.

- [ ] **Step 2: Run and confirm it fails.** Expected: the generic "Check the browser preview…" status.

- [ ] **Step 3: Implement**

In `JOIN_STEP`, right after the hostname guard and before the "join from browser" check, compute the page text and return `"signin"` in either case:

- `location.pathname` matches `/^\/signin(?:\/|$)/`;
- the page text matches `/authorized attendees only|sign in to join|only signed-in users/`.

In `_advance_join`, map `"signin"` to one of the two strings above, chosen by `options.signed_in`.

- [ ] **Step 4: Run the suite, then the browser check**

Write a scratchpad script: Playwright, `channel="msedge"`, headless.

- Use `page.route("https://zoom.us/**")` to serve fixture HTML, open it, and evaluate `f"({JOIN_STEP})({{name:'x', passcode:''}})"`.
- Expect:
  - `https://zoom.us/signin` gives `"signin"`
  - a `/wc/join/123` page with "This meeting is for authorized attendees only" gives `"signin"`
  - a waiting-room page still gives `"waiting"`
  - a route on `https://accounts.google.com/` with a "Join" button gives `"manual"`, and the button's click handler did not run (Review Focus 5)

- [ ] **Step 5: Commit** `Report Zoom's sign-in page during automatic joins`

---

### Task 5: Dashboard controls and docs

**Files:**

- Modify: `ytrec/templates/zoom_panel.html`
- Modify: `README.md`, `zoom-service/README.md`
- Check (not committed): headless Edge script in the scratchpad, extending `indicator_fix_check.py`'s setup

**Interfaces:**

- Consumes:
  - state fields `zoom_signed_in`, `signing_in` and `saved_profile_open`
  - routes `POST /signin` and `DELETE /signin` through `/api/zoom`
  - `signed_in` in the join, schedule and edit request bodies
  - `signed_in` in schedule summaries

- [ ] **Step 1: Markup**

- **Join form:** add `<label><input id="zoom-signedIn" type="checkbox"> Join signed in</label>` to the row with the join time. Its value is sent for automatic, scheduled and manual joins, and it is not reset after a submit.
- **Edit dialog:** add an `editSignedIn` checkbox next to `editRecord`.
- **Join section:** add a row `<p id="zoom-account" class="secondary"></p>` with two buttons, `zoom-signIn` "Sign in to Zoom" and `zoom-signOut` "Sign out of Zoom".

- [ ] **Step 2: Behavior in `render()` and handlers**

- **Account text:**
  - while signing in: `Signing in to Zoom.`
  - with a saved sign-in: `Zoom sign-in saved for signed-in joins.`
  - otherwise: `No Zoom sign-in saved.`
- **Buttons:**
  - `signIn` is disabled when `pending || active || !connected`.
  - `signOut` is hidden unless `zoom_signed_in`, and disabled when `pending || saved_profile_open`.
- **Handlers:**
  - `signIn` calls `change("/signin", "POST", {})`.
  - `signOut` asks `confirm("Remove the saved Zoom sign-in?")`, then calls `change("/signin", "DELETE", {})`.
- **While `current.signing_in`:**
  - Hide `permission`, `duration`, `record` and `stop` together with their labels: wrap them in one element and hide that.
  - Relabel `leave` as `Done`.
  - Status text: `Sign in to Zoom in the preview, then click Done.`
- **Scheduled entry title:** append the words “· Signed in” when `entry.signed_in`.
- **Edit dialog:** `openEdit` sets `editSignedIn` from `entry.signed_in`. The submit handler sends `signed_in` only when it changed.

- [ ] **Step 3: Docs**

In both READMEs, under the data-folder description, add:

> `zoom-settings/zoom-profile/` holds a working Zoom login when you use **Sign in to Zoom**. Protect it like a password, and use **Sign out of Zoom** to remove it.

Explain **Join signed in** next to the existing scheduled-join notes.

- [ ] **Step 4: Browser check**

Reuse the setup of `indicator_fix_check.py` (real worker app and dashboard, headless Edge). Assert:

1. **Sign in to Zoom** shows the session panel with **Done**. The record controls are hidden, and the account line reads `Signing in to Zoom.`
2. **Done** closes the session. With a file placed in `profile_dir`, the account line reads `Zoom sign-in saved for signed-in joins.` and **Sign out** is visible.
3. Scheduling with **Join signed in** checked shows “· Signed in” in the list. The edit dialog opens with the box checked, and unchecking it and saving makes the server's `options.signed_in` False.
4. **Sign out**, accepting the confirm, removes `profile_dir`.
5. There is no horizontal overflow at a 360 px width.

- [ ] **Step 5: Run the whole suite, then commit** `Add Zoom sign-in controls to the dashboard`
