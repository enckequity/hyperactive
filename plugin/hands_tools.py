"""The ha_device_* tools and the gate in front of them.

Approval goes through Hermes's own human-approval flow: the plugin's pre_tool_call hook returns
{"action": "approve", ...} for a device whose level is `ask`, and Hermes asks the user (a prompt in
the CLI, approval buttons on a gateway like Telegram). A denial, a timeout or an error blocks the
call; cron runs deny by default (Hermes's approvals.cron_mode). The hook also blocks devices set to
`off`. The handler then checks that the hook really ran for this exact call before it acts, so a
dispatch path that skipped the hook fails closed instead of acting unasked.

Levels are changed only by the user (/ha device level ...), never by a tool.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
import time
from pathlib import Path

from . import hands, jobs, store

logger = logging.getLogger(__name__)

_DEV = {"type": "string", "description": "Device name (see ha_device_list). May be left out when only one device exists."}
_XY = {"x": {"type": "number", "description": "Pixels in the latest screenshot of this device."},
       "y": {"type": "number", "description": "Pixels in the latest screenshot of this device."}}
_AFTER = {"screenshot_after": {"type": "boolean", "description": "Also return a fresh screenshot (only when the "
                                                                 "device's read level is on; otherwise take one)."}}


def _schema(name, description, props=None, required=None):
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": {"device": _DEV, **(props or {})},
                           **({"required": required} if required else {})}}


SCHEMAS = [
    {"name": "ha_device_add", "description": (
        "Register one of the user's computers so you can act on it over SSH. Needs only an SSH target the user "
        "can already reach with their keys (user@host or user@host:port); nothing is installed there. Checks "
        "it right away (reachable? macOS or Linux? which tools exist?). New devices start at level 'ask': every "
        "action needs the user's approval until they change it. Only add a device the user asked you to add."),
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Short name, e.g. 'laptop', 'desktop'."},
         "target": {"type": "string", "description": "user@host, or user@host:port."},
         "identity_file": {"type": "string", "description": "Optional path to an SSH private key on this machine."},
         "display": {"type": "string", "description": "Linux only, optional: the X display (':0') or Wayland "
                                                      "socket ('wayland-0') if auto-detection fails."}},
         "required": ["name", "target"]}},
    {"name": "ha_device_list", "description": "The user's registered devices: name, SSH target, OS, what each "
                                              "can do, and its permission levels.",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "ha_device_remove", "description": "Forget a registered device (its audit log is kept).",
     "parameters": {"type": "object", "properties": {"device": _DEV}, "required": ["device"]}},
    _schema("ha_device_check", "Check a device: reachable over SSH? OS? Which tools are there (screenshots, "
                               "input, clipboard...) and what's missing, with how to install it."),
    _schema("ha_device_shell", (
        "Run a shell command on a device, as the user, in a login shell (zsh on macOS, bash on Linux), from "
        "their home folder unless cwd is given. Returns exit code, stdout and stderr. For anything that may "
        "take more than a minute or two, use ha_job instead (it runs detached and wakes you when it ends)."),
        {"command": {"type": "string"}, "cwd": {"type": "string", "description": "Folder to run in ('~/src')."},
         "timeout": {"type": "integer", "description": "Seconds, default 60, max 600."}}, ["command"]),
    _schema("ha_device_file_read", "Read a text file on a device (up to 256 KB from offset).",
            {"path": {"type": "string", "description": "Absolute, or starting with ~/"},
             "offset": {"type": "integer"}, "length": {"type": "integer"}}, ["path"]),
    _schema("ha_device_file_write", "Write a text file on a device. mode: create (fails if it exists, default), "
                                    "overwrite or append. Parent folders are created.",
            {"path": {"type": "string"}, "text": {"type": "string"},
             "mode": {"type": "string", "enum": ["create", "overwrite", "append"]}}, ["path", "text"]),
    _schema("ha_device_file_list", "List a folder on a device (ls -lA).", {"path": {"type": "string"}}, ["path"]),
    _schema("ha_device_screenshot", (
        "See a device's main screen. Returns the image (scaled so the long edge is at most 1568 px) and the "
        "pointer position in the same pixels. Click and drag coordinates are in this screenshot's pixels. "
        "Look before every GUI action and after it to confirm.")),
    _schema("ha_device_click", "Click at a point of the latest screenshot.",
            {**_XY, "button": {"type": "string", "enum": ["left", "right", "middle"]},
             "count": {"type": "integer", "description": "1 (default), 2 = double click, 3 = triple."}, **_AFTER},
            ["x", "y"]),
    _schema("ha_device_move", "Move the pointer to a point of the latest screenshot.", {**_XY, **_AFTER}, ["x", "y"]),
    _schema("ha_device_drag", "Press at (x, y), drag to (x2, y2), release. Screenshot pixels.",
            {**_XY, "x2": {"type": "number"}, "y2": {"type": "number"}, **_AFTER}, ["x", "y", "x2", "y2"]),
    _schema("ha_device_scroll", "Scroll by wheel notches: dy > 0 down, dy < 0 up, dx > 0 right. Optionally at a "
                                "point first.",
            {"dx": {"type": "integer"}, "dy": {"type": "integer"}, **_XY, **_AFTER}),
    _schema("ha_device_type", (
        "Type text into whatever has focus on the device. Set secret: true for passwords, codes or anything "
        "private: the text is then kept out of hyperactive's audit log and the approval prompt. Never type a "
        "password the user didn't explicitly ask you to type."),
        {"text": {"type": "string"}, "secret": {"type": "boolean"}, **_AFTER}, ["text"]),
    _schema("ha_device_key", "Press a key or chord: 'Return', 'escape', 'tab', 'cmd+c', 'ctrl+shift+t', 'cmd+space'.",
            {"keys": {"type": "string"}, **_AFTER}, ["keys"]),
    _schema("ha_device_applescript", "macOS only: run AppleScript (or JXA with language: jxa) and return its "
                                     "result. Good for apps with a scripting dictionary (Mail, Calendar, Notes, "
                                     "Finder, Music).",
            {"source": {"type": "string"}, "language": {"type": "string", "enum": ["applescript", "jxa"]},
             "timeout": {"type": "integer", "description": "Seconds, default 30, max 300."}}, ["source"]),
    _schema("ha_device_open", "Open a URL, an app or a file on the device (exactly one).",
            {"url": {"type": "string"}, "app": {"type": "string", "description": "App name, e.g. 'Safari', 'firefox'."},
             "path": {"type": "string"}}),
    _schema("ha_device_clipboard_read", "Read the device's clipboard (text)."),
    _schema("ha_device_clipboard_write", "Put text on the device's clipboard. secret: true keeps it out of logs.",
            {"text": {"type": "string"}, "secret": {"type": "boolean"}}, ["text"]),
    _schema("ha_device_notify", "Show a system notification on the device.",
            {"title": {"type": "string"}, "body": {"type": "string"}}, ["body"]),
]

OP = {s["name"]: s["name"][len("ha_device_"):] for s in SCHEMAS}
GATED = {name for name, op in OP.items() if op in hands.READ_OPS | hands.ACT_OPS}
ALWAYS_ASK = {"ha_device_add"}  # registering a computer is always the user's call


def _secret(text: str) -> str:
    return f"a secret ({len(text or '')} characters)"


def summary(tool: str, a: dict, name: str) -> str:
    """One plain line for the approval prompt and the audit log. Never contains secret text."""
    op = OP.get(tool, tool)
    on = f"on {name}"
    if op == "shell":
        return f"run `{a.get('command', '')[:300]}` {on}" + (f" in {a['cwd']}" if a.get("cwd") else "")
    if op == "file_read":
        return f"read {a.get('path')} {on}"
    if op == "file_write":
        return f"{a.get('mode') or 'create'} {a.get('path')} {on} ({len((a.get('text') or '').encode())} bytes)"
    if op == "file_list":
        return f"list {a.get('path')} {on}"
    if op == "screenshot":
        return f"take a screenshot of {name}"
    if op == "click":
        n = int(a.get("count") or 1)
        return (f"{'double-' if n == 2 else 'triple-' if n == 3 else ''}{a.get('button') or 'left'}-click at "
                f"({a.get('x')}, {a.get('y')}) {on}")
    if op == "move":
        return f"move the pointer to ({a.get('x')}, {a.get('y')}) {on}"
    if op == "drag":
        return f"drag from ({a.get('x')}, {a.get('y')}) to ({a.get('x2')}, {a.get('y2')}) {on}"
    if op == "scroll":
        return f"scroll dx={a.get('dx') or 0} dy={a.get('dy') or 0} {on}"
    if op == "type":
        t = a.get("text") or ""
        return f"type {_secret(t)} {on}" if a.get("secret") else f"type \"{t[:120]}\" {on}"
    if op == "key":
        return f"press {a.get('keys')} {on}"
    if op == "applescript":
        return f"run {'JXA' if a.get('language') == 'jxa' else 'AppleScript'} {on}: {(a.get('source') or '')[:300]}"
    if op == "open":
        return f"open {a.get('url') or a.get('app') or a.get('path')} {on}"
    if op == "clipboard_read":
        return f"read the clipboard {on}"
    if op == "clipboard_write":
        t = a.get("text") or ""
        return f"put {_secret(t)} on the clipboard {on}" if a.get("secret") else f"copy \"{t[:120]}\" to the clipboard {on}"
    if op == "notify":
        return f"show a notification {on}: {a.get('title') or ''} {a.get('body') or ''}".strip()
    if tool == "ha_device_add":
        return f"register {a.get('name')} ({a.get('target')}) as a device and connect to it over SSH"
    if tool == "ha_job":
        return f"start a background job {on}: `{(a.get('command') or '')[:300]}`"
    return f"{tool} {on}"


def rule_key(tool: str, a: dict, name: str) -> str:
    """The grain of Hermes's 'allow for this session / always' answers: per device and kind of
    action; commands and scripts also per exact text."""
    base = f"hyperactive:{name}:{OP.get(tool, tool)}"
    text = a.get("command") or a.get("source")
    return f"{base}:{hashlib.sha256(text.encode()).hexdigest()[:12]}" if text else base


def _key(tool: str, args: dict) -> str:
    clean = {k: v for k, v in (args or {}).items() if not str(k).startswith("_")}
    return tool + ":" + json.dumps(clean, sort_keys=True, default=str)


class Gate:
    """Remembers which calls passed the pre_tool_call hook, so the handler can tell. Each record
    carries the tool call id; a call Hermes then blocks (denied, unanswered, no human present) is
    removed by the post_tool_call hook, so it can never admit a later call. Handlers take the
    newest record for their exact arguments."""

    TTL = 900

    def __init__(self):
        self._lock = threading.Lock()
        self._seen: dict[str, list[tuple[float, int, str, str]]] = {}

    def _prune(self) -> None:
        now = time.monotonic()
        self._seen = {k: [e for e in v if now - e[0] < self.TTL] for k, v in self._seen.items()}
        self._seen = {k: v for k, v in self._seen.items() if v}

    def note(self, tool: str, args: dict, audit_id: int, decision: str, call_id: str = "") -> None:
        with self._lock:
            self._prune()
            self._seen.setdefault(_key(tool, args), []).append((time.monotonic(), audit_id, decision, call_id or ""))

    def take(self, tool: str, args: dict) -> tuple[int, str] | None:
        with self._lock:
            self._prune()
            queue = self._seen.get(_key(tool, args))
            if not queue:
                return None
            hit = queue.pop()
        return hit[1], hit[2]

    def drop(self, tool: str, args: dict, call_id: str = "") -> tuple[int, str] | None:
        """Forget the record of a call Hermes blocked: by call id, else the newest for these args."""
        with self._lock:
            queue = self._seen.get(_key(tool, args)) or []
            for i in range(len(queue) - 1, -1, -1):
                if not call_id or queue[i][3] == call_id:
                    hit = queue.pop(i)
                    return hit[1], hit[2]
        return None


class Hands:
    def __init__(self, db, data_dir, runner=None, local_jobs_level=lambda: "ask", images=lambda: True):
        self.db = db                    # () -> sqlite connection
        self.data_dir = data_dir        # () -> Path
        self.runner = runner or hands.SSHRunner()
        self.gate = Gate()
        self.local_jobs_level = local_jobs_level
        self.images = images            # () -> bool: return screenshots as images (else as a saved file)

    # --- the gate --------------------------------------------------------------------------

    def _target(self, conn, tool: str, args: dict) -> tuple[str, str] | None:
        """(device name or 'this machine', level) for a gated call, or None if not gated."""
        if tool in ALWAYS_ASK:
            return str(args.get("name") or "?"), "ask"
        if tool == "ha_job":
            if (args.get("action") or "start") != "start":
                return None
            if args.get("device"):
                d = hands.device(conn, args["device"])
                return d["name"], d["level"]
            return "this machine", self.local_jobs_level()
        if tool not in GATED:
            return None
        d = hands.device(conn, args.get("device"))
        return d["name"], hands.level_for(d, OP[tool])

    def post_tool_call(self, tool_name: str = "", args: dict | None = None, status: str | None = None,
                       tool_call_id: str = "", error_message: str | None = None, **_kw):
        """Hermes hook: when the approval gate blocked one of our calls, drop its record and say so
        in the audit log. Observer only; never raises."""
        try:
            if status != "blocked" or not self._ours(tool_name):
                return None
            hit = self.gate.drop(tool_name, args if isinstance(args, dict) else {}, tool_call_id or "")
            if hit and hit[0]:
                conn = self.db()
                try:
                    hands.audit_end(conn, hit[0], ok=False, decision="not approved",
                                    result=(error_message or "blocked by Hermes's approval gate")[:300])
                finally:
                    conn.close()
        except Exception:
            logger.exception("hyperactive post_tool_call failed")
        return None

    @staticmethod
    def _ours(tool_name: str) -> bool:
        return tool_name in GATED or tool_name in ALWAYS_ASK or tool_name == "ha_job"

    def pre_tool_call(self, tool_name: str = "", args: dict | None = None, **_kw):
        """Hermes hook. Must never raise: a raising pre_tool_call blocks every tool."""
        try:
            if not (tool_name in GATED or tool_name in ALWAYS_ASK or tool_name == "ha_job"):
                return None
            args = args if isinstance(args, dict) else {}
            conn = self.db()
            try:
                try:
                    target = self._target(conn, tool_name, args)
                except hands.HandsError:
                    return None  # unknown device: the handler explains
                if target is None:
                    return None
                name, level = target
                line = summary(tool_name, args, name)
                if level == "off":
                    hands.audit_start(conn, name, tool_name, line, "refused (off)")
                    return {"action": "block", "message": (
                        f"hyperactive: hands are off for {name}. The user can allow them with "
                        f"/ha device level {name} ask (or on).")}
                audit_id = hands.audit_start(conn, name, tool_name, line, "asked" if level == "ask" else "allowed (on)")
                self.gate.note(tool_name, args, audit_id, level, str(_kw.get("tool_call_id") or ""))
            finally:
                conn.close()
            if level == "on":
                return None
            return {"action": "approve", "message": f"hyperactive wants to {line}",
                    "rule_key": rule_key(tool_name, args, name)}
        except Exception:
            logger.exception("hyperactive pre_tool_call failed")
            if tool_name in GATED or tool_name in ALWAYS_ASK or tool_name == "ha_job":
                return {"action": "block", "message": "hyperactive: the approval check failed, so nothing ran."}
            return None

    def admit(self, conn, tool: str, args: dict) -> tuple[int, str]:
        """In the handler: (audit id, decision) if this call may run, else raise."""
        target = self._target(conn, tool, args)
        if target is None:
            return 0, "not gated"
        name, level = target
        seen = self.gate.take(tool, args)
        if level == "off":
            raise hands.HandsError(f"hands are off for {name} (the user can change it with /ha device level {name} ask)")
        if seen is None:
            if level == "on":
                return hands.audit_start(conn, name, tool, summary(tool, args, name), "allowed (on)"), "on"
            hands.audit_start(conn, name, tool, summary(tool, args, name), "refused (no approval path)")
            raise hands.HandsError("this action needs the user's approval, and Hermes's approval step didn't run "
                                   "for this call, so nothing was done")
        audit_id, how = seen
        if how == "ask":
            conn.execute("UPDATE device_actions SET decision='approved' WHERE id=?", (audit_id,))
            conn.commit()
        return audit_id, how

    # --- handlers --------------------------------------------------------------------------

    def handler(self, tool: str):
        def run(args, **_kw):
            args = args or {}
            try:
                conn = self.db()
            except Exception as exc:
                return json.dumps({"success": False, "error": f"hyperactive: {exc}"})
            audit_id = 0
            try:
                audit_id, _how = self.admit(conn, tool, args)
                out = getattr(self, "_" + tool[3:])(conn, args)
                if audit_id:
                    hands.audit_end(conn, audit_id, ok=True, result=_brief_result(out), exit_code=_exit(out))
                if isinstance(out, dict) and out.get("_multimodal"):
                    return out
                return json.dumps({"success": True, **out}, default=str)
            except store.StoreError as exc:
                if audit_id:
                    hands.audit_end(conn, audit_id, ok=False, result=str(exc))
                return json.dumps({"success": False, "error": str(exc)})
            except Exception as exc:
                logger.exception("hyperactive %s failed", tool)
                if audit_id:
                    hands.audit_end(conn, audit_id, ok=False, result=f"error: {exc}")
                return json.dumps({"success": False, "error": f"hyperactive: {exc}"})
            finally:
                conn.close()
        return run

    def _dev(self, conn, a) -> dict:
        d = hands.device(conn, a.get("device"))
        if not d.get("os"):
            res = hands.check(conn, self.runner, d["name"])
            if not res.get("reachable"):
                raise hands.HandsError(res["problem"])
            d = hands.device(conn, d["name"])
        return d

    def _op(self, d, body, timeout=20) -> hands.Result:
        r = hands.run_op(self.runner, d, body, timeout)
        fail = hands.failure(r)
        if fail:
            raise hands.HandsError(f"{d['name']}: {fail}")
        return r

    def _device_add(self, conn, a):
        d = hands.add_device(conn, a.get("name", ""), a.get("target", ""), identity_file=a.get("identity_file"),
                             display=a.get("display"))
        return {"added": d["name"], "check": hands.check(conn, self.runner, d["name"])}

    def _device_list(self, conn, a):
        out = []
        for d in hands.devices(conn):
            caps = (d["info"] or {}).get("caps") or {}
            out.append({"name": d["name"], "ssh": hands.where(d), "os": (d["info"] or {}).get("version") or d["os"] or
                        "not checked yet", "can": sorted(k for k, v in caps.items() if v), "level": d["level"],
                        "read_level": d["read_level"],
                        "checked": store.local_time(d["checked_at"]) if d["checked_at"] else None})
        return {"devices": out, "note": "levels: off = refused, ask = the user approves each action, on = runs. "
                                        "Only the user can change them (/ha device level)."}

    def _device_remove(self, conn, a):
        return hands.remove_device(conn, a.get("device", ""))

    def _device_check(self, conn, a):
        return hands.check(conn, self.runner, hands.device(conn, a.get("device"))["name"])

    def _device_shell(self, conn, a):
        d = self._dev(conn, a)
        t = max(1, min(hands.MAX_SHELL_TIMEOUT, int(a.get("timeout") or hands.DEFAULT_TIMEOUT["shell"])))
        r = hands.run_op(self.runner, d, hands.shell_script(a.get("command", ""), a.get("cwd"), t), t + 15)
        out, cut1 = hands.clip(r.out)
        err, cut2 = hands.clip(r.err)
        errs = [x[7:] for x in err.splitlines() if x.startswith("HA_ERR ")]
        res = {"device": d["name"], "exit_code": None if r.timed_out else r.code, "stdout": out, "stderr": err,
               "ms": r.ms}
        if errs:
            res["error"] = errs[-1]
        if r.timed_out or r.code == 124:
            res["note"] = (f"timed out after {t}s; it may or may not have finished. Use ha_job for long work.")
        if cut1 or cut2:
            res["note"] = (res.get("note", "") + " Output was cut in the middle.").strip()
        return res

    def _device_file_read(self, conn, a):
        d = self._dev(conn, a)
        length = max(1, min(hands.READ_CAP, int(a.get("length") or hands.READ_CAP)))
        r = self._op(d, hands.file_read_script(a.get("path", ""), int(a.get("offset") or 0), length), 30)
        head, _, rest = r.out.partition(b"\n")
        data = base64.b64decode(rest)
        size = int(head.strip() or 0)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return {"device": d["name"], "path": a.get("path"), "size": size, "binary": True,
                    "note": "not a text file; inspect it with ha_device_shell (file, head, xxd)"}
        return {"device": d["name"], "path": a.get("path"), "size": size, "text": text,
                **({"truncated": True} if int(a.get("offset") or 0) + len(data) < size else {})}

    def _device_file_write(self, conn, a):
        d = self._dev(conn, a)
        r = self._op(d, hands.file_write_script(a.get("path", ""), a.get("text", ""), a.get("mode") or "create"), 60)
        return {"device": d["name"], "path": a.get("path"), "size": int(r.out.strip() or 0)}

    def _device_file_list(self, conn, a):
        d = self._dev(conn, a)
        r = self._op(d, hands.file_list_script(a.get("path", "") or "~"), 20)
        text, _ = hands.clip(r.out)
        return {"device": d["name"], "path": a.get("path"), "listing": text}

    def _shoot(self, conn, d) -> dict:
        r = self._op(d, hands.screenshot_script(d), hands.DEFAULT_TIMEOUT["screenshot"])
        return hands.read_shot(conn, d, r.out)

    def _device_screenshot(self, conn, a):
        d = self._dev(conn, a)
        return self._image(d, self._shoot(conn, d))

    def _image(self, d, shot: dict, lead: str = "") -> dict:
        shots = Path(self.data_dir()) / "shots"
        shots.mkdir(parents=True, exist_ok=True)
        path = shots / f"{d['name'].replace(' ', '_')}-{int(time.time())}.png"
        path.write_bytes(shot["png"])
        for old in sorted(shots.glob("*.png"))[:-20]:
            old.unlink(missing_ok=True)
        text = (f"{lead}{d['name']} screenshot, {shot['width']}x{shot['height']} px"
                + (f", pointer at {shot['pointer'][0]},{shot['pointer'][1]}" if shot["pointer"] else "")
                + f". Coordinates for click/drag are in these pixels. Saved at {path}.")
        if not self.images():
            return {"device": d["name"], "screenshot": str(path), "width": shot["width"], "height": shot["height"],
                    "pointer": shot["pointer"], "note": text + " Screenshots are set to come back as files "
                                                              "(setting screenshots: file): look at it with the "
                                                              "vision tool (vision_analyze)."}
        return {"_multimodal": True, "text_summary": text,
                "content": [{"type": "text", "text": text},
                            {"type": "image_url", "image_url": {
                                "url": "data:image/png;base64," + base64.b64encode(shot["png"]).decode()}}]}

    def _gui(self, conn, a, build) -> dict:
        d = self._dev(conn, a)
        note = []
        body = build(d, note)
        self._op(d, body, 30)
        res = {"device": d["name"], "done": True}
        if note:
            res["note"] = " ".join(n for n in note if n)
        if a.get("screenshot_after"):
            if d["read_level"] == "on":
                time.sleep(0.4)
                return self._image(d, self._shoot(conn, hands.device(conn, d["name"])), lead="Done. ")
            res["note"] = (res.get("note", "") + " Take a screenshot to see the result (screenshot_after needs "
                                                   "the device's read level at on).").strip()
        return res

    def _xy(self, d, a, note, kx="x", ky="y"):
        x, y, n = hands.to_input(d, a.get(kx), a.get(ky))
        if n and n not in note:
            note.append(n)
        return x, y

    def _device_click(self, conn, a):
        return self._gui(conn, a, lambda d, note: hands.click_script(
            d, *self._xy(d, a, note), a.get("button") or "left", int(a.get("count") or 1)))

    def _device_move(self, conn, a):
        return self._gui(conn, a, lambda d, note: hands.move_script(d, *self._xy(d, a, note)))

    def _device_drag(self, conn, a):
        return self._gui(conn, a, lambda d, note: hands.drag_script(
            d, *self._xy(d, a, note), *self._xy(d, a, note, "x2", "y2")))

    def _device_scroll(self, conn, a):
        def build(d, note):
            x = y = None
            if a.get("x") is not None and a.get("y") is not None:
                x, y = self._xy(d, a, note)
            return hands.scroll_script(d, int(a.get("dx") or 0), int(a.get("dy") or 0), x, y)
        return self._gui(conn, a, build)

    def _device_type(self, conn, a):
        return self._gui(conn, a, lambda d, note: hands.type_script(d, a.get("text", "")))

    def _device_key(self, conn, a):
        return self._gui(conn, a, lambda d, note: hands.key_script(d, a.get("keys", "")))

    def _device_applescript(self, conn, a):
        d = self._dev(conn, a)
        t = max(1, min(300, int(a.get("timeout") or hands.DEFAULT_TIMEOUT["applescript"])))
        r = self._op(d, hands.applescript_script(d, a.get("source", ""), a.get("language") or "applescript"), t)
        out, _ = hands.clip(r.out)
        return {"device": d["name"], "result": out.rstrip("\n")}

    def _device_open(self, conn, a):
        d = self._dev(conn, a)
        self._op(d, hands.open_script(d, url=a.get("url") or "", app=a.get("app") or "", path=a.get("path") or ""))
        return {"device": d["name"], "opened": a.get("url") or a.get("app") or a.get("path")}

    def _device_clipboard_read(self, conn, a):
        d = self._dev(conn, a)
        text, _ = hands.clip(self._op(d, hands.clipboard_read_script(d)).out)
        return {"device": d["name"], "text": text}

    def _device_clipboard_write(self, conn, a):
        d = self._dev(conn, a)
        self._op(d, hands.clipboard_write_script(d, a.get("text", "")))
        return {"device": d["name"], "copied": _secret(a.get("text", "")) if a.get("secret") else
                f"{len(a.get('text', ''))} characters"}

    def _device_notify(self, conn, a):
        d = self._dev(conn, a)
        self._op(d, hands.notify_script(d, a.get("title") or "", a.get("body") or ""))
        return {"device": d["name"], "shown": True}

    # --- ha_job (registered by the plugin; gated here when it starts something) --------------

    def job(self, conn, a: dict) -> dict:
        action = a.get("action") or "start"
        if action == "start":
            audit_id, _how = self.admit(conn, "ha_job", a)
            try:
                d = hands.device(conn, a["device"]) if a.get("device") else None
                j = jobs.start(conn, Path(self.data_dir()), a.get("command", ""), title=a.get("title", ""), device=d,
                               runner=self.runner, cwd=a.get("cwd"), timeout_s=a.get("timeout"),
                               goal_id=a.get("goal_id"))
            except Exception as exc:
                if audit_id:
                    hands.audit_end(conn, audit_id, ok=False, result=str(exc))
                raise
            if audit_id:
                hands.audit_end(conn, audit_id, ok=True, result=f"job {j['id']} started in {j['dir']}")
            return {"job": _job_view(j), "note": "Runs detached. When it ends you'll be woken with its exit code and "
                                                 "log tail; no need to poll."}
        if action == "list":
            return {"jobs": [_job_view(j) for j in jobs.jobs(conn)]}
        if not a.get("job_id"):
            raise store.StoreError(f"{action} needs job_id")
        if action == "status":
            return {"job": _job_view(jobs.job(conn, a["job_id"]))}
        if action == "log":
            return {"job_id": a["job_id"], "log": jobs.log_tail(conn, a["job_id"], self.runner, a.get("bytes") or 3000)}
        if action == "cancel":
            return {"job": _job_view(jobs.cancel(conn, a["job_id"], self.runner))}
        raise store.StoreError("action is start, status, log, list or cancel")



def _job_view(j: dict) -> dict:
    keys = ("id", "title", "where", "status", "exit_code", "started_local", "timeout_s")
    return {k: j[k] for k in keys} | ({"tail": j["tail"][-800:]} if j["status"] != "running" and j["tail"] else {})


def _brief_result(out) -> str:
    if not isinstance(out, dict):
        return ""
    if out.get("_multimodal"):
        return out.get("text_summary", "")[:300]
    keep = {k: v for k, v in out.items() if k in ("exit_code", "size", "done", "opened", "shown", "added", "removed",
                                                  "copied", "error", "note", "path")}
    return json.dumps(keep, default=str)[:500]


def _exit(out) -> int | None:
    return out.get("exit_code") if isinstance(out, dict) and isinstance(out.get("exit_code"), int) else None
