"""Single-user password login for the dashboard.

Set YTREC_PASSWORD to turn it on. Without it the dashboard is open (fine on localhost only).
"""
from __future__ import annotations

import hmac
import logging
import os
import secrets
import threading
import time
from datetime import timedelta
from pathlib import Path

from flask import Flask, jsonify, redirect, render_template, request, session, url_for

log = logging.getLogger("ytrec.auth")

OPEN_PATHS = {"/login", "/healthz", "/favicon.svg", "/favicon.ico"}
MAX_FAILURES = 5          # wrong passwords allowed per address ...
LOCKOUT_SECONDS = 300     # ... within this window, then locked out until it passes


def _safe_next(nxt: str) -> str:
    """Only same-site paths. Browsers treat a backslash like '/', so '/<backslash>evil.com' would leave the site."""
    nxt = nxt or "/"
    if not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt or any(ord(c) < 32 for c in nxt):
        return "/"
    return nxt


class _Throttle:
    """Counts failed logins per client address without blocking server threads."""

    def __init__(self):
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, ip: str, now: float) -> list[float]:
        fails = [t for t in self._fails.get(ip, []) if now - t < LOCKOUT_SECONDS]
        if fails:
            self._fails[ip] = fails
        else:
            self._fails.pop(ip, None)
        return fails

    def retry_after(self, ip: str) -> int:
        """Seconds until this address may try again (0 = allowed now)."""
        now = time.time()
        with self._lock:
            fails = self._recent(ip, now)
            return int(LOCKOUT_SECONDS - (now - fails[0])) + 1 if len(fails) >= MAX_FAILURES else 0

    def fail(self, ip: str) -> None:
        now = time.time()
        with self._lock:
            self._recent(ip, now)
            self._fails.setdefault(ip, []).append(now)
            if len(self._fails) > 10000:   # bound memory under a flood of addresses
                self._fails.clear()

    def reset(self, ip: str) -> None:
        with self._lock:
            self._fails.pop(ip, None)


def _secret_key(config_dir: Path) -> str:
    """YTREC_SECRET, or a random key generated once and kept next to config.json."""
    if os.environ.get("YTREC_SECRET"):
        return os.environ["YTREC_SECRET"]
    f = config_dir / "secret.key"
    try:
        return f.read_text().strip()
    except OSError:
        key = secrets.token_hex(32)
        config_dir.mkdir(parents=True, exist_ok=True)
        f.write_text(key)
        try:
            f.chmod(0o600)
        except OSError:
            pass
        return key


def init_auth(app: Flask, config_dir: Path) -> None:
    password = os.environ.get("YTREC_PASSWORD", "")
    app.secret_key = _secret_key(config_dir)
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        # set YTREC_SECURE_COOKIES=1 when serving over HTTPS (e.g. behind a reverse proxy)
        SESSION_COOKIE_SECURE=os.environ.get("YTREC_SECURE_COOKIES", "") in ("1", "true", "yes"),
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    )
    app.config["AUTH_ENABLED"] = bool(password)
    throttle = _Throttle()
    if not password:
        log.warning("YTREC_PASSWORD is not set: the dashboard has no login. "
                    "Only run it like this on localhost.")

    @app.before_request
    def require_login():
        if not password or request.path in OPEN_PATHS or session.get("auth"):
            return None
        if request.path.startswith("/api/"):
            return jsonify(error="login required"), 401
        return redirect(url_for("login", next=request.full_path if request.query_string else request.path))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if not password:
            return redirect("/")
        error, ip = "", request.remote_addr or "?"
        if request.method == "POST":
            wait = throttle.retry_after(ip)
            if wait:
                error = f"Too many wrong passwords. Try again in {max(1, wait // 60)} min."
                return render_template("login.html", error=error), 429
            if hmac.compare_digest(request.form.get("password", "").encode(), password.encode()):
                throttle.reset(ip)
                session.clear()
                session["auth"] = True
                session.permanent = True
                return redirect(_safe_next(request.args.get("next", "/")))
            throttle.fail(ip)
            log.warning("failed login from %s", ip)
            error = "Wrong password."
        return render_template("login.html", error=error)

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))
