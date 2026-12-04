"""Layered memory: small facts about the user that fade unless they stay useful.

A memory is one short claim with a kind and an importance (1-10). Its strength fades with disuse,
at a pace set by its importance: an unused importance-2 detail halves in about 6 days, an
importance-9 one in about 3 months. Three things hold it up:
  - recalling it (each recall resets the clock and adds a little weight),
  - a link to a goal that is still active (the fact is in use for as long as the goal is),
  - pinning (a pinned memory never fades and is always in context).
Weak memories are archived by the daily maintenance pass: out of recall and context, never
deleted. Revising one writes a new version and archives the old one as its history. Forgetting
archives it with a reason.

Stdlib only, like store.py: the cron scripts import it without Hermes.
"""

from __future__ import annotations

import math
import re
from datetime import datetime

try:
    from . import store
except ImportError:  # loaded as a top-level module by the cron shim
    import store  # type: ignore[no-redef]

KINDS = ("fact", "preference", "habit", "context", "lesson")
ARCHIVE_BELOW = 0.04


def half_life_days(importance: int) -> float:
    """1 -> ~4 days, 5 -> ~17 days, 10 -> ~96 days."""
    return 3.0 * 2 ** (max(1, min(10, importance)) / 2)


def _alive(conn, memory_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM memory_links l JOIN goals g ON g.id=l.entity_id "
        "WHERE l.memory_id=? AND l.entity='goal' AND g.status='active' LIMIT 1", (memory_id,)).fetchone() is not None


def strength(row, at: datetime, alive: bool) -> float:
    """importance/10, halved for every half-life of disuse, raised a little by every recall.
    Pinned memories never fade (inf); one linked to an active goal doesn't decay while it lives."""
    if row["pinned"]:
        return math.inf
    used = store.parse_iso(row["last_used_at"] or row["created_at"])
    days = max(0.0, (at - used).total_seconds() / 86400)
    decay = 1.0 if alive else 0.5 ** (days / half_life_days(row["importance"]))
    return (row["importance"] / 10) * decay * (1 + 0.25 * math.log1p(row["use_count"] or 0))


def _links(conn, memory_id: int) -> list[str]:
    out = []
    for r in conn.execute("SELECT entity, entity_id FROM memory_links WHERE memory_id=? ORDER BY entity, entity_id",
                          (memory_id,)):
        if r["entity"] == "goal":
            g = store.get_goal(conn, r["entity_id"])
            out.append(f"goal #{r['entity_id']} {g['title']}" if g else f"goal #{r['entity_id']}")
        else:
            p = conn.execute("SELECT name FROM people WHERE id=?", (r["entity_id"],)).fetchone()
            out.append(f"person {p['name']}" if p else f"person #{r['entity_id']}")
    return out


def view(conn, row, at: datetime | None = None) -> dict:
    at = at or store.now()
    s = strength(row, at, _alive(conn, row["id"]))
    return {"id": row["id"], "text": row["text"], "kind": row["kind"], "importance": row["importance"],
            "pinned": bool(row["pinned"]), "strength": "pinned" if math.isinf(s) else round(s, 3),
            "links": _links(conn, row["id"]), "archived": row["archive_reason"] if row["archived_at"] else None}


def get(conn, memory_id: int):
    row = conn.execute("SELECT * FROM memories WHERE id=?", (int(memory_id),)).fetchone()
    if row is None:
        raise store.StoreError(f"no memory #{memory_id}")
    return row


def _link(conn, memory_id: int, goal_ids=None, people=None) -> None:
    for gid in goal_ids or []:
        if store.get_goal(conn, int(gid)) is None:
            raise store.StoreError(f"no goal #{gid}")
        conn.execute("INSERT OR IGNORE INTO memory_links VALUES (?,?,?)", (memory_id, "goal", int(gid)))
    for name in people or []:
        conn.execute("INSERT OR IGNORE INTO memory_links VALUES (?,?,?)",
                     (memory_id, "person", store.person_id(conn, name)))


def _check(kind: str, importance) -> int:
    if kind not in KINDS:
        raise store.StoreError(f"kind must be one of {', '.join(KINDS)}")
    try:
        imp = int(importance)
    except (TypeError, ValueError):
        raise store.StoreError("importance must be a number from 1 to 10") from None
    if not 1 <= imp <= 10:
        raise store.StoreError("importance must be from 1 to 10")
    return imp


def remember(conn, text: str, kind: str = "fact", importance=5, *, goal_ids=None, people=None,
             pinned: bool = False, source: str = "") -> dict:
    text = (text or "").strip()
    if not text:
        raise store.StoreError("nothing to remember")
    imp = _check(kind or "fact", importance)
    same = conn.execute("SELECT * FROM memories WHERE archived_at IS NULL AND lower(text)=lower(?)", (text,)).fetchone()
    if same:  # saying it again is a recall, not a duplicate
        touch(conn, [same["id"]])
        _link(conn, same["id"], goal_ids, people)
        conn.commit()
        return {**view(conn, get(conn, same["id"])), "existing": True}
    t = store.iso(store.now())
    cur = conn.execute("INSERT INTO memories (text, tags, created_at, kind, importance, pinned, last_used_at) "
                       "VALUES (?,?,?,?,?,?,?)", (text, source or "", t, kind or "fact", imp, int(bool(pinned)), t))
    _link(conn, cur.lastrowid, goal_ids, people)
    store.log(conn, "memory.add", None, text[:200], f"memory:{cur.lastrowid}")
    conn.commit()
    return view(conn, get(conn, cur.lastrowid))


def touch(conn, ids) -> None:
    t = store.iso(store.now())
    for i in ids:
        conn.execute("UPDATE memories SET last_used_at=?, use_count=use_count+1 WHERE id=?", (t, i))


_WORD = re.compile(r"[\w']+", re.UNICODE)


def recall(conn, query: str = "", *, kind: str | None = None, limit: int = 8, reinforce: bool = True,
           include_archived: bool = False, at: datetime | None = None) -> list[dict]:
    """Search live memories. Ranked by how many query words match, scaled by strength; an empty
    query returns the strongest. Recalled memories are reinforced."""
    at = at or store.now()
    sql = "SELECT * FROM memories WHERE 1=1" + ("" if include_archived else " AND archived_at IS NULL")
    args: list = []
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    words = [w.lower() for w in _WORD.findall(query or "") if len(w) > 1]
    scored = []
    for row in conn.execute(sql, args):
        s = strength(row, at, _alive(conn, row["id"]))
        if words:
            hay = (row["text"] + " " + " ".join(_links(conn, row["id"]))).lower()
            hits = sum(1 for w in words if w in hay)
            if not hits:
                continue
            score = hits / len(words) * (0.5 + min(s, 3))
        else:
            score = min(s, 3) + row["importance"] / 100
        scored.append((score, row))
    scored.sort(key=lambda x: (-x[0], -x[1]["id"]))
    rows = [r for _, r in scored[:max(1, int(limit))]]
    if reinforce and rows:
        touch(conn, [r["id"] for r in rows if not r["archived_at"]])
        conn.commit()
    return [view(conn, get(conn, r["id"]), at) for r in rows]


def revise(conn, memory_id: int, text: str, *, importance=None, kind: str | None = None) -> dict:
    """A new version replaces the old one; the old one is archived as 'superseded' and kept."""
    old = get(conn, memory_id)
    if old["archived_at"]:
        raise store.StoreError(f"memory #{memory_id} is archived ({old['archive_reason']}); remember it anew")
    text = (text or "").strip()
    if not text:
        raise store.StoreError("a revision needs the new text")
    imp = _check(kind or old["kind"], old["importance"] if importance in (None, "") else importance)
    t = store.iso(store.now())
    cur = conn.execute("INSERT INTO memories (text, tags, created_at, kind, importance, pinned, last_used_at, "
                       "use_count, revises) VALUES (?,?,?,?,?,?,?,?,?)",
                       (text, old["tags"], t, kind or old["kind"], imp, old["pinned"], t, old["use_count"], old["id"]))
    conn.execute("INSERT OR IGNORE INTO memory_links SELECT ?, entity, entity_id FROM memory_links WHERE memory_id=?",
                 (cur.lastrowid, old["id"]))
    conn.execute("UPDATE memories SET archived_at=?, archive_reason='superseded', superseded_by=? WHERE id=?",
                 (t, cur.lastrowid, old["id"]))
    store.log(conn, "memory.revise", None, f"#{old['id']} -> #{cur.lastrowid}: {text[:160]}", f"memory:{cur.lastrowid}")
    conn.commit()
    return {**view(conn, get(conn, cur.lastrowid)), "replaces": old["id"]}


def history(conn, memory_id: int) -> list[dict]:
    """Every version, oldest first."""
    row = get(conn, memory_id)
    while row["revises"]:
        row = get(conn, row["revises"])
    out = []
    while row is not None:
        out.append({"id": row["id"], "text": row["text"], "at": row["created_at"],
                    "archived": row["archive_reason"] if row["archived_at"] else None})
        row = get(conn, row["superseded_by"]) if row["superseded_by"] else None
    return out


def forget(conn, memory_id: int, reason: str) -> dict:
    row = get(conn, memory_id)
    if not (reason or "").strip():
        raise store.StoreError("say why it should be forgotten (e.g. 'no longer true', 'asked to')")
    if row["archived_at"]:
        return {"id": row["id"], "archived": row["archive_reason"]}
    conn.execute("UPDATE memories SET archived_at=?, archive_reason=?, pinned=0 WHERE id=?",
                 (store.iso(store.now()), reason.strip(), row["id"]))
    store.log(conn, "memory.forget", None, f"#{row['id']}: {reason.strip()}", f"memory:{row['id']}")
    conn.commit()
    return {"id": row["id"], "archived": reason.strip()}


def pin(conn, memory_id: int, pinned: bool = True) -> dict:
    row = get(conn, memory_id)
    if row["archived_at"]:
        raise store.StoreError(f"memory #{memory_id} is archived ({row['archive_reason']})")
    conn.execute("UPDATE memories SET pinned=?, last_used_at=? WHERE id=?",
                 (int(bool(pinned)), store.iso(store.now()), row["id"]))
    conn.commit()
    return view(conn, get(conn, row["id"]))


def strongest(conn, limit: int = 12, at: datetime | None = None) -> list[dict]:
    """The context set: pinned first, then by strength. Doesn't reinforce (being shown isn't being used)."""
    return recall(conn, "", limit=limit, reinforce=False, at=at)


def maintain(conn, at: datetime | None = None) -> int:
    """Archive every unpinned memory that faded below the line. Returns how many."""
    at = at or store.now()
    n = 0
    for row in conn.execute("SELECT * FROM memories WHERE archived_at IS NULL AND pinned=0").fetchall():
        if strength(row, at, _alive(conn, row["id"])) < ARCHIVE_BELOW:
            conn.execute("UPDATE memories SET archived_at=?, archive_reason='faded' WHERE id=?",
                         (store.iso(at), row["id"]))
            n += 1
    if n:
        store.log(conn, "memory.fade", None, f"{n} faded", "", at=at)
    conn.commit()
    return n


def context_lines(conn, limit: int = 12, max_chars: int = 1200) -> list[str]:
    lines, used = [], 0
    for m in strongest(conn, limit):
        line = f"- {'(pinned) ' if m['pinned'] else ''}{m['text']} [#{m['id']}]"
        if used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line)
    return lines
