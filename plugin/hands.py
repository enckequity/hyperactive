"""Hands: act on the user's other computers over SSH. Nothing is installed on them.

A device is a name, an SSH target (user@host, optional port and identity file) and the OS found
when it was checked. Every operation is one `ssh ... /bin/sh -s` with a small POSIX script on
stdin, so nothing the plugin sends (typed text, file contents, AppleScript) appears in a process
list on either machine. SSH runs in BatchMode (it never asks for a password: the user's keys or
agent do the auth) with connection reuse (ControlMaster) and timeouts.

Tools on macOS use what ships with it (screencapture, osascript, pbcopy, open), plus cliclick
when present. On Linux, X11 sessions use xdotool / scrot (or maim, import), Wayland sessions
grim / wl-clipboard / wtype. `check()` says what is missing and how to install it.

Policy (who may run what) lives in the plugin (see policy()): each device has a level for
actions and one for read-only looks, each off / ask / on, both `ask` by default. Every action is
written to the device_actions table, with secrets redacted.

Stdlib only; Pillow is used when available to scale screenshots.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import secrets
import shlex
import struct
import subprocess
import tempfile
import time
from dataclasses import dataclass

try:
    from . import store
except ImportError:  # loaded as a top-level module by the cron shim
    import store  # type: ignore[no-redef]

LEVELS = ("off", "ask", "on")
MAX_EDGE = 1568                     # screenshots are scaled so the long edge is at most this
OUT_CAP = 32_000                    # bytes of stdout/stderr kept from a shell command
READ_CAP = 256_000                  # bytes a file read returns
WRITE_CAP = 2_000_000               # bytes a file write accepts

# Read-only looks vs actions: each device has a level for each.
READ_OPS = {"screenshot", "file_read", "file_list", "clipboard_read"}
ACT_OPS = {"shell", "file_write", "click", "move", "drag", "scroll", "type", "key", "applescript", "open",
           "clipboard_write", "notify"}
DEFAULT_TIMEOUT = {"shell": 60, "applescript": 30, "screenshot": 20, "file_read": 30, "file_write": 60,
                   "file_list": 20, "check": 25}
MAX_SHELL_TIMEOUT = 600


class HandsError(store.StoreError):
    """A refusal or failure worth showing to the model verbatim."""


@dataclass
class Result:
    code: int
    out: bytes
    err: bytes
    timed_out: bool = False
    ms: int = 0

    @property
    def err_text(self) -> str:
        return self.err.decode("utf-8", "replace").strip()


# --- devices -------------------------------------------------------------------------------

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")
_TARGET = re.compile(r"(?:([A-Za-z0-9._][A-Za-z0-9._-]*)@)?(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9][A-Za-z0-9.-]*)(?::(\d{1,5}))?")


def parse_target(target: str) -> tuple[str, int | None]:
    """'user@host', 'user@host:2222', 'host', 'user@[::1]:22' -> ('user@host', port)."""
    m = _TARGET.fullmatch((target or "").strip())
    if not m:
        raise HandsError(f"not an SSH target: {target!r} (use user@host or user@host:port)")
    user, host, port = m.groups()
    if port and not 0 < int(port) < 65536:
        raise HandsError(f"bad port {port}")
    return (f"{user}@{host}" if user else host), (int(port) if port else None)


def add_device(conn, name: str, target: str, *, identity_file: str | None = None, display: str | None = None) -> dict:
    name = (name or "").strip()
    if not _NAME.fullmatch(name):
        raise HandsError("a device name is 1-40 letters, digits, spaces, dots, dashes or underscores")
    tgt, port = parse_target(target)
    if identity_file and not re.fullmatch(r"[~\w./ -]+", identity_file):
        raise HandsError("identity_file must be a plain path to a private key")
    if display and not re.fullmatch(r"(wayland-\d+|:\d+(\.\d+)?)", display):
        raise HandsError("display must look like :0 or wayland-0")
    if conn.execute("SELECT 1 FROM devices WHERE name=?", (name,)).fetchone():
        raise HandsError(f"there is already a device called {name}; remove it first or pick another name")
    conn.execute("INSERT INTO devices (name, target, port, identity_file, display, added_at) VALUES (?,?,?,?,?,?)",
                 (name, tgt, port, identity_file or None, display or None, store.iso(store.now())))
    store.log(conn, "device.add", None, f"{name} {tgt}" + (f":{port}" if port else ""), f"device:{name}")
    conn.commit()
    return device(conn, name)


def device(conn, name: str | None) -> dict:
    """A device by name. With no name: the only device, if there is exactly one."""
    if not name:
        rows = conn.execute("SELECT * FROM devices").fetchall()
        if len(rows) != 1:
            raise HandsError("say which device: " + (", ".join(r["name"] for r in rows) or "none registered yet "
                                                     "(ha_device_add)"))
        row = rows[0]
    else:
        row = conn.execute("SELECT * FROM devices WHERE name=?", (name.strip(),)).fetchone()
        if row is None:
            names = [r["name"] for r in conn.execute("SELECT name FROM devices ORDER BY name")]
            raise HandsError(f"no device called {name!r}" + (f" (devices: {', '.join(names)})" if names else
                                                              " (none registered yet)"))
    out = dict(row)
    out["info"] = json.loads(row["info"] or "{}")
    out["shot"] = json.loads(row["shot"] or "{}")
    return out


def devices(conn) -> list[dict]:
    return [device(conn, r["name"]) for r in conn.execute("SELECT name FROM devices ORDER BY name")]


def remove_device(conn, name: str) -> dict:
    d = device(conn, name)
    conn.execute("DELETE FROM devices WHERE id=?", (d["id"],))
    store.log(conn, "device.remove", None, d["name"], f"device:{d['name']}")
    conn.commit()
    return {"removed": d["name"]}


def set_level(conn, name: str, level: str, *, read: bool = False) -> dict:
    if level not in LEVELS:
        raise HandsError("level must be off, ask or on")
    d = device(conn, name)
    conn.execute(f"UPDATE devices SET {'read_level' if read else 'level'}=? WHERE id=?", (level, d["id"]))
    store.log(conn, "device.level", None, f"{d['name']} {'read ' if read else ''}{level}", f"device:{d['name']}")
    conn.commit()
    return device(conn, d["name"])


def level_for(d: dict, op: str) -> str:
    return d["read_level"] if op in READ_OPS else d["level"]


def where(d: dict) -> str:
    return f"{d['target']}:{d['port']}" if d.get("port") else d["target"]


# --- audit ---------------------------------------------------------------------------------

def audit_start(conn, device_name: str, tool: str, summary: str, decision: str) -> int:
    cur = conn.execute("INSERT INTO device_actions (at, device, tool, summary, decision) VALUES (?,?,?,?,?)",
                       (store.iso(store.now()), device_name, tool, summary[:500], decision))
    conn.commit()
    return cur.lastrowid


def audit_end(conn, action_id: int, *, ok: bool, result: str = "", exit_code: int | None = None,
              ms: int | None = None, decision: str | None = None) -> None:
    conn.execute("UPDATE device_actions SET ok=?, result=?, exit_code=?, ms=?, ended_at=?, "
                 "decision=COALESCE(?, decision) WHERE id=?",
                 (int(ok), (result or "")[:1000], exit_code, ms, store.iso(store.now()), decision, action_id))
    conn.commit()


def recent_actions(conn, device_name: str | None = None, limit: int = 20) -> list[dict]:
    sql = "SELECT * FROM device_actions" + (" WHERE device=?" if device_name else "") + " ORDER BY id DESC LIMIT ?"
    return [dict(r) for r in conn.execute(sql, ((device_name, limit) if device_name else (limit,)))]


# --- SSH -----------------------------------------------------------------------------------

CONTROL_MAX = 104 - 1 - 40 - 18  # sun_path limit, minus "/", the %C hash and ssh's temporary suffix


def control_dir() -> str | None:
    """A private folder for SSH control sockets, short enough for a socket path. Hermes points
    TMPDIR deep inside HERMES_HOME, so /tmp comes first. None: no short folder, so no reuse."""
    for base in ("/tmp", tempfile.gettempdir()):
        path = os.path.join(base, f"hyperactive-ssh-{os.getuid()}")
        if len(path) > CONTROL_MAX:
            continue
        try:
            os.makedirs(path, mode=0o700, exist_ok=True)
            os.chmod(path, 0o700)
            return path
        except OSError:
            continue
    return None


class SSHRunner:
    """Runs a POSIX sh script on a device: `ssh <opts> <target> /bin/sh -s`, script on stdin."""

    def argv(self, d: dict) -> list[str]:
        args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
                "-o", "ServerAliveCountMax=3", "-o", "LogLevel=ERROR"]
        cdir = control_dir()
        args += (["-o", "ControlMaster=auto", "-o", f"ControlPath={cdir}/%C", "-o", "ControlPersist=120"]
                 if cdir else ["-o", "ControlMaster=no"])
        if d.get("port"):
            args += ["-p", str(int(d["port"]))]
        if d.get("identity_file"):
            args += ["-i", os.path.expanduser(d["identity_file"]), "-o", "IdentitiesOnly=yes"]
        # For tests against a throwaway sshd (its own known_hosts). Not settable from any tool.
        args += shlex.split(os.environ.get("HYPERACTIVE_SSH_OPTS", ""))
        return args + ["--", d["target"], "/bin/sh -s"]

    def run(self, d: dict, script: str, timeout: float) -> Result:
        start = time.monotonic()
        try:
            p = subprocess.run(self.argv(d), input=script.encode(), capture_output=True, timeout=timeout)
            return Result(p.returncode, p.stdout, p.stderr, ms=int((time.monotonic() - start) * 1000))
        except subprocess.TimeoutExpired as exc:
            return Result(-1, exc.stdout or b"", exc.stderr or b"", timed_out=True,
                          ms=int((time.monotonic() - start) * 1000))
        except FileNotFoundError:
            raise HandsError("no ssh client on this machine (install OpenSSH)") from None


def ssh_problem(r: Result, d: dict) -> str | None:
    """A plain explanation when SSH itself failed (exit 255), else None."""
    if r.code != 255:
        return None
    e = r.err_text
    t = where(d)
    if "Permission denied" in e:
        return (f"{d['name']}: SSH key not accepted by {t}. Add this machine's public key to ~/.ssh/authorized_keys "
                f"there (ssh-copy-id {d['target']}), or set identity_file. Passwords are never used.")
    if "Host key verification failed" in e or "No ED25519 host key is known" in e or "host key" in e.lower():
        return f"{d['name']}: {t}'s host key isn't known yet. Run `ssh {d['target']}` once yourself and accept it."
    if "Could not resolve hostname" in e:
        return f"{d['name']}: can't resolve the host in {t}."
    if "Connection refused" in e:
        return (f"{d['name']}: {t} refused SSH. Is the SSH server on? (Mac: System Settings > General > Sharing > "
                "Remote Login.)")
    if "timed out" in e or "No route to host" in e or "Network is unreachable" in e:
        return f"{d['name']}: {t} is unreachable right now ({e.splitlines()[-1] if e else 'timeout'})."
    return f"{d['name']}: SSH failed: {e[-300:] or 'exit 255'}"


# --- the remote side: small POSIX sh scripts -------------------------------------------------

PRELUDE = r"""HA_OS=$(uname -s)
PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"; export PATH
ha_b64d() { if printf 'eA==' | base64 -d >/dev/null 2>&1; then base64 -d; else base64 -D; fi; }
ha_gui() {
  [ "$HA_OS" = Darwin ] && return 0
  [ -n "$HA_DISPLAY" ] && case "$HA_DISPLAY" in wayland-*) WAYLAND_DISPLAY=$HA_DISPLAY;; *) DISPLAY=$HA_DISPLAY;; esac
  if [ -z "$DISPLAY" ] && [ -z "$WAYLAND_DISPLAY" ]; then
    for p in $(pgrep -u "$(id -u)" 2>/dev/null); do
      [ -r "/proc/$p/environ" ] || continue
      e=$(tr '\0' '\n' < "/proc/$p/environ" 2>/dev/null) || continue
      d=$(printf '%s\n' "$e" | sed -n 's/^DISPLAY=//p' | head -n1)
      w=$(printf '%s\n' "$e" | sed -n 's/^WAYLAND_DISPLAY=//p' | head -n1)
      [ -n "$d$w" ] || continue
      DISPLAY=$d; WAYLAND_DISPLAY=$w
      for v in XAUTHORITY XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS; do
        x=$(printf '%s\n' "$e" | sed -n "s/^$v=//p" | head -n1); [ -n "$x" ] && eval "$v=\$x"
      done
      break
    done
  fi
  [ -z "$XDG_RUNTIME_DIR" ] && [ -d "/run/user/$(id -u)" ] && XDG_RUNTIME_DIR=/run/user/$(id -u)
  [ -z "$DBUS_SESSION_BUS_ADDRESS" ] && [ -S "$XDG_RUNTIME_DIR/bus" ] && DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
  export DISPLAY WAYLAND_DISPLAY XAUTHORITY XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS
  [ -z "$WAYLAND_DISPLAY" ] && unset WAYLAND_DISPLAY
  [ -z "$XAUTHORITY" ] && unset XAUTHORITY
  if [ -z "$DISPLAY" ] && [ -z "$WAYLAND_DISPLAY" ]; then
    echo "HA_ERR no graphical session found for $(id -un) (log in to the desktop, or set the device's display, e.g. :0)" >&2
    return 1
  fi
}
ha_need() { command -v "$1" >/dev/null 2>&1 || { echo "HA_ERR $1 is not installed. $2" >&2; exit 5; }; }
"""


def _b64(data: str | bytes) -> str:
    return base64.b64encode(data.encode() if isinstance(data, str) else data).decode()


def _heredoc(body: str) -> tuple[str, str]:
    tag = "HA_" + secrets.token_hex(6)
    while tag in body:
        tag = "HA_" + secrets.token_hex(6)
    return tag, body


def _path(path: str) -> str:
    """A shell word for a path; '~' and '~/x' expand to $HOME on the device."""
    p = (path or "").strip()
    if not p:
        raise HandsError("a path is required")
    if p == "~":
        return '"$HOME"'
    if p.startswith("~/"):
        return '"$HOME"/' + shlex.quote(p[2:])
    return shlex.quote(p)


def script(d: dict, body: str) -> str:
    disp = f"HA_DISPLAY={shlex.quote(d['display'])}\n" if d.get("display") else ""
    return disp + PRELUDE + body + "\n"


def _apple_str(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


# Linux install hints, per tool, by package manager.
_PKG = {"xdotool": "xdotool", "scrot": "scrot", "xclip": "xclip", "notify-send": "libnotify-bin (Debian/Ubuntu) "
        "or libnotify", "grim": "grim", "wl-copy": "wl-clipboard", "wtype": "wtype", "xdg-open": "xdg-utils"}


def _install_hint(tool: str) -> str:
    if tool == "cliclick":
        return "Install it with `brew install cliclick`."
    return f"Install it with your package manager (e.g. `sudo apt install {_PKG.get(tool, tool).split(' ')[0]}`)."


def check_script() -> str:
    tools = ("screencapture cliclick osascript pbcopy pbpaste open sips xdotool scrot maim import gnome-screenshot "
             "grim xclip xsel wl-copy wl-paste wtype notify-send xdg-open gtk-launch timeout bash zsh")
    return r"""echo "os=$HA_OS"; echo "arch=$(uname -m)"; echo "host=$(hostname)"; echo "user=$(id -un)"
echo "shell=$SHELL"
if [ "$HA_OS" = Darwin ]; then echo "version=macOS $(sw_vers -productVersion 2>/dev/null)"
  s=$(osascript -l JavaScript -e 'ObjC.import("AppKit"); var f=$.NSScreen.mainScreen.frame; f.size.width+"x"+f.size.height' 2>/dev/null)
  echo "screen=$s"
else [ -r /etc/os-release ] && . /etc/os-release && echo "version=$PRETTY_NAME"
  if ha_gui 2>/dev/null; then echo "display=$DISPLAY"; echo "wayland=$WAYLAND_DISPLAY"
    [ -n "$DISPLAY" ] && command -v xdotool >/dev/null 2>&1 && echo "screen=$(xdotool getdisplaygeometry 2>/dev/null | tr ' ' x)"
  else echo "display="; fi
fi
for t in """ + tools + r"""; do command -v "$t" >/dev/null 2>&1 && echo "has=$t"; done
true"""


def parse_check(out: str) -> dict:
    info: dict = {"has": []}
    for line in out.splitlines():
        k, _, v = line.partition("=")
        if k == "has":
            info["has"].append(v)
        elif k in ("os", "arch", "host", "user", "shell", "version", "screen", "display", "wayland"):
            info[k] = v
    return info


def capabilities(info: dict) -> tuple[dict, list[str]]:
    """What the device can do over SSH, and what's missing (with how to fix it)."""
    has = set(info.get("has", []))
    caps, missing = {"shell": True, "files": True}, []
    if info.get("os") == "Darwin":
        caps["screenshot"] = "screencapture" in has
        caps["input"] = "osascript" in has
        caps["applescript"] = "osascript" in has
        caps["clipboard"] = "pbcopy" in has
        caps["open"] = caps["notify"] = True
        if "cliclick" not in has:
            missing.append("cliclick (better clicks, drags and the pointer position): `brew install cliclick`. "
                           "Without it, input goes through System Events.")
        missing.append("For screenshots and input over SSH, macOS needs Screen Recording and Accessibility "
                       "granted to sshd-keygen-wrapper (System Settings > Privacy & Security). The first screenshot "
                       "fails or shows only the wallpaper until then.")
        return caps, missing
    gui = bool(info.get("display") or info.get("wayland"))
    wayland = bool(info.get("wayland")) and not info.get("display")
    if not gui:
        missing.append("no graphical session found: screenshots, input, clipboard and notifications need the user "
                       "logged in to a desktop (or set the device's display, e.g. :0)")
    shot_tools = {"grim"} if wayland else {"scrot", "maim", "import", "gnome-screenshot"}
    caps["screenshot"] = gui and bool(has & (shot_tools | ({"grim"} if info.get("wayland") else set())))
    caps["input"] = gui and ("xdotool" in has if not wayland else "wtype" in has)
    caps["clipboard"] = gui and bool(has & ({"wl-copy"} if wayland else {"xclip", "xsel", "wl-copy"}))
    caps["open"] = "xdg-open" in has
    caps["notify"] = "notify-send" in has
    caps["applescript"] = False
    if gui and not caps["screenshot"]:
        missing.append("a screenshot tool: " + ("grim" if wayland else "scrot") + ". " +
                       _install_hint("grim" if wayland else "scrot"))
    if gui and not caps["input"]:
        missing.append(("wtype (typing on Wayland; pointer input on Wayland isn't supported). " + _install_hint("wtype"))
                       if wayland else "xdotool (pointer and keyboard). " + _install_hint("xdotool"))
    if gui and not caps["clipboard"]:
        missing.append("a clipboard tool: " + ("wl-clipboard" if wayland else "xclip") + ". " +
                       _install_hint("wl-copy" if wayland else "xclip"))
    if not caps["notify"]:
        missing.append("notify-send (notifications). " + _install_hint("notify-send"))
    if not caps["open"]:
        missing.append("xdg-open (opening URLs and files). " + _install_hint("xdg-open"))
    return caps, missing


def check(conn, runner, name: str) -> dict:
    d = device(conn, name)
    r = runner.run(d, script(d, check_script()), DEFAULT_TIMEOUT["check"])
    problem = ssh_problem(r, d) or ("timed out" if r.timed_out else None)
    if problem:
        conn.execute("UPDATE devices SET checked_at=? WHERE id=?", (store.iso(store.now()), d["id"]))
        conn.commit()
        return {"device": d["name"], "reachable": False, "problem": problem}
    info = parse_check(r.out.decode("utf-8", "replace"))
    caps, missing = capabilities(info)
    info["caps"] = caps
    conn.execute("UPDATE devices SET os=?, info=?, checked_at=? WHERE id=?",
                 ("macos" if info.get("os") == "Darwin" else (info.get("os") or "").lower(), json.dumps(info),
                  store.iso(store.now()), d["id"]))
    conn.commit()
    return {"device": d["name"], "reachable": True, "os": info.get("version") or info.get("os"),
            "host": info.get("host"), "user": info.get("user"), "screen": info.get("screen") or None,
            "can": sorted(k for k, v in caps.items() if v), "cannot": sorted(k for k, v in caps.items() if not v),
            "missing": missing, "level": d["level"], "read_level": d["read_level"], "ms": r.ms}


# --- operations: build the script, run it, read the result ------------------------------------

def _mac(d: dict) -> bool:
    return d.get("os") == "macos"


def _require_os_known(d: dict) -> None:
    if not d.get("os"):
        raise HandsError(f"{d['name']} hasn't been checked yet: run ha_device_check first")


_MAC_KEYCODES = {"return": 36, "enter": 76, "tab": 48, "space": 49, "delete": 51, "backspace": 51, "escape": 53,
                 "esc": 53, "left": 123, "right": 124, "down": 125, "up": 126, "home": 115, "end": 119,
                 "pageup": 116, "pagedown": 121, "forwarddelete": 117, "del": 117,
                 **{f"f{i}": c for i, c in zip(range(1, 13), (122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111))}}
_MAC_MODS = {"cmd": "command down", "command": "command down", "shift": "shift down", "ctrl": "control down",
             "control": "control down", "alt": "option down", "option": "option down", "opt": "option down",
             "fn": "function down"}
_X_KEYS = {"return": "Return", "enter": "Return", "tab": "Tab", "space": "space", "backspace": "BackSpace",
           "delete": "BackSpace", "del": "Delete", "forwarddelete": "Delete", "escape": "Escape", "esc": "Escape",
           "left": "Left", "right": "Right", "up": "Up", "down": "Down", "home": "Home", "end": "End",
           "pageup": "Prior", "pagedown": "Next", "cmd": "super", "command": "super", "super": "super",
           "win": "super", "ctrl": "ctrl", "control": "ctrl", "alt": "alt", "option": "alt", "opt": "alt",
           "shift": "shift", **{f"f{i}": f"F{i}" for i in range(1, 13)}}


def _keys(keys: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"\s*\+\s*", (keys or "").strip()) if p.strip()]
    if not parts or any(not re.fullmatch(r"[\w\-=\[\];',./`\\]+|[^\s]", p) for p in parts):
        raise HandsError("keys look like 'cmd+c', 'ctrl+shift+t', 'Return' or 'escape'")
    return parts


def key_script(d: dict, keys: str) -> str:
    parts = _keys(keys)
    if _mac(d):
        mods = [_MAC_MODS[p.lower()] for p in parts[:-1] if p.lower() in _MAC_MODS]
        if len(mods) != len(parts) - 1:
            raise HandsError(f"unknown modifier in {keys!r} (cmd, shift, ctrl, alt/option, fn)")
        last = parts[-1]
        using = f" using {{{', '.join(mods)}}}" if mods else ""
        action = (f"key code {_MAC_KEYCODES[last.lower()]}" if last.lower() in _MAC_KEYCODES
                  else f"keystroke {_apple_str(last.lower() if mods else last)}")
        tag, body = _heredoc(f'tell application "System Events" to {action}{using}')
        return f"osascript <<'{tag}'\n{body}\n{tag}"
    combo = "+".join(_X_KEYS.get(p.lower(), p) for p in parts)
    if os_wayland(d):
        raise HandsError(f"{d['name']} runs Wayland: key chords aren't supported there; use ha_device_type for text")
    return f"ha_gui || exit 4\nha_need xdotool {shlex.quote(_install_hint('xdotool'))}\nxdotool key --clearmodifiers {shlex.quote(combo)}"


def os_wayland(d: dict) -> bool:
    info = d.get("info") or {}
    return bool(info.get("wayland")) and not info.get("display")


def type_script(d: dict, text: str) -> str:
    if not text:
        raise HandsError("nothing to type")
    if _mac(d):
        lines = text.split("\n")
        steps = []
        for i, line in enumerate(lines):
            if line:
                steps.append(f"keystroke {_apple_str(line)}")
            if i < len(lines) - 1:
                steps.append("key code 36")
        tag, body = _heredoc('tell application "System Events"\n' + "\n".join(steps) + "\nend tell")
        return f"osascript <<'{tag}'\n{body}\n{tag}"
    if os_wayland(d):
        return (f"ha_gui || exit 4\nha_need wtype {shlex.quote(_install_hint('wtype'))}\n"
                f"printf '%s' '{_b64(text)}' | ha_b64d | wtype -")
    return (f"ha_gui || exit 4\nha_need xdotool {shlex.quote(_install_hint('xdotool'))}\n"
            f"printf '%s' '{_b64(text)}' | ha_b64d | xdotool type --clearmodifiers --delay 8 --file -")


_JXA_MOUSE = r"""ObjC.import('CoreGraphics');
function ev(t, x, y, b, n) { var e = $.CGEventCreateMouseEvent(null, t, $.CGPointMake(x, y), b);
  if (n) $.CGEventSetIntegerValueField(e, 1, n); $.CGEventPost(0, e); delay(0.03); }
"""
_JXA_BTN = {"left": (1, 2, 0), "right": (3, 4, 1), "middle": (25, 26, 2)}


def _jxa(body: str) -> str:
    tag, src = _heredoc(_JXA_MOUSE + body)
    return f"osascript -l JavaScript <<'{tag}'\n{src}\n{tag}"


def _x_ready(d: dict) -> str:
    if os_wayland(d):
        raise HandsError(f"{d['name']} runs Wayland: pointer input isn't supported over SSH there (X11 only)")
    return f"ha_gui || exit 4\nha_need xdotool {shlex.quote(_install_hint('xdotool'))}\n"


def click_script(d: dict, x: int, y: int, button: str = "left", count: int = 1) -> str:
    if button not in _JXA_BTN:
        raise HandsError("button is left, right or middle")
    count = max(1, min(3, int(count or 1)))
    if _mac(d):
        cli = {("left", 1): "c", ("left", 2): "dc", ("left", 3): "tc", ("right", 1): "rc"}.get((button, count))
        down, up, b = _JXA_BTN[button]
        jxa = _jxa("".join(f"ev({down}, {x}, {y}, {b}, {i}); ev({up}, {x}, {y}, {b}, {i});"
                           for i in range(1, count + 1)))
        if cli:
            return f"if command -v cliclick >/dev/null 2>&1; then cliclick {cli}:{x},{y}; else\n{jxa}\nfi"
        return jxa
    btn = {"left": 1, "middle": 2, "right": 3}[button]
    return _x_ready(d) + f"xdotool mousemove {x} {y} click --repeat {count} --delay 80 {btn}"


def move_script(d: dict, x: int, y: int) -> str:
    if _mac(d):
        return (f"if command -v cliclick >/dev/null 2>&1; then cliclick m:{x},{y}; else\n"
                + _jxa(f"ev(5, {x}, {y}, 0, 0);") + "\nfi")
    return _x_ready(d) + f"xdotool mousemove {x} {y}"


def drag_script(d: dict, x: int, y: int, x2: int, y2: int) -> str:
    if _mac(d):
        steps = "".join(f"ev(6, {round(x + (x2 - x) * i / 10)}, {round(y + (y2 - y) * i / 10)}, 0, 0);"
                        for i in range(1, 11))
        return (f"if command -v cliclick >/dev/null 2>&1; then cliclick dd:{x},{y} w:100 dm:{x2},{y2} w:100 "
                f"du:{x2},{y2}; else\n" + _jxa(f"ev(1, {x}, {y}, 0, 0);{steps}ev(2, {x2}, {y2}, 0, 0);") + "\nfi")
    return _x_ready(d) + (f"xdotool mousemove {x} {y} mousedown 1 sleep 0.1 mousemove {x2} {y2} sleep 0.1 "
                          f"mouseup 1")


def scroll_script(d: dict, dx: int, dy: int, x: int | None = None, y: int | None = None) -> str:
    """dy > 0 scrolls down, dx > 0 right, in wheel notches."""
    dx, dy = max(-50, min(50, int(dx or 0))), max(-50, min(50, int(dy or 0)))
    if not dx and not dy:
        raise HandsError("scroll needs dx or dy")
    if _mac(d):
        move = f"ev(5, {x}, {y}, 0, 0);" if x is not None and y is not None else ""
        return _jxa(f"{move}var s = $.CGEventCreateScrollWheelEvent2(null, 1, 2, {-dy}, {-dx}, 0); $.CGEventPost(0, s);")
    cmd = _x_ready(d) + ("" if x is None or y is None else f"xdotool mousemove {x} {y}\n")
    if dy:
        cmd += f"xdotool click --repeat {abs(dy)} --delay 30 {5 if dy > 0 else 4}\n"
    if dx:
        cmd += f"xdotool click --repeat {abs(dx)} --delay 30 {7 if dx > 0 else 6}\n"
    return cmd


def screenshot_script(d: dict) -> str:
    f = '"${TMPDIR:-/tmp}/ha-shot-$$-$(date +%s).png"'
    if _mac(d):
        return (f"f={f}\n"
                "screencapture -x -t png \"$f\" || { echo 'HA_ERR screencapture failed. Grant Screen Recording to "
                "sshd-keygen-wrapper (System Settings > Privacy & Security).' >&2; exit 3; }\n"
                "pos=$(cliclick p 2>/dev/null)\n"
                "size=$(osascript -l JavaScript -e 'ObjC.import(\"AppKit\"); var f=$.NSScreen.mainScreen.frame; "
                "f.size.width+\"x\"+f.size.height' 2>/dev/null)\n"
                "[ -z \"$pos\" ] && pos=$(osascript -l JavaScript -e 'ObjC.import(\"AppKit\"); var p=$.NSEvent.mouseLocation;"
                " var h=$.NSScreen.mainScreen.frame.size.height; Math.round(p.x)+\",\"+Math.round(h-p.y)' 2>/dev/null)\n"
                "echo \"HA_META pos=$pos points=$size\"\nbase64 < \"$f\"\nrm -f \"$f\"")
    return (f"ha_gui || exit 4\nf={f}\n"
            "if [ -n \"$WAYLAND_DISPLAY\" ] && [ -z \"$DISPLAY\" ] && command -v grim >/dev/null 2>&1; then grim \"$f\"\n"
            "elif [ -n \"$DISPLAY\" ] && command -v scrot >/dev/null 2>&1; then scrot \"$f\"\n"
            "elif [ -n \"$DISPLAY\" ] && command -v maim >/dev/null 2>&1; then maim \"$f\"\n"
            "elif [ -n \"$DISPLAY\" ] && command -v import >/dev/null 2>&1; then import -window root \"$f\"\n"
            "elif command -v grim >/dev/null 2>&1; then grim \"$f\"\n"
            "elif command -v gnome-screenshot >/dev/null 2>&1; then gnome-screenshot -f \"$f\"\n"
            "else echo 'HA_ERR no screenshot tool: install scrot (X11) or grim (Wayland).' >&2; exit 5; fi\n"
            "[ -s \"$f\" ] || { echo 'HA_ERR the screenshot came back empty' >&2; exit 3; }\n"
            "pos=$(xdotool getmouselocation 2>/dev/null | sed -n 's/^x:\\([0-9]*\\) y:\\([0-9]*\\).*/\\1,\\2/p')\n"
            "echo \"HA_META pos=$pos points=\"\nbase64 < \"$f\"\nrm -f \"$f\"")


def png_size(png: bytes) -> tuple[int, int]:
    if png[:8] != b"\x89PNG\r\n\x1a\n":
        raise HandsError("the screenshot isn't a PNG")
    return struct.unpack(">II", png[16:24])


def scale_png(png: bytes, max_edge: int = MAX_EDGE) -> tuple[bytes, int, int, bool]:
    """Scale so the long edge is <= max_edge. Returns (png, w, h, scaled). Needs Pillow to scale."""
    w, h = png_size(png)
    if max(w, h) <= max_edge:
        return png, w, h, False
    try:
        from PIL import Image
    except ImportError:
        return png, w, h, False
    k = max_edge / max(w, h)
    img = Image.open(io.BytesIO(png))
    img = img.convert("RGB").resize((max(1, round(w * k)), max(1, round(h * k))), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue(), img.width, img.height, True


def read_shot(conn, d: dict, out: bytes) -> dict:
    """Parse a screenshot run: scale it, remember the mapping from screenshot pixels to the device's
    input coordinates, and return {png, width, height, pointer}."""
    head, _, rest = out.partition(b"\n")
    meta = dict(kv.split("=", 1) for kv in head.decode("utf-8", "replace").split()[1:] if "=" in kv)
    png = base64.b64decode(rest)
    nw, nh = png_size(png)
    scaled, w, h, _ = scale_png(png)
    iw, ih = nw, nh  # input space: pixels on X11, points on macOS
    m = re.fullmatch(r"(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)", meta.get("points", ""))
    if m:
        iw, ih = round(float(m.group(1))), round(float(m.group(2)))
    shot = {"w": w, "h": h, "iw": iw, "ih": ih, "at": store.iso(store.now())}
    conn.execute("UPDATE devices SET shot=? WHERE id=?", (json.dumps(shot), d["id"]))
    conn.commit()
    pointer = None
    p = re.fullmatch(r"(-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?)", meta.get("pos", ""))
    if p:
        pointer = [round(float(p.group(1)) * w / iw), round(float(p.group(2)) * h / ih)]
    return {"png": scaled, "width": w, "height": h, "native": [nw, nh], "pointer": pointer}


def to_input(d: dict, x, y) -> tuple[int, int, str]:
    """Screenshot pixels -> the device's input coordinates (points on macOS)."""
    try:
        x, y = float(x), float(y)
    except (TypeError, ValueError):
        raise HandsError("x and y must be numbers (pixels in the latest screenshot)") from None
    shot = d.get("shot") or {}
    if not shot.get("w"):
        return round(x), round(y), "no screenshot yet, so x/y were used as screen coordinates"
    return round(x * shot["iw"] / shot["w"]), round(y * shot["ih"] / shot["h"]), ""


def shell_script(command: str, cwd: str | None, timeout: int) -> str:
    if not (command or "").strip():
        raise HandsError("no command")
    where_ = _path(cwd) if cwd else '"$HOME"'
    return (f"HA_CMD=$(printf '%s' '{_b64(command)}' | ha_b64d)\n"
            f"cd {where_} 2>/dev/null || {{ echo 'HA_ERR no such folder: '{shlex.quote(cwd or '~')} >&2; exit 126; }}\n"
            "if [ \"$HA_OS\" = Darwin ]; then sh=zsh; elif command -v bash >/dev/null 2>&1; then sh=bash; else sh=sh; fi\n"
            f"if command -v timeout >/dev/null 2>&1; then exec timeout -k 5 {int(timeout)} \"$sh\" -lc \"$HA_CMD\" </dev/null\n"
            "else exec \"$sh\" -lc \"$HA_CMD\" </dev/null; fi")


def file_read_script(path: str, offset: int = 0, length: int = READ_CAP) -> str:
    p = _path(path)
    return (f"p={p}\n[ -e \"$p\" ] || {{ echo 'HA_ERR no such file' >&2; exit 2; }}\n"
            "[ -d \"$p\" ] && { echo 'HA_ERR that is a folder: use ha_device_file_list' >&2; exit 21; }\n"
            "wc -c < \"$p\" | tr -d ' '\n"
            f"tail -c +{int(offset) + 1} \"$p\" | head -c {int(length)} | base64")


def file_write_script(path: str, text: str, mode: str = "create") -> str:
    if mode not in ("create", "overwrite", "append"):
        raise HandsError("mode is create, overwrite or append")
    data = (text or "").encode()
    if len(data) > WRITE_CAP:
        raise HandsError(f"too big to write this way ({len(data)} bytes; the limit is {WRITE_CAP})")
    p = _path(path)
    tag, body = _heredoc(_b64(data))
    guard = "[ -e \"$p\" ] && { echo 'HA_ERR it already exists: use mode overwrite or append' >&2; exit 17; }\n" \
        if mode == "create" else ""
    return (f"p={p}\nmkdir -p \"$(dirname \"$p\")\" || exit 1\n{guard}"
            f"ha_b64d <<'{tag}' {'>>' if mode == 'append' else '>'} \"$p\" || exit 1\n{body}\n{tag}\n"
            "wc -c < \"$p\" | tr -d ' '")


def file_list_script(path: str) -> str:
    return f"p={_path(path)}\nls -lA \"$p\" | head -n 400"


def applescript_script(d: dict, source: str, language: str = "applescript") -> str:
    if not _mac(d):
        raise HandsError(f"{d['name']} isn't a Mac; AppleScript runs on macOS only")
    if language not in ("applescript", "jxa"):
        raise HandsError("language is applescript or jxa")
    tag, body = _heredoc(source or "")
    return f"osascript{' -l JavaScript' if language == 'jxa' else ''} <<'{tag}'\n{body}\n{tag}"


def open_script(d: dict, *, url: str = "", app: str = "", path: str = "") -> str:
    if sum(bool(v) for v in (url, app, path)) != 1:
        raise HandsError("give exactly one of url, app or path")
    if url and not re.match(r"(https?|mailto|tel|sms|file|x-apple[\w.-]*|[a-z][\w+.-]*):", url, re.I):
        raise HandsError("url needs a scheme, e.g. https://")
    if _mac(d):
        if app:
            return f"open -a {shlex.quote(app)}"
        return f"open {shlex.quote(url) if url else _path(path)}"
    target = shlex.quote(url) if url else (_path(path) if path else "")
    if app:
        return (f"ha_gui || exit 4\nif command -v gtk-launch >/dev/null 2>&1 && gtk-launch {shlex.quote(app)} "
                f">/dev/null 2>&1; then :; else nohup {shlex.quote(app)} >/dev/null 2>&1 & fi")
    return (f"ha_gui || exit 4\nha_need xdg-open {shlex.quote(_install_hint('xdg-open'))}\n"
            f"nohup xdg-open {target} >/dev/null 2>&1 &\nsleep 0.5")


def clipboard_read_script(d: dict) -> str:
    if _mac(d):
        return "pbpaste"
    return ("ha_gui || exit 4\n"
            "if [ -n \"$WAYLAND_DISPLAY\" ] && command -v wl-paste >/dev/null 2>&1; then wl-paste --no-newline\n"
            "elif command -v xclip >/dev/null 2>&1; then xclip -selection clipboard -o\n"
            "elif command -v xsel >/dev/null 2>&1; then xsel -bo\n"
            "else echo 'HA_ERR no clipboard tool: install xclip (X11) or wl-clipboard (Wayland).' >&2; exit 5; fi")


def clipboard_write_script(d: dict, text: str) -> str:
    feed = f"printf '%s' '{_b64(text or '')}' | ha_b64d"
    if _mac(d):
        return f"{feed} | pbcopy"
    return ("ha_gui || exit 4\n"
            f"if [ -n \"$WAYLAND_DISPLAY\" ] && command -v wl-copy >/dev/null 2>&1; then {feed} | wl-copy\n"
            f"elif command -v xclip >/dev/null 2>&1; then {feed} | xclip -selection clipboard -i >/dev/null 2>&1\n"
            f"elif command -v xsel >/dev/null 2>&1; then {feed} | xsel -bi\n"
            "else echo 'HA_ERR no clipboard tool: install xclip (X11) or wl-clipboard (Wayland).' >&2; exit 5; fi")


def notify_script(d: dict, title: str, body: str) -> str:
    if _mac(d):
        tag, src = _heredoc(f"display notification {_apple_str(body or '')} with title {_apple_str(title or 'Hermes')}")
        return f"osascript <<'{tag}'\n{src}\n{tag}"
    return (f"ha_gui || exit 4\nha_need notify-send {shlex.quote(_install_hint('notify-send'))}\n"
            f"notify-send {shlex.quote(title or 'Hermes')} {shlex.quote(body or '')}")


def run_op(runner, d: dict, body: str, timeout: float) -> Result:
    """Run one operation; raise HandsError with a plain reason when SSH or the script failed."""
    r = runner.run(d, script(d, body), timeout)
    problem = ssh_problem(r, d)
    if problem:
        raise HandsError(problem)
    return r


def failure(r: Result) -> str | None:
    """The script's own error (HA_ERR ...) or a non-zero exit, as text; None when it worked."""
    if r.timed_out:
        return f"timed out after {r.ms // 1000}s (it may or may not have finished)"
    if r.code == 0:
        return None
    errs = [line[7:] for line in r.err_text.splitlines() if line.startswith("HA_ERR ")]
    return errs[-1] if errs else f"exit {r.code}: {r.err_text[-400:] or '(no output)'}"


def clip(data: bytes, cap: int = OUT_CAP) -> tuple[str, bool]:
    text = data.decode("utf-8", "replace")
    if len(text) <= cap:
        return text, False
    half = cap // 2
    return text[:half] + f"\n... [{len(text) - cap} characters cut] ...\n" + text[-half:], True
