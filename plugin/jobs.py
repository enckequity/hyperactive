"""Background jobs: long commands that outlive the turn that started them.

A job runs detached, here (the machine Hermes runs on) or on a registered device, in a folder of
its own: run.sh (the command), wrapper.sh, log, pid and, once the command ends, exit. The
wrapper writes exit itself, so the end is known even if nobody was watching. A watchdog in the
wrapper stops the job's process group at its timeout (exit 124).

The pulse calls poll() every few minutes: finished jobs get their exit code and the log's tail
recorded, and the wake job (pulse.wake) hands them to the model, which tells the user or carries
on with the next step. Stdlib only.
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
from datetime import timedelta
from pathlib import Path

try:
    from . import hands, store
except ImportError:  # loaded as a top-level module by the cron shim
    import hands  # type: ignore[no-redef]
    import store  # type: ignore[no-redef]

DEFAULT_TIMEOUT = 2 * 3600
MAX_TIMEOUT = 24 * 3600
TAIL_BYTES = 3000
REMOTE_DIR = ".cache/hyperactive/jobs"
# A local job gets only these from Hermes's environment, so provider keys and other secrets the
# gateway or CLI holds never reach the command.
JOB_ENV_KEYS = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "SHELL", "TMPDIR", "TERM")

WRAPPER = """d={dir}
echo $$ > "$d/pid"
cd {cwd} 2>/dev/null || {{ echo "hyperactive: no such folder: "{cwd_label} >> "$d/log"; echo 126 > "$d/exit"; exit 126; }}
if [ "$(uname -s)" = Darwin ]; then sh=zsh; elif command -v bash >/dev/null 2>&1; then sh=bash; else sh=/bin/sh; fi
( sleep {timeout} && {{ echo 124 > "$d/exit.tmp" && mv "$d/exit.tmp" "$d/exit"; echo "[hyperactive: stopped after {timeout}s]" >> "$d/log"; kill -TERM 0; }} ) &
w=$!
"$sh" -l "$d/run.sh" < /dev/null >> "$d/log" 2>&1
c=$?
pkill -P $w 2>/dev/null; kill $w 2>/dev/null
[ -e "$d/exit" ] || {{ echo "$c" > "$d/exit.tmp" && mv "$d/exit.tmp" "$d/exit"; }}
"""


def _wrapper(dir_word: str, cwd: str | None, timeout: int) -> str:
    cwd_word = hands._path(cwd) if cwd else '"$HOME"'
    return WRAPPER.format(dir=dir_word, cwd=cwd_word, cwd_label=shlex.quote(cwd or "~"), timeout=int(timeout))


def job_env() -> dict:
    """The environment a local job runs with: a short allowlist from os.environ, nothing else."""
    return {k: os.environ[k] for k in JOB_ENV_KEYS if k in os.environ}


def start(conn, data_dir: Path, command: str, *, title: str = "", device: dict | None = None, runner=None,
          cwd: str | None = None, timeout_s: int | None = None, goal_id=None) -> dict:
    if not (command or "").strip():
        raise store.StoreError("a job needs a command")
    timeout = max(1, min(MAX_TIMEOUT, int(timeout_s or DEFAULT_TIMEOUT)))
    gid = store.resolve_goal(conn, goal_id) if goal_id else None
    cur = conn.execute("INSERT INTO jobs (title, command, device, cwd, goal_id, timeout_s, started_at) "
                       "VALUES (?,?,?,?,?,?,?)", ((title or command)[:120], command, device["name"] if device else None,
                                                  cwd or "", gid, timeout, store.iso(store.now())))
    job_id = cur.lastrowid
    try:
        if device is None:
            jdir = data_dir / "jobs" / str(job_id)
            jdir.mkdir(parents=True, exist_ok=True)
            (jdir / "run.sh").write_text(command + "\n")
            (jdir / "wrapper.sh").write_text(_wrapper(shlex.quote(str(jdir)), cwd, timeout))
            subprocess.Popen(["/bin/sh", str(jdir / "wrapper.sh")], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                             cwd=str(jdir), env=job_env())
            where = str(jdir)
        else:
            rel = f"{REMOTE_DIR}/{job_id}-{os.urandom(3).hex()}"
            tag, cmd = hands._heredoc(command)
            wtag, wrap = hands._heredoc(_wrapper(f'"$HOME"/{shlex.quote(rel)}', cwd, timeout))
            body = (f"d=\"$HOME\"/{shlex.quote(rel)}\nmkdir -p \"$d\" || exit 1\n"
                    f"cat > \"$d/run.sh\" <<'{tag}'\n{cmd}\n{tag}\n"
                    f"cat > \"$d/wrapper.sh\" <<'{wtag}'\n{wrap}\n{wtag}\n"
                    "set -m\nnohup /bin/sh \"$d/wrapper.sh\" >/dev/null 2>&1 < /dev/null &\necho started")
            r = hands.run_op(runner, device, body, 30)
            fail = hands.failure(r)
            if fail:
                raise hands.HandsError(f"couldn't start the job on {device['name']}: {fail}")
            where = f"~/{rel}"
    except Exception:
        conn.execute("UPDATE jobs SET status='failed', ended_at=?, tail='could not start' WHERE id=?",
                     (store.iso(store.now()), job_id))
        conn.commit()
        raise
    conn.execute("UPDATE jobs SET dir=? WHERE id=?", (where, job_id))
    store.log(conn, "job.start", gid, (title or command)[:200], f"job:{job_id}")
    conn.commit()
    return job(conn, job_id)


def job(conn, job_id: int) -> dict:
    row = conn.execute("SELECT * FROM jobs WHERE id=?", (int(job_id),)).fetchone()
    if row is None:
        raise store.StoreError(f"no job #{job_id}")
    out = dict(row)
    out["where"] = row["device"] or "this machine"
    out["started_local"] = store.local_time(row["started_at"])
    return out


def jobs(conn, *, running_only: bool = False, limit: int = 15) -> list[dict]:
    sql = "SELECT id FROM jobs" + (" WHERE status='running'" if running_only else "") + " ORDER BY id DESC LIMIT ?"
    return [job(conn, r["id"]) for r in conn.execute(sql, (limit,))]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _read_local(jdir: Path) -> tuple[str | None, str, int | None]:
    exit_text = (jdir / "exit").read_text().strip() if (jdir / "exit").exists() else None
    log = jdir / "log"
    tail = ""
    if log.exists():
        with open(log, "rb") as f:
            f.seek(max(0, log.stat().st_size - TAIL_BYTES))
            tail = f.read().decode("utf-8", "replace")
    pid = None
    try:
        pid = int((jdir / "pid").read_text().strip())
    except (OSError, ValueError):
        pass
    return exit_text, tail, pid


def _finish(conn, j: dict, code: int | None, tail: str, status: str | None = None) -> None:
    status = status or ("done" if code == 0 else "timeout" if code == 124 else "failed")
    conn.execute("UPDATE jobs SET status=?, exit_code=?, tail=?, ended_at=? WHERE id=?",
                 (status, code, tail[-TAIL_BYTES:], store.iso(store.now()), j["id"]))
    store.log(conn, f"job.{status}", j["goal_id"], f"{j['title']} (exit {code})", f"job:{j['id']}")


def poll(conn, runner=None, at=None) -> list[int]:
    """Record every running job that has ended. Returns their ids. Unreachable devices are retried
    on the next pulse; a local job whose process vanished without an exit code is marked lost."""
    at = at or store.now()
    ended = []
    for j in jobs(conn, running_only=True, limit=200):
        if j["device"] is None:
            jdir = Path(j["dir"])
            exit_text, tail, pid = _read_local(jdir)
            if exit_text is not None:
                _finish(conn, j, int(exit_text) if exit_text.lstrip("-").isdigit() else None, tail)
                ended.append(j["id"])
            elif pid is not None and not _alive(pid):
                _finish(conn, j, None, tail + "\n[hyperactive: the job's process vanished without an exit code]", "lost")
                ended.append(j["id"])
            elif pid is None and at - store.parse_iso(j["started_at"]) > timedelta(minutes=5):
                _finish(conn, j, None, tail + "\n[hyperactive: the job never started]", "lost")
                ended.append(j["id"])
            continue
        if runner is None:
            continue
        try:
            d = hands.device(conn, j["device"])
        except hands.HandsError:
            _finish(conn, j, None, "[hyperactive: the device was removed]", "lost")
            ended.append(j["id"])
            continue
        rel = j["dir"][2:] if j["dir"].startswith("~/") else j["dir"]
        body = (f"d=\"$HOME\"/{shlex.quote(rel)}\nif [ -e \"$d/exit\" ]; then echo \"HA_EXIT $(cat \"$d/exit\")\"; "
                f"tail -c {TAIL_BYTES} \"$d/log\" 2>/dev/null\n"
                "elif [ -e \"$d/pid\" ] && ! kill -0 \"$(cat \"$d/pid\")\" 2>/dev/null; then echo HA_LOST; "
                f"tail -c {TAIL_BYTES} \"$d/log\" 2>/dev/null\nelse echo HA_RUNNING; fi")
        try:
            r = hands.run_op(runner, d, body, 20)
        except hands.HandsError:
            continue  # unreachable now; try again next pulse
        head, _, rest = r.out.decode("utf-8", "replace").partition("\n")
        if head.startswith("HA_EXIT "):
            code = head[8:].strip()
            _finish(conn, j, int(code) if code.lstrip("-").isdigit() else None, rest)
            ended.append(j["id"])
        elif head == "HA_LOST":
            _finish(conn, j, None, rest + "\n[hyperactive: the job's process vanished without an exit code]", "lost")
            ended.append(j["id"])
    conn.commit()
    return ended


def cancel(conn, job_id: int, runner=None) -> dict:
    j = job(conn, job_id)
    if j["status"] != "running":
        return {**j, "note": f"already {j['status']}"}
    if j["device"] is None:
        _, tail, pid = _read_local(Path(j["dir"]))
        if pid:
            try:
                os.killpg(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
    else:
        d = hands.device(conn, j["device"])
        rel = j["dir"][2:] if j["dir"].startswith("~/") else j["dir"]
        hands.run_op(runner, d, f"d=\"$HOME\"/{shlex.quote(rel)}\n[ -e \"$d/pid\" ] && kill -TERM -\"$(cat \"$d/pid\")\" "
                                f"2>/dev/null; kill -TERM \"$(cat \"$d/pid\")\" 2>/dev/null; true", 20)
        tail = ""
    _finish(conn, j, None, tail + "\n[hyperactive: cancelled]", "cancelled")
    conn.execute("UPDATE jobs SET reported_at=? WHERE id=?", (store.iso(store.now()), j["id"]))  # nothing to report
    conn.commit()
    return job(conn, job_id)


def log_tail(conn, job_id: int, runner=None, nbytes: int = TAIL_BYTES) -> str:
    j = job(conn, job_id)
    nbytes = max(200, min(64_000, int(nbytes)))
    if j["device"] is None:
        log = Path(j["dir"]) / "log"
        if not log.exists():
            return ""
        with open(log, "rb") as f:
            f.seek(max(0, log.stat().st_size - nbytes))
            return f.read().decode("utf-8", "replace")
    d = hands.device(conn, j["device"])
    rel = j["dir"][2:] if j["dir"].startswith("~/") else j["dir"]
    r = hands.run_op(runner, d, f"tail -c {nbytes} \"$HOME\"/{shlex.quote(rel)}/log 2>/dev/null; true", 20)
    return r.out.decode("utf-8", "replace")


def unreported(conn) -> list[dict]:
    return [job(conn, r["id"]) for r in conn.execute(
        "SELECT id FROM jobs WHERE status NOT IN ('running') AND reported_at IS NULL ORDER BY ended_at")]


def mark_reported(conn, ids) -> None:
    for i in ids:
        conn.execute("UPDATE jobs SET reported_at=? WHERE id=?", (store.iso(store.now()), i))
    conn.commit()
