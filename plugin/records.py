"""People, notes, tasks and a light calendar. Stdlib only (the cron scripts import it).

People carry how often the user wants to be in touch and a birthday, so the brief can say who is
overdue and whose birthday is coming. Tasks are owned by the user or by the assistant: the
assistant's own due tasks wake it (see pulse.wake). Calendar entries are the user's own plans,
not a sync with any calendar service; each gets one reminder before it starts.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

try:
    from . import store
except ImportError:  # loaded as a top-level module by the cron shim
    import store  # type: ignore[no-redef]

TASK_STATUSES = ("open", "waiting", "done", "dropped")
TASK_PRIORITIES = ("high", "normal", "low")
OWNERS = ("user", "assistant")


# --- people --------------------------------------------------------------------------------

def _birthday(text: str | None) -> str | None:
    """'1990-04-12', '04-12', 'Apr 12', '12 April' -> 'YYYY-MM-DD' or '--MM-DD' (year unknown)."""
    if not text:
        return None
    t = text.strip()
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", t)
    if m:
        y, mo, d = map(int, m.groups())
        date(y, mo, d)
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m = re.fullmatch(r"-{0,2}(\d{1,2})-(\d{1,2})", t)
    if m:
        mo, d = map(int, m.groups())
        date(2000, mo, d)
        return f"--{mo:02d}-{d:02d}"
    for fmt in ("%b %d", "%B %d", "%d %b", "%d %B"):
        try:
            dt = datetime.strptime(f"2000 {t}", "%Y " + fmt)  # a leap year, so Feb 29 parses
            return f"--{dt.month:02d}-{dt.day:02d}"
        except ValueError:
            continue
    raise store.StoreError(f"can't read birthday {text!r} (try 1990-04-12 or 04-12)")


def next_birthday(bday: str, today: date) -> date:
    mo, d = int(bday[-5:-3]), int(bday[-2:])
    for year in (today.year, today.year + 1):
        try:
            when = date(year, mo, d)
        except ValueError:  # Feb 29 in a common year
            when = date(year, 3, 1)
        if when >= today:
            return when
    return when


def upsert_person(conn, name: str, *, relation: str | None = None, notes: str | None = None,
                  birthday: str | None = None, contact_every_days=None, contacted: bool = False) -> dict:
    pid = store.person_id(conn, name)
    if relation is not None:
        conn.execute("UPDATE people SET relation=? WHERE id=?", (relation.strip(), pid))
    if notes:
        old = conn.execute("SELECT notes FROM people WHERE id=?", (pid,)).fetchone()["notes"] or ""
        conn.execute("UPDATE people SET notes=? WHERE id=?", ((old + "\n" if old else "") + notes.strip(), pid))
    if birthday is not None:
        conn.execute("UPDATE people SET birthday=? WHERE id=?", (_birthday(birthday), pid))
    if contact_every_days not in (None, ""):
        n = int(contact_every_days)
        conn.execute("UPDATE people SET contact_every_days=? WHERE id=?", (n if n > 0 else None, pid))
    if contacted:
        conn.execute("UPDATE people SET last_contact_at=?, nudged_at=NULL WHERE id=?", (store.iso(store.now()), pid))
        store.log(conn, "person.contact", None, name, f"person:{pid}")
    conn.commit()
    return person(conn, pid)


def person(conn, pid_or_name) -> dict:
    col = "id" if isinstance(pid_or_name, int) else "name"
    row = conn.execute(f"SELECT * FROM people WHERE {col}=?", (pid_or_name,)).fetchone()
    if row is None:
        raise store.StoreError(f"no person {pid_or_name!r}")
    out = dict(row)
    out["last_contact_local"] = store.local_time(row["last_contact_at"]) if row["last_contact_at"] else None
    out["open_commitments"] = [store.commitment_text(c) for c in store.commitments(conn) if c["person_id"] == row["id"]]
    return out


def people(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM people ORDER BY name")]


def overdue_contacts(conn, at: datetime) -> list[dict]:
    """People the user wants to hear from every N days, not contacted for longer than that."""
    out = []
    for p in conn.execute("SELECT * FROM people WHERE contact_every_days IS NOT NULL"):
        last = store.parse_iso(p["last_contact_at"]) if p["last_contact_at"] else None
        if last is None or at - last >= timedelta(days=p["contact_every_days"]):
            out.append({**dict(p), "days_since": (at - last).days if last else None})
    return sorted(out, key=lambda p: -(p["days_since"] if p["days_since"] is not None else 10**6))


def upcoming_birthdays(conn, at: datetime, within_days: int = 7) -> list[dict]:
    today = store.local(at).date()
    out = []
    for p in conn.execute("SELECT * FROM people WHERE birthday IS NOT NULL"):
        when = next_birthday(p["birthday"], today)
        if (when - today).days <= within_days:
            age = when.year - int(p["birthday"][:4]) if not p["birthday"].startswith("--") else None
            out.append({"name": p["name"], "date": when.isoformat(), "in_days": (when - today).days, "turns": age})
    return sorted(out, key=lambda b: b["in_days"])


# --- notes ---------------------------------------------------------------------------------

def add_note(conn, title: str, body: str = "", tags: str = "", goal_id=None) -> dict:
    if not (title or "").strip():
        raise store.StoreError("a note needs a title")
    gid = store.resolve_goal(conn, goal_id) if goal_id else None
    t = store.iso(store.now())
    cur = conn.execute("INSERT INTO notes (title, body, tags, goal_id, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                       (title.strip(), body or "", _tags(tags), gid, t, t))
    conn.commit()
    return note(conn, cur.lastrowid)


def _tags(tags) -> str:
    if isinstance(tags, (list, tuple)):
        tags = ",".join(tags)
    return ",".join(t.strip().lower() for t in (tags or "").split(",") if t.strip())


def note(conn, note_id: int) -> dict:
    row = conn.execute("SELECT * FROM notes WHERE id=?", (int(note_id),)).fetchone()
    if row is None:
        raise store.StoreError(f"no note #{note_id}")
    return dict(row)


def update_note(conn, note_id: int, *, title=None, body=None, append=None, tags=None, archive=False) -> dict:
    n = note(conn, note_id)
    t = store.iso(store.now())
    conn.execute("UPDATE notes SET title=?, body=?, tags=?, updated_at=?, archived_at=? WHERE id=?",
                 ((title or n["title"]).strip(),
                  (body if body is not None else n["body"]) + (("\n" if n["body"] else "") + append if append else ""),
                  _tags(tags) if tags is not None else n["tags"], t, t if archive else n["archived_at"], n["id"]))
    conn.commit()
    return note(conn, note_id)


def search_notes(conn, query: str = "", tag: str = "", limit: int = 10) -> list[dict]:
    words = [w.lower() for w in re.findall(r"[\w']+", query or "") if len(w) > 1]
    out = []
    for r in conn.execute("SELECT * FROM notes WHERE archived_at IS NULL ORDER BY updated_at DESC"):
        if tag and tag.strip().lower() not in r["tags"].split(","):
            continue
        hay = f"{r['title']} {r['body']} {r['tags']}".lower()
        hits = sum(1 for w in words if w in hay)
        if words and not hits:
            continue
        out.append((hits, r))
    out.sort(key=lambda x: -x[0])
    return [{"id": r["id"], "title": r["title"], "tags": r["tags"], "updated": store.local_time(r["updated_at"]),
             "snippet": r["body"][:160]} for _, r in out[:limit]]


# --- tasks ---------------------------------------------------------------------------------

def add_task(conn, title: str, *, goal_id=None, due=None, priority: str = "normal", owner: str = "user",
             notes: str = "") -> dict:
    if not (title or "").strip():
        raise store.StoreError("a task needs a title")
    if priority not in TASK_PRIORITIES:
        raise store.StoreError(f"priority must be {', '.join(TASK_PRIORITIES)}")
    if owner not in OWNERS:
        raise store.StoreError("owner must be user or assistant")
    gid = store.resolve_goal(conn, goal_id)
    due_at = store.iso(store.parse_when(due)) if due else None
    cur = conn.execute("INSERT INTO tasks (goal_id, title, due_at, created_at, priority, owner, notes) "
                       "VALUES (?,?,?,?,?,?,?)", (gid, title.strip(), due_at, store.iso(store.now()), priority,
                                                  owner, notes or ""))
    store.log(conn, "task.add", gid, title.strip(), f"task:{cur.lastrowid}")
    store.touch(conn, gid)
    conn.commit()
    return task(conn, cur.lastrowid)


def task(conn, task_id: int) -> dict:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (int(task_id),)).fetchone()
    if row is None:
        raise store.StoreError(f"no task #{task_id}")
    out = dict(row)
    out["due_local"] = store.local_time(row["due_at"]) if row["due_at"] else None
    return out


def update_task(conn, task_id: int, *, status=None, due=None, priority=None, title=None, owner=None,
                notes=None) -> dict:
    t = task(conn, task_id)
    if status and status not in TASK_STATUSES:
        raise store.StoreError(f"status must be {', '.join(TASK_STATUSES)}")
    if priority and priority not in TASK_PRIORITIES:
        raise store.StoreError(f"priority must be {', '.join(TASK_PRIORITIES)}")
    if owner and owner not in OWNERS:
        raise store.StoreError("owner must be user or assistant")
    due_at = store.iso(store.parse_when(due)) if due else t["due_at"]
    new_status = status or t["status"]
    conn.execute("UPDATE tasks SET status=?, due_at=?, priority=?, title=?, owner=?, notes=?, done_at=?, "
                 "notified_at=?, woke_at=? WHERE id=?",
                 (new_status, due_at, priority or t["priority"], (title or t["title"]).strip(), owner or t["owner"],
                  t["notes"] + ("\n" if t["notes"] and notes else "") + (notes or ""),
                  store.iso(store.now()) if new_status in ("done", "dropped") else None,
                  None if due else t["notified_at"], None if due else t["woke_at"], t["id"]))
    if status:
        store.log(conn, f"task.{status}", t["goal_id"], t["title"], f"task:{t['id']}")
    store.touch(conn, t["goal_id"])
    conn.commit()
    return task(conn, task_id)


def tasks(conn, *, owner: str | None = None, status: tuple = ("open", "waiting"), limit: int = 30) -> list[dict]:
    sql = f"SELECT * FROM tasks WHERE status IN ({','.join('?' * len(status))})"
    args = list(status)
    if owner:
        sql += " AND owner=?"
        args.append(owner)
    sql += (" ORDER BY due_at IS NULL, due_at, CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, id"
            " LIMIT ?")
    return [task(conn, r["id"]) for r in conn.execute(sql, [*args, limit])]


def task_line(t: dict) -> str:
    bits = [f"task {t['id']}: {t['title']}"]
    if t["due_at"]:
        bits.append(f"due {store.local_time(t['due_at'])}")
    if t["priority"] != "normal":
        bits.append(t["priority"])
    if t["owner"] == "assistant":
        bits.append("yours (assistant)")
    if t["status"] == "waiting":
        bits.append("waiting")
    return ", ".join(bits)


# --- calendar ------------------------------------------------------------------------------

def add_event(conn, title: str, starts: str, *, ends: str | None = None, minutes: int | None = None,
              location: str = "", notes: str = "", goal_id=None, remind_min: int = 30) -> dict:
    if not (title or "").strip():
        raise store.StoreError("an event needs a title")
    start = store.parse_when(starts)
    end = store.parse_when(ends) if ends else (start + timedelta(minutes=int(minutes)) if minutes else None)
    if end and end < start:
        raise store.StoreError("an event can't end before it starts")
    gid = store.resolve_goal(conn, goal_id) if goal_id else None
    cur = conn.execute("INSERT INTO calendar (title, starts_at, ends_at, location, notes, goal_id, remind_min, "
                       "created_at) VALUES (?,?,?,?,?,?,?,?)",
                       (title.strip(), store.iso(start), store.iso(end) if end else None, location or "", notes or "",
                        gid, max(0, int(remind_min)), store.iso(store.now())))
    store.log(conn, "event.add", gid, title.strip(), f"event:{cur.lastrowid}")
    conn.commit()
    return event(conn, cur.lastrowid)


def event(conn, event_id: int) -> dict:
    row = conn.execute("SELECT * FROM calendar WHERE id=?", (int(event_id),)).fetchone()
    if row is None:
        raise store.StoreError(f"no event #{event_id}")
    out = dict(row)
    out["starts_local"] = store.local_time(row["starts_at"])
    return out


def cancel_event(conn, event_id: int) -> dict:
    e = event(conn, event_id)
    conn.execute("UPDATE calendar SET status='cancelled' WHERE id=?", (e["id"],))
    conn.commit()
    return event(conn, event_id)


def events_between(conn, start: datetime, end: datetime) -> list[dict]:
    return [event(conn, r["id"]) for r in conn.execute(
        "SELECT id FROM calendar WHERE status='planned' AND starts_at>=? AND starts_at<? ORDER BY starts_at",
        (store.iso(start), store.iso(end)))]


def event_line(e: dict, at: datetime | None = None) -> str:
    when = store.local_time(e["starts_at"], at=at)
    if e["ends_at"]:
        when += "-" + store.local(store.parse_iso(e["ends_at"])).strftime("%H:%M")
    return f"{when} {e['title']}" + (f" @ {e['location']}" if e["location"] else "")
