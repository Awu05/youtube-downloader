"""Guest join controls over Chromium's private DevTools pipes."""
from __future__ import annotations

import json
import os
import re
import select
import subprocess
import sys
import time
from contextlib import ExitStack
from dataclasses import dataclass
from urllib.parse import urlsplit

ZOOM_HOST = re.compile(r"(?:[a-z0-9-]+\.)*zoom\.(?:us|com)")

JOIN_STEP = r"""
({name, passcode}) => {
  if (location.protocol !== "https:" || !/^(?:[a-z0-9-]+\.)*zoom\.(?:us|com)$/.test(location.hostname)) return "manual";
  if (/^\/signin(?:\/|$)/.test(location.pathname)) return "signin";
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === "visible"
    && !el.closest('[aria-hidden="true"], [hidden]');
  const label = el => (el.getAttribute("aria-label") || el.innerText || el.value || el.title || "")
    .trim().replace(/\s+/g, " ").toLowerCase();
  const controls = [...document.querySelectorAll('button, a, [role="button"], input[type="submit"]')].filter(visible);
  const find = pattern => controls.find(el => pattern.test(label(el)) && !el.disabled && el.getAttribute("aria-disabled") !== "true");
  const click = el => { el.click(); return "joining"; };
  const fromBrowser = find(/^join from (?:your )?browser$/);
  if (fromBrowser) return click(fromBrowser);
  if (!/^\/wc\/(?:join\/)?\d+(?:\/|$)/.test(location.pathname)) return "manual";
  const leave = find(/^leave(?: meeting| webinar)?(?: \([^)]*\))?$/);
  if (leave) {
    const computer = find(/^join (?:with )?computer audio$|^join audio by computer$/);
    if (computer) return click(computer);
    const audio = find(/^join audio$/);
    if (audio) return click(audio);
    return find(/^(?:unmute|mute)(?: (?:my )?audio)?(?:[\s,.(]|$)/) ? "joined" : "in-meeting";
  }
  const body = (document.body?.innerText || "").toLowerCase();
  // after the in-meeting check, so a meeting topic or banner with these words can't stall a joined call
  if (/authorized attendees only|authenticated users only|only (?:signed-in|authenticated) users/.test(body)) return "signin";
  if (/host will let you in|waiting room|waiting for (?:the )?host|wait for (?:the )?host/.test(body)) return "waiting";
  if (/incorrect passcode|invalid passcode|wrong passcode/.test(body)) return "passcode";
  const inputs = [...document.querySelectorAll('input:not([type=hidden])')].filter(el => visible(el) && !el.disabled);
  const fieldText = el => [el.id, el.name, el.placeholder, el.getAttribute("aria-label"), ...Array.from(el.labels || [], l => l.innerText)]
    .join(" ").replace(/[-_]/g, " ").toLowerCase();
  const pass = inputs.find(el => /passcode|meeting password|\bpwd\b/.test(fieldText(el)));
  const displayName = inputs.find(el => /your name|display name|input for name|\busername\b/.test(fieldText(el))
    && !/email|password|sign in/.test(fieldText(el)));
  if (pass && !pass.value && !passcode) return "passcode";
  const fill = (el, value) => {
    if (!el || el.value || !value) return;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(el, value);
    el.dispatchEvent(new Event("input", {bubbles: true}));
    el.dispatchEvent(new Event("change", {bubbles: true}));
  };
  fill(displayName, name);
  fill(pass, passcode);
  if (inputs.some(el => el.required && !el.value)) return "manual";
  const join = find(/^join(?: meeting| webinar)?$/);
  if (join && (displayName || pass) && window.__ytrecJoinButton !== join) {
    window.__ytrecJoinButton = join;
    return click(join);
  }
  return "manual";
}
"""


@dataclass(frozen=True)
class JoinOptions:
    name: str = "Meeting Recorder"
    passcode: str = ""
    record: bool = False
    signed_in: bool = False


class DevToolsPipe:
    def __init__(self, incoming: int, outgoing: int):
        self.incoming, self.outgoing = incoming, outgoing
        self.sequence = 0
        self.buffer = bytearray()
        self.target = self.session = ""
        self.audio_origins: set[tuple[str, str]] = set()

    @classmethod
    def launch(cls, args: list[str], env: dict[str, str]):
        with ExitStack() as cleanup:
            child_read, outgoing = os.pipe()
            cleanup.callback(os.close, outgoing)
            with ExitStack() as child:
                child.callback(os.close, child_read)
                incoming, child_write = os.pipe()
                cleanup.callback(os.close, incoming)
                child.callback(os.close, child_write)
                process = subprocess.Popen(
                    [sys.executable, "-m", __name__, str(child_read), str(child_write), *args,
                     "--remote-debugging-pipe"],
                    env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    pass_fds=(child_read, child_write), start_new_session=True,
                )
            cleanup.pop_all()
        return process, cls(incoming, outgoing)

    def close(self) -> None:
        os.close(self.incoming)
        os.close(self.outgoing)

    def call(self, method: str, params: dict | None = None, *, session: str = "") -> dict:
        self.sequence += 1
        message = {"id": self.sequence, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        data = json.dumps(message).encode() + b"\0"
        deadline = time.monotonic() + 1.5
        while data:
            if not select.select([], [self.outgoing], [], max(0, deadline - time.monotonic()))[1]:
                raise TimeoutError("Chromium did not respond.")
            data = data[os.write(self.outgoing, data[:4096]):]
        while time.monotonic() < deadline:
            if (split := self.buffer.find(0)) >= 0:
                reply = json.loads(self.buffer[:split])
                del self.buffer[:split + 1]
                if reply.get("id") == self.sequence:
                    return reply.get("result", {})
            elif select.select([self.incoming], [], [], max(0, deadline - time.monotonic()))[0]:
                chunk = os.read(self.incoming, 65536)
                if not chunk:
                    raise OSError("Chromium closed the DevTools pipe.")
                self.buffer.extend(chunk)
        raise TimeoutError("Chromium did not respond.")

    def join_step(self, options: JoinOptions) -> str:
        targets = self.call("Target.getTargets").get("targetInfos", [])
        pages = [target for target in targets if target["type"] == "page"]
        zoom = [page for page in pages if ZOOM_HOST.fullmatch(urlsplit(page["url"]).hostname or "")]
        if not zoom:
            return "manual" if any(page["url"].startswith("https://") for page in pages) else "joining"
        page = max(zoom, key=lambda item: urlsplit(item["url"]).path.startswith("/wc/"))
        target, url = page["targetId"], urlsplit(page["url"])
        if self.target != target:
            self.session = self.call("Target.attachToTarget", {"targetId": target, "flatten": True}).get("sessionId", "")
            self.target = target if self.session else ""
            if self.session:
                self.call("Target.activateTarget", {"targetId": target})
        if not self.session:
            return "joining"
        if url.scheme == "https" and url.path.startswith("/wc/"):
            origin = f"https://{url.netloc}"
            context = page.get("browserContextId", "")
            if (origin, context) not in self.audio_origins:
                permission = {"permission": {"name": "microphone"}, "setting": "granted", "origin": origin}
                if context:
                    permission["browserContextId"] = context
                self.call("Browser.setPermission", permission)
                self.audio_origins.add((origin, context))
        values = json.dumps({"name": options.name, "passcode": options.passcode})
        result = self.call("Runtime.evaluate", {
            "expression": f"({JOIN_STEP})({values})", "returnByValue": True, "userGesture": True,
        }, session=self.session)
        if not result:
            self.target = self.session = ""
        return result.get("result", {}).get("value", "joining")


if __name__ == "__main__":
    import fcntl

    read, write = (fcntl.fcntl(int(fd), fcntl.F_DUPFD_CLOEXEC, 5) for fd in sys.argv[1:3])
    for fd in map(int, sys.argv[1:3]):
        os.close(fd)
    os.dup2(read, 3)
    os.dup2(write, 4)
    os.execvp(sys.argv[3], sys.argv[3:])
