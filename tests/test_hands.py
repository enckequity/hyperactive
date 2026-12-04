"""Hands over SSH. Two layers:
  - a fake runner checks the scripts, parsing, policy and audit without any SSH;
  - a throwaway sshd on 127.0.0.1 (own host key, own authorized_keys, never the system's) runs the
    real thing, plus GUI input on a private Xvfb display when Xvfb, xterm and xdotool exist.
Skipped parts say why. Run: python -m pytest tests/test_hands.py"""

import base64
import importlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"

# Import the plugin's modules as a package without running __init__ (which needs Hermes).
_pkg = types.ModuleType("ha_pkg")
_pkg.__path__ = [str(PLUGIN)]
sys.modules.setdefault("ha_pkg", _pkg)
store = importlib.import_module("ha_pkg.store")
hands = importlib.import_module("ha_pkg.hands")
jobs = importlib.import_module("ha_pkg.jobs")
hands_tools = importlib.import_module("ha_pkg.hands_tools")


class FakeRunner:
    def __init__(self, replies=None):
        self.scripts = []
        self.replies = list(replies or [])

    def run(self, d, script, timeout):
        self.scripts.append(script)
        r = self.replies.pop(0) if self.replies else hands.Result(0, b"", b"")
        return r(script) if callable(r) else r


@pytest.fixture
def db(tmp_path):
    conn = store.connect(tmp_path / "hyperactive.db")
    yield conn
    conn.close()


def _png(w, h):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (40, 90, 160)).save(buf, "PNG")
    return buf.getvalue()


MAC_CHECK = b"os=Darwin\narch=arm64\nhost=air\nuser=sam\nshell=/bin/zsh\nversion=macOS 15.1\nscreen=1470x956\n" \
            b"has=screencapture\nhas=osascript\nhas=pbcopy\nhas=pbpaste\nhas=open\nhas=zsh\n"
X11_CHECK = b"os=Linux\narch=x86_64\nhost=tower\nuser=sam\nshell=/bin/bash\nversion=Arch Linux\ndisplay=:0\n" \
            b"wayland=\nscreen=2560x1440\nhas=xdotool\nhas=scrot\nhas=xdg-open\nhas=bash\n"


def _mac(db, runner=None):
    hands.add_device(db, "air", "sam@air.local")
    hands.check(db, runner or FakeRunner([hands.Result(0, MAC_CHECK, b"")]), "air")
    return hands.device(db, "air")


# --- devices, targets, check ----------------------------------------------------------------

def test_targets_and_device_records(db):
    assert hands.parse_target("sam@air.local") == ("sam@air.local", None)
    assert hands.parse_target("sam@10.0.0.5:2222") == ("sam@10.0.0.5", 2222)
    assert hands.parse_target("tower") == ("tower", None)
    for bad in ("-oProxyCommand=x", "sam@host;rm", "a b@c", "sam@host:99999", ""):
        with pytest.raises(hands.HandsError):
            hands.parse_target(bad)
    d = hands.add_device(db, "laptop", "sam@laptop.local:2200", identity_file="~/.ssh/id_ed25519")
    assert (d["target"], d["port"], d["level"], d["read_level"]) == ("sam@laptop.local", 2200, "ask", "ask")
    with pytest.raises(hands.HandsError):
        hands.add_device(db, "Laptop", "x@y")  # names are case-insensitive
    with pytest.raises(hands.HandsError):
        hands.add_device(db, "evil", "x@y", identity_file="key; rm -rf ~")
    assert hands.device(db, None)["name"] == "laptop"  # the only one
    hands.add_device(db, "tower", "sam@tower")
    with pytest.raises(hands.HandsError, match="say which device"):
        hands.device(db, None)
    argv = hands.SSHRunner().argv(hands.device(db, "laptop"))
    assert "BatchMode=yes" in argv and "ControlMaster=auto" in argv and argv[-3:] == ["--", "sam@laptop.local", "/bin/sh -s"]
    assert argv[argv.index("-p") + 1] == "2200" and "IdentitiesOnly=yes" in argv
    hands.set_level(db, "tower", "on", read=True)
    assert hands.level_for(hands.device(db, "tower"), "screenshot") == "on"
    assert hands.level_for(hands.device(db, "tower"), "click") == "ask"
    with pytest.raises(hands.HandsError):
        hands.set_level(db, "tower", "always")


def test_check_reports_capabilities_and_fixes(db):
    hands.add_device(db, "air", "sam@air.local")
    r = hands.check(db, FakeRunner([hands.Result(0, MAC_CHECK, b"")]), "air")
    assert r["reachable"] and r["os"] == "macOS 15.1" and "screenshot" in r["can"] and "applescript" in r["can"]
    assert any("brew install cliclick" in m for m in r["missing"])
    assert any("sshd-keygen-wrapper" in m for m in r["missing"])
    hands.add_device(db, "tower", "sam@tower")
    r = hands.check(db, FakeRunner([hands.Result(0, X11_CHECK, b"")]), "tower")
    assert set(r["cannot"]) == {"applescript", "clipboard", "notify"}
    assert any("xclip" in m for m in r["missing"]) and any("notify-send" in m for m in r["missing"])
    wayland = X11_CHECK.replace(b"display=:0", b"display=").replace(b"wayland=", b"wayland=wayland-0")
    hands.add_device(db, "deck", "sam@deck")
    r = hands.check(db, FakeRunner([hands.Result(0, wayland, b"")]), "deck")
    assert "screenshot" in r["cannot"] and any("grim" in m for m in r["missing"])


@pytest.mark.parametrize("err,expect", [
    (b"sam@air: Permission denied (publickey).", "ssh-copy-id"),
    (b"Host key verification failed.", "accept it"),
    (b"ssh: Could not resolve hostname air: Name or service not known", "can't resolve"),
    (b"ssh: connect to host air port 22: Connection refused", "Remote Login"),
    (b"ssh: connect to host air port 22: Connection timed out", "unreachable"),
])
def test_ssh_failures_are_explained(db, err, expect):
    hands.add_device(db, "air", "sam@air")
    r = hands.check(db, FakeRunner([hands.Result(255, b"", err)]), "air")
    assert not r["reachable"] and expect in r["problem"]


# --- scripts ----------------------------------------------------------------------------------

def test_mac_and_linux_input_scripts(db):
    mac = _mac(db)
    assert "cliclick dc:10,20" in hands.click_script(mac, 10, 20, "left", 2)
    assert "osascript -l JavaScript" in hands.click_script(mac, 10, 20, "middle")
    assert 'key code 36 using {command down}' in hands.key_script(mac, "cmd+Return")
    assert 'keystroke "c" using {command down, shift down}' in hands.key_script(mac, "cmd+shift+c")
    t = hands.type_script(mac, 'say "hi"\\now\nline2')
    assert 'keystroke "say \\"hi\\"\\\\now"' in t and "key code 36" in t and t.startswith("osascript <<'HA_")
    assert "CGEventCreateScrollWheelEvent2" in hands.scroll_script(mac, 0, 3)
    hands.add_device(db, "tower", "sam@tower")
    hands.check(db, FakeRunner([hands.Result(0, X11_CHECK, b"")]), "tower")
    x = hands.device(db, "tower")
    assert "xdotool mousemove 10 20 click --repeat 3 --delay 80 3" in hands.click_script(x, 10, 20, "right", 3)
    assert "xdotool key --clearmodifiers super+Return" in hands.key_script(x, "cmd+enter")
    assert "xdotool click --repeat 2 --delay 30 4" in hands.scroll_script(x, 0, -2)
    with pytest.raises(hands.HandsError):
        hands.key_script(x, "ctrl+$(reboot)")


def test_secrets_and_file_contents_never_reach_a_command_line(db):
    secret = "hunter2 'quoted' $(rm -rf ~)"
    hands.add_device(db, "tower", "sam@tower")
    hands.check(db, FakeRunner([hands.Result(0, X11_CHECK, b"")]), "tower")
    x = hands.device(db, "tower")
    for s in (hands.type_script(x, secret), hands.clipboard_write_script(x, secret),
              hands.file_write_script("~/notes.txt", secret), hands.shell_script(secret, None, 10)):
        assert secret not in s and "hunter2" not in s  # base64 into a shell builtin, never argv
        assert base64.b64encode(secret.encode()).decode() in s
    mac = _mac(db)
    t = hands.type_script(mac, secret)  # inside an osascript heredoc on stdin, not argv
    assert t.startswith("osascript <<'HA_") and "hunter2" in t


def test_paths_and_open_are_quoted(db):
    assert hands._path("~/My Docs/a'b.txt") == '"$HOME"/' + "'My Docs/a'\"'\"'b.txt'"
    assert hands._path("/etc/hosts") == "/etc/hosts"
    mac = _mac(db)
    assert hands.open_script(mac, app="Visual Studio Code") == "open -a 'Visual Studio Code'"
    with pytest.raises(hands.HandsError):
        hands.open_script(mac, url="javascript-free-but-no-scheme")
    with pytest.raises(hands.HandsError):
        hands.open_script(mac, url="https://a", app="b")
    with pytest.raises(hands.HandsError):
        hands.applescript_script({**mac, "os": "linux"}, "beep")


def test_screenshot_scaling_and_coordinate_mapping(db):
    pytest.importorskip("PIL")
    mac = _mac(db)
    out = b"HA_META pos=735,478 points=1470x956\n" + base64.b64encode(_png(2940, 1912))
    shot = hands.read_shot(db, mac, out)
    assert (shot["width"], shot["height"]) == (1568, 1020) and shot["native"] == [2940, 1912]
    assert shot["pointer"] == [784, 510]  # points -> screenshot pixels
    assert hands.png_size(shot["png"]) == (1568, 1020)
    x, y, note = hands.to_input(hands.device(db, "air"), 784, 510)
    assert (x, y, note) == (735, 478, "")  # screenshot pixels -> points
    small = hands.read_shot(db, mac, b"HA_META pos= points=\n" + base64.b64encode(_png(800, 600)))
    assert (small["width"], small["pointer"]) == (800, None)


# --- the gate and the audit -------------------------------------------------------------------

@pytest.fixture
def ctl(tmp_path):
    path = tmp_path / "hyperactive.db"
    store.connect(path).close()
    runner = FakeRunner()
    h = hands_tools.Hands(lambda: store.connect(path), lambda: tmp_path, runner=runner)
    conn = store.connect(path)
    hands.add_device(conn, "tower", "sam@tower")
    runner.replies.append(hands.Result(0, X11_CHECK, b""))
    hands.check(conn, runner, "tower")
    conn.close()
    h.conn = lambda: store.connect(path)
    return h


def test_ask_level_goes_through_hermes_approval(ctl):
    args = {"device": "tower", "command": "brew upgrade"}
    d = ctl.pre_tool_call(tool_name="ha_device_shell", args=args)
    assert d["action"] == "approve" and d["message"] == "hyperactive wants to run `brew upgrade` on tower"
    assert d["rule_key"].startswith("hyperactive:tower:shell:")
    ctl.runner.replies.append(hands.Result(0, b"done\n", b""))
    out = json.loads(ctl.handler("ha_device_shell")(args))
    assert out["success"] and out["stdout"] == "done\n" and out["exit_code"] == 0
    conn = ctl.conn()
    row = hands.recent_actions(conn, "tower")[0]
    assert (row["decision"], row["ok"], row["exit_code"]) == ("approved", 1, 0)
    # Without the hook (a dispatch path that skipped it), an ask device refuses and runs nothing.
    n = len(ctl.runner.scripts)
    out = json.loads(ctl.handler("ha_device_shell")({"device": "tower", "command": "ls"}))
    assert not out["success"] and "approval" in out["error"] and len(ctl.runner.scripts) == n
    assert hands.recent_actions(conn, "tower")[0]["decision"] == "refused (no approval path)"


def test_off_blocks_on_runs_and_reads_have_their_own_level(ctl):
    conn = ctl.conn()
    hands.set_level(conn, "tower", "off")
    d = ctl.pre_tool_call(tool_name="ha_device_click", args={"device": "tower", "x": 1, "y": 2})
    assert d["action"] == "block" and "/ha device level tower" in d["message"]
    out = json.loads(ctl.handler("ha_device_click")({"device": "tower", "x": 1, "y": 2}))
    assert not out["success"] and "off" in out["error"]
    assert ctl.pre_tool_call(tool_name="ha_device_file_list", args={"device": "tower", "path": "~"})["action"] == "approve"
    hands.set_level(conn, "tower", "on", read=True)
    assert ctl.pre_tool_call(tool_name="ha_device_file_list", args={"device": "tower", "path": "~"}) is None
    ctl.runner.replies.append(hands.Result(0, b"total 0\n", b""))
    assert json.loads(ctl.handler("ha_device_file_list")({"device": "tower", "path": "~"}))["listing"] == "total 0\n"
    hands.set_level(conn, "tower", "on")
    out = json.loads(ctl.handler("ha_device_key")({"device": "tower", "keys": "ctrl+l"}))  # on: no hook needed
    assert out["success"] and "xdotool key --clearmodifiers ctrl+l" in ctl.runner.scripts[-1]
    assert hands.recent_actions(conn, "tower")[0]["decision"] == "allowed (on)"


def test_secrets_stay_out_of_the_prompt_and_the_audit(ctl):
    args = {"device": "tower", "text": "correct horse battery", "secret": True}
    d = ctl.pre_tool_call(tool_name="ha_device_type", args=args)
    assert d["message"] == "hyperactive wants to type a secret (21 characters) on tower"
    json.loads(ctl.handler("ha_device_type")(args))
    conn = ctl.conn()
    dump = json.dumps([dict(r) for r in conn.execute("SELECT * FROM device_actions")])
    dump += json.dumps([dict(r) for r in conn.execute("SELECT * FROM events")])
    assert "horse" not in dump


def test_hook_ignores_other_tools_and_never_raises(ctl):
    assert ctl.pre_tool_call(tool_name="terminal", args={"command": "ls"}) is None
    assert ctl.pre_tool_call(tool_name="ha_device_shell", args={"device": "nope", "command": "x"}) is None  # handler explains
    assert ctl.pre_tool_call(tool_name="ha_device_add", args={"name": "x", "target": "a@b"})["action"] == "approve"
    broken = hands_tools.Hands(lambda: 1 / 0, lambda: "/tmp", runner=FakeRunner())
    assert broken.pre_tool_call(tool_name="ha_device_shell", args={})["action"] == "block"  # fail closed
    assert broken.pre_tool_call(tool_name="web_search", args={}) is None


def test_device_job_is_gated_and_started_over_ssh(ctl):
    a = {"action": "start", "device": "tower", "command": "make -j8", "title": "build"}
    assert ctl.pre_tool_call(tool_name="ha_job", args=a)["message"] == "hyperactive wants to start a background job on tower: `make -j8`"
    assert ctl.pre_tool_call(tool_name="ha_job", args={"action": "list"}) is None
    ctl.runner.replies.append(hands.Result(0, b"started\n", b""))
    conn = ctl.conn()
    out = ctl.job(conn, a)
    assert out["job"]["where"] == "tower" and out["job"]["status"] == "running"
    assert "nohup /bin/sh" in ctl.runner.scripts[-1] and "make -j8" in ctl.runner.scripts[-1]
    ctl.runner.replies.append(hands.Result(0, b"HA_EXIT 0\nlinking...\nok\n", b""))
    assert jobs.poll(conn, ctl.runner) == [out["job"]["id"]]
    assert jobs.job(conn, out["job"]["id"])["tail"] == "linking...\nok\n"


# --- the real thing: a throwaway sshd on 127.0.0.1 ---------------------------------------------

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def sshd(tmp_path_factory):
    sshd_bin = shutil.which("sshd") or ("/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else None)
    if not sshd_bin or not shutil.which("ssh") or not shutil.which("ssh-keygen"):
        pytest.skip("no OpenSSH server/client here: real-SSH tests skipped (the fake-runner tests still ran)")
    d = tmp_path_factory.mktemp("sshd")
    for k in ("host_key", "client_key"):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(d / k)], check=True)
    (d / "authorized_keys").write_text((d / "client_key.pub").read_text())
    port = _free_port()
    user = os.environ.get("USER") or subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    (d / "sshd_config").write_text(
        f"Port {port}\nListenAddress 127.0.0.1\nHostKey {d}/host_key\nAuthorizedKeysFile {d}/authorized_keys\n"
        f"PasswordAuthentication no\nKbdInteractiveAuthentication no\nUsePAM no\nStrictModes no\n"
        f"PidFile {d}/sshd.pid\nAllowUsers {user}\n")
    proc = subprocess.Popen([sshd_bin, "-D", "-f", str(d / "sshd_config"), "-E", str(d / "log")])
    (d / "known_hosts").write_text(f"[127.0.0.1]:{port} " + " ".join((d / "host_key.pub").read_text().split()[:2]) + "\n")
    old = os.environ.get("HYPERACTIVE_SSH_OPTS")
    os.environ["HYPERACTIVE_SSH_OPTS"] = (f"-o UserKnownHostsFile={d}/known_hosts -i {d}/client_key "
                                          "-o IdentitiesOnly=yes")
    for _ in range(50):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.1)
    yield f"{user}@127.0.0.1:{port}"
    proc.terminate()
    if old is None:
        os.environ.pop("HYPERACTIVE_SSH_OPTS", None)
    else:
        os.environ["HYPERACTIVE_SSH_OPTS"] = old


@pytest.fixture
def real(tmp_path, sshd):
    path = tmp_path / "hyperactive.db"
    conn = store.connect(path)
    hands.add_device(conn, "loop", sshd)
    conn.close()
    h = hands_tools.Hands(lambda: store.connect(path), lambda: tmp_path)
    h.conn = lambda: store.connect(path)
    conn = h.conn()
    hands.set_level(conn, "loop", "on")
    hands.set_level(conn, "loop", "on", read=True)
    conn.close()
    return h


def call(h, tool, **args):
    out = h.handler(tool)({"device": "loop", **args})
    return out if isinstance(out, dict) else json.loads(out)


def test_real_ssh_check_shell_and_files(real, tmp_path):
    r = call(real, "ha_device_check")
    assert r["reachable"] and "shell" in r["can"]
    r = call(real, "ha_device_shell", command="echo out; echo err >&2; exit 7")
    assert (r["exit_code"], r["stdout"], r["stderr"]) == (7, "out\n", "err\n")
    r = call(real, "ha_device_shell", command="pwd", cwd=str(tmp_path))
    assert r["stdout"].strip() == str(tmp_path)
    r = call(real, "ha_device_shell", command="true", cwd="/no/such/dir")
    assert r["exit_code"] == 126 and "no such folder" in r["error"]
    r = call(real, "ha_device_shell", command="sleep 5", timeout=1)
    assert "timed out" in r["note"]
    target = tmp_path / "sub dir" / "f'x.txt"
    text = "line one\nünïcode ✓\n$HOME stays literal\n"
    assert call(real, "ha_device_file_write", path=str(target), text=text)["size"] == len(text.encode())
    assert target.read_text() == text
    r = call(real, "ha_device_file_write", path=str(target), text="again")
    assert not r["success"] and "already exists" in r["error"]
    call(real, "ha_device_file_write", path=str(target), text="tail\n", mode="append")
    assert call(real, "ha_device_file_read", path=str(target))["text"] == text + "tail\n"
    assert "f'x.txt" in call(real, "ha_device_file_list", path=str(target.parent))["listing"]
    assert "no such file" in call(real, "ha_device_file_read", path=str(tmp_path / "nope"))["error"]


def test_real_ssh_background_job(real, tmp_path):
    conn = real.conn()
    out = real.job(conn, {"device": "loop", "command": "echo step1; sleep 0.5; echo step2; exit 0", "title": "remote"})
    jid = out["job"]["id"]
    deadline = time.time() + 15
    while not jobs.poll(conn, real.runner) and time.time() < deadline:
        time.sleep(0.3)
    j = jobs.job(conn, jid)
    assert j["status"] == "done" and j["exit_code"] == 0 and "step2" in j["tail"]
    out = real.job(conn, {"device": "loop", "command": "sleep 60", "title": "long"})
    time.sleep(0.5)
    assert jobs.cancel(conn, out["job"]["id"], real.runner)["status"] == "cancelled"
    remote = Path.home() / jobs.REMOTE_DIR
    for p in remote.glob(f"{jid}-*"):
        shutil.rmtree(p, ignore_errors=True)
    for p in remote.glob(f"{out['job']['id']}-*"):
        shutil.rmtree(p, ignore_errors=True)


@pytest.fixture
def xvfb(real):
    if not all(shutil.which(t) for t in ("Xvfb", "xterm", "xdotool", "scrot")):
        pytest.skip("Xvfb/xterm/xdotool/scrot not all installed: GUI-over-SSH test skipped")
    disp = f":{_free_port() % 400 + 200}"
    x = subprocess.Popen(["Xvfb", disp, "-screen", "0", "1920x1200x24", "-nolisten", "tcp", "-noreset"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1)
    conn = real.conn()
    conn.execute("UPDATE devices SET display=?, os='' WHERE name='loop'", (disp,))
    conn.commit()
    yield disp
    x.terminate()


def test_real_gui_over_ssh(real, xvfb, tmp_path):
    pytest.importorskip("PIL")
    typed = tmp_path / "typed.txt"
    term = subprocess.Popen(["xterm", "-geometry", "200x60+0+0", "-e", f"sh -c 'read l; printf %s \"$l\" > {typed}'"],
                            env={**os.environ, "DISPLAY": xvfb})
    time.sleep(1.5)
    try:
        shot = call(real, "ha_device_screenshot")
        assert shot["_multimodal"] and "1568x980 px" in shot["text_summary"]
        assert call(real, "ha_device_click", x=300, y=200)["done"]
        assert call(real, "ha_device_type", text="s3cret pass!", secret=True)["done"]
        assert call(real, "ha_device_key", keys="Return")["done"]
        for _ in range(30):
            if typed.exists():
                break
            time.sleep(0.1)
        assert typed.read_text() == "s3cret pass!"
        term.wait(timeout=5)
        after = call(real, "ha_device_move", x=100, y=100, screenshot_after=True)
        assert "pointer at 100,100" in after["text_summary"], after["text_summary"]
        call(real, "ha_device_drag", x=10, y=10, x2=784, y2=490)
        pos = subprocess.run(["xdotool", "getmouselocation"], env={**os.environ, "DISPLAY": xvfb},
                             capture_output=True, text=True).stdout
        assert pos.startswith("x:960 y:600")  # screenshot pixels scaled back to the 1920x1200 screen
    finally:
        term.terminate()


def test_screenshots_can_come_back_as_files(tmp_path):
    pytest.importorskip("PIL")
    path = tmp_path / "hyperactive.db"
    conn = store.connect(path)
    d = _mac(conn)
    h = hands_tools.Hands(lambda: store.connect(path), lambda: tmp_path, runner=FakeRunner(), images=lambda: False)
    shot = hands.read_shot(conn, d, b"HA_META pos=1,1 points=800x600\n" + base64.b64encode(_png(800, 600)))
    out = h._image(d, shot)
    assert "_multimodal" not in out and Path(out["screenshot"]).read_bytes()[:4] == b"\x89PNG"
    assert "vision_analyze" in out["note"]
    assert hands_tools.Hands(lambda: None, lambda: tmp_path)._image(d, shot)["_multimodal"]


def test_identical_calls_each_need_their_own_pass(ctl):
    args = {"device": "tower", "x": 5, "y": 5}
    for _ in range(2):
        assert ctl.pre_tool_call(tool_name="ha_device_click", args=args)["action"] == "approve"
    assert json.loads(ctl.handler("ha_device_click")(args))["success"]
    assert json.loads(ctl.handler("ha_device_click")(args))["success"]
    assert not json.loads(ctl.handler("ha_device_click")(args))["success"]  # a third, unapproved


def test_control_socket_path_stays_short_inside_hermes(monkeypatch, tmp_path):
    # Hermes sets TMPDIR deep inside HERMES_HOME; a socket path over 104 bytes breaks every SSH call.
    deep = tmp_path / ("x" * 90)
    deep.mkdir()
    monkeypatch.setattr(hands.tempfile, "gettempdir", lambda: str(deep))
    path = hands.control_dir()
    assert path is None or len(path) + 1 + 40 + 18 <= 104
    argv = hands.SSHRunner().argv({"target": "a@b"})
    assert any(o.startswith("ControlPath=/tmp/") for o in argv) or "ControlMaster=no" in argv
    monkeypatch.setattr(hands.os.path, "join", lambda *a: "/" + "y" * 100)
    assert hands.control_dir() is None and "ControlMaster=no" in hands.SSHRunner().argv({"target": "a@b"})


def test_a_blocked_call_never_admits_a_later_one(ctl):
    # Hermes's gate refused call c1 (post_tool_call status=blocked); an identical later call that
    # somehow skipped the hook must not ride on c1's record.
    args = {"device": "tower", "command": "rm -rf ~/build"}
    assert ctl.pre_tool_call(tool_name="ha_device_shell", args=args, tool_call_id="c1")["action"] == "approve"
    ctl.post_tool_call(tool_name="ha_device_shell", args=args, status="blocked", tool_call_id="c1",
                       error_message="BLOCKED: denied")
    n = len(ctl.runner.scripts)
    out = json.loads(ctl.handler("ha_device_shell")(args))
    assert not out["success"] and len(ctl.runner.scripts) == n
    rows = hands.recent_actions(ctl.conn(), "tower")
    assert rows[-1]["decision"] == "not approved" and rows[-1]["ok"] == 0
    # Raised to on afterwards: the new call is logged on its own row, nothing stale is reused.
    hands.set_level(ctl.conn(), "tower", "on")
    assert ctl.pre_tool_call(tool_name="ha_device_shell", args=args, tool_call_id="c2") is None
    json.loads(ctl.handler("ha_device_shell")(args))
    rows = hands.recent_actions(ctl.conn(), "tower")
    assert (rows[0]["decision"], rows[0]["ok"]) == ("allowed (on)", 1)
    assert ctl.post_tool_call(tool_name="terminal", args={}, status="blocked") is None
