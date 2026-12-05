"""Hermes-free tests for v2's memory, people, notes, tasks, calendar, priorities, the wake job and
local background jobs: python -m pytest tests/test_life.py"""

import re
import sys
import time as _time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))

import jobs  # noqa: E402
import memory  # noqa: E402
import pulse  # noqa: E402
import records  # noqa: E402
import store  # noqa: E402

D = timedelta(days=1)


@pytest.fixture
def db(tmp_path):
    store.set_timezone("")
    conn = store.connect(tmp_path / "hyperactive.db")
    yield conn
    conn.close()


def later(minutes):
    return store.now() + timedelta(minutes=minutes)


# --- memory --------------------------------------------------------------------------------

def test_remember_recall_reinforces_and_dedupes(db):
    m = memory.remember(db, "Prefers calls after 4pm", "preference", 6)
    assert m["strength"] == pytest.approx(0.6)
    again = memory.remember(db, "prefers calls after 4pm")
    assert again["existing"] and again["id"] == m["id"]
    memory.remember(db, "Has a dog called Miso", "fact", 3)
    found = memory.recall(db, "calls")
    assert [f["id"] for f in found] == [m["id"]]
    row = memory.get(db, m["id"])
    assert row["use_count"] == 2  # said again + recalled
    assert memory.recall(db, "nothing like this") == []


def test_strength_decays_unless_used_linked_or_pinned(db):
    t0 = store.now()
    low = memory.remember(db, "Likes oat milk", "preference", 2)
    high = memory.remember(db, "Co-founder of a two-person startup", "context", 9)
    goal = store.add_goal(db, "Ship the beta", "quarter")
    linked = memory.remember(db, "Beta users are mostly designers", "context", 2, goal_ids=[goal])
    pinned = memory.remember(db, "Never schedule anything on Sundays", "preference", 2, pinned=True)
    month = t0 + 30 * D
    by_id = {m["id"]: m for m in memory.recall(db, "", limit=20, reinforce=False, at=month)}
    assert by_id[low["id"]]["strength"] < 0.01 < by_id[high["id"]]["strength"]
    assert by_id[linked["id"]]["strength"] == pytest.approx(0.2)  # alive goal: no decay
    assert by_id[pinned["id"]]["strength"] == "pinned"
    assert memory.maintain(db, month) == 1  # only the unused, unlinked trivia fades
    assert memory.get(db, low["id"])["archive_reason"] == "faded"
    store.set_goal_status(db, goal, "done")  # the goal is over: the linked memory starts fading
    assert memory.maintain(db, month + 200 * D) == 1
    assert memory.get(db, linked["id"])["archive_reason"] == "faded"
    assert memory.get(db, high["id"])["archived_at"] is None  # importance 9 fades slowly
    assert memory.get(db, pinned["id"])["archived_at"] is None


def test_revise_keeps_history_and_forget_archives(db):
    m = memory.remember(db, "Lives in Lisbon", "context", 7, people=["Ana"])
    new = memory.revise(db, m["id"], "Lives in Berlin since November")
    assert new["replaces"] == m["id"] and new["links"] == ["person Ana"] and new["importance"] == 7
    assert [h["text"] for h in memory.history(db, m["id"])] == ["Lives in Lisbon", "Lives in Berlin since November"]
    assert memory.recall(db, "lives") and memory.recall(db, "lisbon") == []
    with pytest.raises(store.StoreError):
        memory.revise(db, m["id"], "again")  # the old version is history now
    with pytest.raises(store.StoreError):
        memory.forget(db, new["id"], "")
    memory.forget(db, new["id"], "asked to")
    assert memory.recall(db, "berlin") == [] and memory.recall(db, "berlin", include_archived=True)


def test_context_lines_pinned_first_and_bounded(db):
    for i in range(30):
        memory.remember(db, f"Fact number {i} " + "x" * 60, "fact", 3)
    p = memory.remember(db, "Allergic to peanuts", "fact", 4)
    memory.pin(db, p["id"])
    lines = memory.context_lines(db)
    assert lines[0].startswith("- (pinned) Allergic to peanuts")
    assert sum(len(x) for x in lines) <= 1200 and len(lines) <= 12


# --- people, notes, tasks, calendar --------------------------------------------------------

def test_people_birthdays_and_overdue_contacts(db):
    at = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
    records.upsert_person(db, "Ana", relation="sister", birthday="1994-12-06", contact_every_days=7)
    records.upsert_person(db, "Ben", birthday="Dec 25")
    records.upsert_person(db, "Cy", contact_every_days=30, contacted=True)
    assert records.person(db, "ana")["birthday"] == "1994-12-06"
    assert records.person(db, "Ben")["birthday"] == "--12-25"
    bdays = records.upcoming_birthdays(db, at)
    assert bdays == [{"name": "Ana", "date": "2026-12-06", "in_days": 2, "turns": 32}]
    assert [p["name"] for p in records.overdue_contacts(db, at)] == ["Ana"]  # never contacted; Cy just was
    with pytest.raises(store.StoreError):
        records.upsert_person(db, "Dee", birthday="someday")
    records.upsert_person(db, "Ana", notes="Moving in March")
    records.upsert_person(db, "Ana", notes="Likes jazz")
    assert records.person(db, "Ana")["notes"] == "Moving in March\nLikes jazz"
    lines = pulse._people_lines(db, at)
    assert lines[0] == "- Ana's birthday is in 2 days (2026-12-06), turning 32"


def test_notes_add_search_update(db):
    n = records.add_note(db, "Pricing ideas", "Tiered plans; annual discount", "Pricing, Ideas")
    records.add_note(db, "Trip list", "passport, charger", "travel")
    assert [x["id"] for x in records.search_notes(db, "annual discount")] == [n["id"]]
    assert [x["title"] for x in records.search_notes(db, tag="travel")] == ["Trip list"]
    records.update_note(db, n["id"], append="Student plan?")
    assert records.note(db, n["id"])["body"].endswith("\nStudent plan?")
    records.update_note(db, n["id"], archive=True)
    assert records.search_notes(db, "pricing") == []


def test_tasks_reminders_for_the_user(tmp_path, db):
    g = store.add_goal(db, "Ship the beta", "week")
    t = records.add_task(db, "Write release notes", goal_id=g, due="in 1m", priority="high")
    mine = records.add_task(db, "Draft the changelog", goal_id=g, due="in 1m", owner="assistant")
    assert records.task_line(t).startswith("task 1: Write release notes, due ")
    out = pulse.run(tmp_path, at=later(2))
    assert "Write release notes. Done?" in out and "Draft the changelog" not in out  # assistant's own: wake
    assert pulse.run(tmp_path, at=later(3)) == ""  # once
    records.update_task(db, t["id"], status="done")
    assert [x["id"] for x in records.tasks(db)] == [mine["id"]]
    with pytest.raises(store.StoreError):
        records.add_task(db, "x", owner="robot")


def test_calendar_reminds_once_before(tmp_path, db):
    e = records.add_event(db, "Dentist", "in 45m", minutes=30, location="Main St", remind_min=30)
    assert pulse.run(tmp_path, at=later(5)) == ""
    out = pulse.run(tmp_path, at=later(16))
    assert re.match(r"In 2\d min: \d\d:\d\d-\d\d:\d\d Dentist @ Main St", out)
    assert pulse.run(tmp_path, at=later(20)) == ""
    records.cancel_event(db, records.add_event(db, "Gym", "in 40m")["id"])
    assert pulse.run(tmp_path, at=later(30)) == ""
    assert records.events_between(db, later(0), later(120)) == [records.event(db, e["id"])]
    with pytest.raises(store.StoreError):
        records.add_event(db, "Backwards", "in 2h", ends="in 1h")


# --- attention: urgent, normal, fyi --------------------------------------------------------

def test_urgent_goes_out_in_quiet_hours_and_past_the_cap(tmp_path, db):
    (tmp_path / "pulse.json").write_text('{"quiet_hours": "00:00-23:59"}')
    store.add_followup(db, None, "Flight boards in 40 min", "in 1m", priority="urgent")
    store.add_followup(db, None, "Normal thing", "in 1m")
    out = pulse.run(tmp_path, at=later(2))
    assert out.startswith("Urgent: Flight boards in 40 min") and "Normal thing" not in out
    (tmp_path / "pulse.json").write_text('{"max_messages_per_day": 1}')
    store.add_followup(db, None, "Second urgent", "in 1m", priority="urgent")
    out = pulse.run(tmp_path, at=later(3))
    assert "Second urgent" in out and "Normal thing" not in out  # cap reached: only urgent
    with pytest.raises(store.StoreError):
        store.add_followup(db, None, "x", "in 1m", priority="loud")


def test_fyi_rides_along_in_the_brief_then_falls_back(tmp_path, db):
    store.add_goal(db, "Read more", "week")
    store.add_followup(db, None, "The library renewed your book", "in 1m", priority="fyi")
    assert pulse.run(tmp_path, at=later(2)) == ""  # no ping of its own
    out = pulse.brief(tmp_path, at=later(3))
    assert "FYI (no message of their own):\n- The library renewed your book" in out
    assert store.pending_followups(db) == []
    store.add_followup(db, None, "Nobody read this brief", "in 1m", priority="fyi")
    assert "Nobody read this brief" in pulse.run(tmp_path, at=later(2) + timedelta(hours=25))


# --- the wake job: jobs, own tasks, reviews ------------------------------------------------

def test_wake_is_empty_when_idle_and_held_in_quiet_hours(tmp_path, db):
    (tmp_path / "pulse.json").write_text('{"review_at": ""}')
    assert pulse.wake(tmp_path) == ""
    records.add_task(db, "Summarize the week's email", due="in 1m", owner="assistant")
    (tmp_path / "pulse.json").write_text('{"review_at": "", "quiet_hours": "00:00-23:59"}')
    assert pulse.wake(tmp_path, at=later(2)) == ""
    (tmp_path / "pulse.json").write_text('{"review_at": ""}')
    out = pulse.wake(tmp_path, at=later(2))
    assert "Mode: tasks." in out and "Summarize the week's email" in out and "hyperactive:wake" in out
    assert pulse.wake(tmp_path, at=later(3)) == ""  # woken once per task


def test_evening_review_once_and_weekly_on_its_day(tmp_path, db):
    store.set_timezone("UTC")
    (tmp_path / "pulse.json").write_text('{"review_at": "21:00", "weekly_review_day": "sun", "timezone": "UTC"}')
    q = store.add_goal(db, "Launch publicly", "quarter")
    g = store.add_goal(db, "Ship the beta", "week", parent_id=q)
    t = records.add_task(db, "Write release notes", goal_id=g)
    records.update_task(db, t["id"], status="done")
    thu = datetime(2026, 12, 3, 21, 5, tzinfo=timezone.utc)  # a Thursday
    assert pulse.wake(tmp_path, at=thu - timedelta(minutes=10)) == ""  # before review time
    out = pulse.wake(tmp_path, at=thu)
    assert "Mode: evening review." in out and "Evening review for Thursday" in out
    assert pulse.wake(tmp_path, at=thu + timedelta(minutes=30)) == ""  # once a day
    assert pulse.wake(tmp_path, at=thu + timedelta(hours=27)) == ""  # Friday 00:05: past the 3h window
    sun = datetime(2026, 12, 6, 21, 1, tzinfo=timezone.utc)
    out = pulse.wake(tmp_path, at=sun)
    assert "Mode: weekly review." in out and "Year and quarter goals" in out


def test_local_job_runs_detached_and_is_reported(tmp_path, db):
    j = jobs.start(db, tmp_path, "echo building; sleep 0.3; echo built; exit 3", title="build")
    assert j["status"] == "running" and Path(j["dir"]).is_dir()
    deadline = _time.time() + 10
    while not jobs.poll(db) and _time.time() < deadline:
        _time.sleep(0.2)
    done = jobs.job(db, j["id"])
    assert done["status"] == "failed" and done["exit_code"] == 3 and "built" in done["tail"]
    out = pulse.wake(tmp_path)
    assert "Mode: jobs." in out and 'job 1 "build" on this machine: failed, exit 3' in out and "    built" in out
    assert pulse.wake(tmp_path) == ""  # reported once


def test_local_job_gets_a_minimal_environment(tmp_path, db, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-should-not-leak")
    monkeypatch.setenv("HA_TEST_SECRET", "nope")
    j = jobs.start(db, tmp_path, 'echo "key=${OPENAI_API_KEY:-unset} other=${HA_TEST_SECRET:-unset} '
                                 'path=${PATH:+set}"; env', title="env")
    deadline = _time.time() + 10
    while not jobs.poll(db) and _time.time() < deadline:
        _time.sleep(0.2)
    done = jobs.job(db, j["id"])
    assert done["status"] == "done", done["tail"]
    assert "key=unset other=unset path=set" in done["tail"]
    assert "sk-fake-should-not-leak" not in done["tail"] and "HA_TEST_SECRET" not in done["tail"]
    assert set(jobs.job_env()) <= set(jobs.JOB_ENV_KEYS) and "PATH" in jobs.job_env()


def test_local_job_timeout_and_cancel(tmp_path, db):
    j = jobs.start(db, tmp_path, "sleep 30", timeout_s=1)
    deadline = _time.time() + 15
    while not jobs.poll(db) and _time.time() < deadline:
        _time.sleep(0.3)
    t = jobs.job(db, j["id"])
    assert t["status"] == "timeout" and t["exit_code"] == 124 and "stopped after 1s" in t["tail"]
    k = jobs.start(db, tmp_path, "sleep 60", title="long")
    _time.sleep(0.3)
    c = jobs.cancel(db, k["id"])
    assert c["status"] == "cancelled" and jobs.unreported(db)[-1]["id"] != k["id"]
    with pytest.raises(store.StoreError):
        jobs.start(db, tmp_path, "  ")


def test_schema_upgrades_a_v2_database(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript("""
CREATE TABLE goals (id INTEGER PRIMARY KEY, parent_id INTEGER, horizon TEXT NOT NULL, title TEXT NOT NULL,
  why TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL, last_moved_at TEXT NOT NULL,
  nudged_at TEXT);
CREATE TABLE tasks (id INTEGER PRIMARY KEY, goal_id INTEGER, title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
  due_at TEXT, created_at TEXT NOT NULL, done_at TEXT);
CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, notes TEXT DEFAULT '',
  last_contact_at TEXT);
CREATE TABLE memories (id INTEGER PRIMARY KEY, text TEXT NOT NULL, tags TEXT DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE followups (id INTEGER PRIMARY KEY, goal_id INTEGER, kind TEXT NOT NULL DEFAULT 'followup',
  text TEXT NOT NULL, due_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL, sent_at TEXT);
INSERT INTO memories (text, created_at) VALUES ('old fact', '2026-11-01T00:00:00+00:00');
INSERT INTO followups (goal_id, text, due_at, created_at) VALUES (NULL, 'old ping', '2026-11-01T00:00:00+00:00', '2026-11-01T00:00:00+00:00');
PRAGMA user_version=2;""")
    old.close()
    conn = store.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
    assert store.pending_followups(conn)[0]["priority"] == "normal"
    assert memory.get(conn, 1)["importance"] == 5 and memory.recall(conn, "old", reinforce=False)
    conn.close()
