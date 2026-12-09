"""hyperactive: a proactive layer for Hermes.

Keeps an objective tree, commitments, decisions and tap cards in a plugin-owned SQLite store and
wakes itself through one Hermes cron "pulse" job to deliver what is due. Registration only wires
things up; the pulse job is created lazily (first thing scheduled) or by `/ha setup`, never at
import, and healed on session start once it has been set up.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

from hermes_constants import get_hermes_home
from plugins.plugin_storage import plugin_data_dir

from . import hands, hands_tools, jobs, memory, pulse, records, store

logger = logging.getLogger(__name__)

PLUGIN = "hyperactive"
PULSE_JOB_NAME = "hyperactive-pulse"
PULSE_SCRIPT = "hyperactive_pulse.py"
BRIEF_JOB_NAME = "hyperactive-brief"
BRIEF_SCRIPT = "hyperactive_brief.py"
BRIEF_SKILL = f"{PLUGIN}:brief"
BRIEF_PROMPT = ("Write the user's daily brief from the hyperactive data above, following the "
                f"{BRIEF_SKILL} skill. Use only that data.")
WAKE_JOB_NAME = "hyperactive-wake"
WAKE_SCRIPT = "hyperactive_wake.py"
WAKE_SKILL = f"{PLUGIN}:wake"
WAKE_PROMPT = ("Something above needs your attention (hyperactive wake-up). Follow the "
               f"{WAKE_SKILL} skill: handle each item, then send the user only what they need to know.")
JOB_NAMES = (PULSE_JOB_NAME, BRIEF_JOB_NAME, WAKE_JOB_NAME)
SHIMS = ((PULSE_SCRIPT, "pulse"), (BRIEF_SCRIPT, "brief"), (WAKE_SCRIPT, "wake"))
PULSE_SETTINGS = ("quiet_hours", "card_timeout", "stale_after", "max_items", "max_messages_per_day", "review_at",
                  "weekly_review_day")
_HERE = Path(__file__).resolve().parent

_SHIM = '''# Installed by the hyperactive Hermes plugin. Re-created by `hermes hyperactive setup`.
import sys
sys.path.insert(0, {plugin_dir!r})
import pulse
sys.exit(pulse.main([{mode!r}, {data_dir!r}]))
'''


def _data_dir() -> Path:
    return plugin_data_dir(PLUGIN)


def _db():
    return store.connect(_data_dir() / "hyperactive.db")


def _ok(**payload) -> str:
    return json.dumps({"success": True, **payload})


def _err(msg: str) -> str:
    return json.dumps({"success": False, "error": msg})


def _tool(fn):
    """Tool handlers return JSON and never raise. StoreError text goes back to the model as-is."""
    def handler(args, **_kw):
        try:
            conn = _db()
            try:
                return _ok(**fn(conn, args or {}))
            finally:
                conn.close()
        except store.StoreError as exc:
            return _err(str(exc))
        except Exception as exc:
            logger.exception("hyperactive tool failed")
            return _err(f"hyperactive: {exc}")
    return handler


# --- the cron jobs: pulse (no model) and the daily brief (agent) -------------------------------

def _settings(ctx) -> dict:
    return {
        "every": ctx.get_config("pulse_every", default="every 5m") or "every 5m",
        "deliver": ctx.get_config("deliver", default="origin") or "origin",
        "brief_at": (ctx.get_config("brief_at", default="08:00") or "").strip(),
        "local_jobs": _level(ctx.get_config("local_jobs", default="ask")),
        **{k: ctx.get_config(k, default=pulse.DEFAULTS[k]) for k in PULSE_SETTINGS},
    }


def _level(value) -> str:
    """off/ask/on from config. YAML reads a bare `on`/`off` (what `hermes config set ... on` writes)
    as true/false, so booleans count too. Anything unreadable is `ask`."""
    if value is True:
        return "on"
    if value is False:
        return "off"
    text = str(value or "").strip().lower()
    return text if text in hands.LEVELS else "ask"


def _hermes_timezone() -> str:
    """Hermes's timezone (HERMES_TIMEZONE or config `timezone`), '' for server-local."""
    try:
        from hermes_time import get_timezone_name
        return get_timezone_name() or ""
    except Exception:
        return ""


def _schedule_key(schedule: str) -> str:
    """'every 5 minutes' and 'every 5m' are the same schedule; compare what Hermes displays."""
    try:
        from cron.jobs import parse_schedule
        return str(parse_schedule(schedule).get("display") or schedule)
    except Exception:
        return schedule.strip()


def _job_specs(cfg: dict) -> list[dict]:
    jobs = [{"name": PULSE_JOB_NAME, "schedule": cfg["every"], "script": PULSE_SCRIPT, "no_agent": True,
             "deliver": cfg["deliver"]},
            {"name": WAKE_JOB_NAME, "schedule": cfg["every"], "script": WAKE_SCRIPT, "no_agent": False,
             "prompt": WAKE_PROMPT, "skills": [WAKE_SKILL], "deliver": cfg["deliver"]}]
    if cfg["brief_at"]:
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", cfg["brief_at"])
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            raise ValueError(f"brief_at must be HH:MM or empty, not {cfg['brief_at']!r}")
        jobs.append({"name": BRIEF_JOB_NAME, "schedule": f"{int(m.group(2))} {int(m.group(1))} * * *",
                     "script": BRIEF_SCRIPT, "no_agent": False, "prompt": BRIEF_PROMPT,
                     "skills": [BRIEF_SKILL], "deliver": cfg["deliver"]})
    return jobs


def _write_shims(data_dir: Path) -> None:
    scripts = get_hermes_home() / "scripts"  # the only place Hermes cron runs scripts from
    scripts.mkdir(parents=True, exist_ok=True)
    for name, mode in SHIMS:
        shim = _SHIM.format(plugin_dir=str(_HERE), mode=mode, data_dir=str(data_dir))
        if not (scripts / name).exists() or (scripts / name).read_text() != shim:
            (scripts / name).write_text(shim)


def ensure_pulse(ctx) -> dict:
    """Write pulse.json and the shims, and make sure exactly one pulse job (and, unless brief_at is
    empty, one brief job) exists with the configured schedule and delivery target. Safe to call
    often. Returns the pulse job's state, plus the brief job's under "brief"."""
    cfg = _settings(ctx)
    data_dir = _data_dir()
    saved = {k: cfg[k] for k in PULSE_SETTINGS}
    saved["timezone"] = _hermes_timezone()  # the cron script runs outside Hermes; hand it over
    (data_dir / "pulse.json").write_text(json.dumps(saved, indent=2))
    _write_shims(data_dir)
    specs = _job_specs(cfg)

    if _in_cron_session():
        # A cron run never changes cron jobs: not through the cron tool (dispatch_tool reaches it
        # even when the run's toolsets leave it out) and not through `hermes cron` behind its back.
        # The next ordinary session heals the jobs.
        return {"skipped": "cron session; cron jobs are changed outside cron runs"}
    listed = json.loads(ctx.dispatch_tool("cronjob_manage", {"action": "list"}) or "{}")
    if str(listed.get("error", "")).startswith("Unknown tool"):
        # `hermes hyperactive ...` runs outside a session, where the cron tool isn't loaded.
        return _ensure_jobs_cli(specs)
    existing = {j.get("name"): j for j in listed.get("jobs", [])}
    results = {}
    for spec in specs:
        job = existing.get(spec["name"])
        if job:
            job_id = job.get("job_id") or job.get("id")
            drift = {}
            if _schedule_key(str(job.get("schedule") or "")) != _schedule_key(spec["schedule"]):
                drift["schedule"] = spec["schedule"]
            if job.get("deliver") != spec["deliver"]:
                drift["deliver"] = spec["deliver"]
            if drift:
                ctx.dispatch_tool("cronjob_manage", {"action": "update", "job_id": job_id, **drift})
            results[spec["name"]] = {"job_id": job_id, "created": False, "updated": sorted(drift)}
            continue
        created = json.loads(ctx.dispatch_tool("cronjob_manage", {
            "action": "create", **spec}) or "{}")
        if not created.get("success", True) or created.get("error"):
            raise RuntimeError(f"could not create {spec['name']} job: {created}")
        results[spec["name"]] = {"job_id": created.get("job_id") or created.get("id"), "created": True}
    if not cfg["brief_at"] and BRIEF_JOB_NAME in existing:
        job = existing[BRIEF_JOB_NAME]
        ctx.dispatch_tool("cronjob_manage", {"action": "remove", "job_id": job.get("job_id") or job.get("id")})
        results[BRIEF_JOB_NAME] = {"removed": True}
    return _result(results)


def _result(results: dict) -> dict:
    out = dict(results.get(PULSE_JOB_NAME, {}))
    if BRIEF_JOB_NAME in results:
        out["brief"] = results[BRIEF_JOB_NAME]
    if WAKE_JOB_NAME in results:
        out["wake"] = results[WAKE_JOB_NAME]
    return out


def _in_cron_session() -> bool:
    """True inside a Hermes cron run: the scheduler sets HERMES_CRON_SESSION for the run (a
    session var, falling back to the process environment, as Hermes's own cron tool checks it)."""
    try:
        from gateway.session_context import get_session_env
        value = get_session_env("HERMES_CRON_SESSION", "")
    except Exception:
        value = os.environ.get("HERMES_CRON_SESSION", "")
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _hermes_cli(*args) -> subprocess.CompletedProcess:
    hermes = shutil.which("hermes") or sys.argv[0]
    return subprocess.run([hermes, *args], capture_output=True, text=True, timeout=120)


def _cli_jobs() -> dict:
    """Our jobs in `hermes cron list` output: {name: {'id', 'name', 'schedule', 'deliver'}}."""
    jobs, job = {}, None
    for line in _hermes_cli("cron", "list").stdout.splitlines():
        head = re.match(r"\s+([0-9a-f]{8,})\s+\[", line)
        if head:
            job = {"id": head.group(1)}
            continue
        field = re.match(r"\s+(Name|Schedule|Deliver):\s+(.*\S)", line)
        if job is not None and field:
            job[field.group(1).lower()] = field.group(2)
            if job.get("name") in JOB_NAMES and "deliver" in job:
                jobs[job["name"]] = job
    return jobs


def _ensure_jobs_cli(specs: list[dict]) -> dict:
    existing = _cli_jobs()
    results = {}
    for spec in specs:
        job = existing.get(spec["name"])
        if job:
            edits = []
            if _schedule_key(job.get("schedule", "")) != _schedule_key(spec["schedule"]):
                edits += ["--schedule", spec["schedule"]]
            if job.get("deliver") != spec["deliver"]:
                edits += ["--deliver", spec["deliver"]]
            if edits:
                _hermes_cli("cron", "edit", job["id"], *edits)
            results[spec["name"]] = {"job_id": job["id"], "created": False,
                                     "updated": [e.lstrip("-") for e in edits[::2]]}
            continue
        args = ["cron", "create", spec["schedule"]] + ([spec["prompt"]] if spec.get("prompt") else [])
        # Missed runs follow the user's cron.catch_up_missed (on by default); older Hermes has no flag.
        args += ["--name", spec["name"], "--script", spec["script"], "--deliver", spec["deliver"]]
        args += ["--no-agent"] if spec["no_agent"] else []
        for skill in spec.get("skills", []):
            args += ["--skill", skill]
        made = _hermes_cli(*args)
        if made.returncode != 0:
            raise RuntimeError(f"could not create {spec['name']} job: {made.stderr.strip() or made.stdout.strip()}")
        results[spec["name"]] = {"job": spec["name"], "created": True}
    if BRIEF_JOB_NAME in existing and not any(s["name"] == BRIEF_JOB_NAME for s in specs):
        _hermes_cli("cron", "remove", existing[BRIEF_JOB_NAME]["id"])
        results[BRIEF_JOB_NAME] = {"removed": True}
    return _result(results)


def remove_pulse(ctx) -> str:
    """Remove the cron jobs and shims. The data (goals, history) stays unless deleted by hand."""
    if _in_cron_session():
        return "Can't change cron jobs from inside a cron run."
    removed = []
    listed = json.loads(ctx.dispatch_tool("cronjob_manage", {"action": "list"}) or "{}")
    if str(listed.get("error", "")).startswith("Unknown tool"):
        for job in _cli_jobs().values():
            if _hermes_cli("cron", "remove", job["id"]).returncode == 0:
                removed.append(f"cron job {job['name']}")
    else:
        for job in listed.get("jobs", []):
            if job.get("name") in JOB_NAMES:
                ctx.dispatch_tool("cronjob_manage", {"action": "remove", "job_id": job.get("job_id")})
                removed.append(f"cron job {job.get('name')}")
    for name, _mode in SHIMS:
        shim = get_hermes_home() / "scripts" / name
        if shim.exists():
            shim.unlink()
            removed.append(str(shim))
    settings = _data_dir() / "pulse.json"
    if settings.exists():
        settings.unlink()  # also stops the session-start self-heal from recreating the job
    kept = _data_dir() / "hyperactive.db"
    return (f"removed: {', '.join(removed) or 'nothing'}. "
            f"Your goals and history are kept in {kept}; delete that file to erase them.")


# --- tools -------------------------------------------------------------------------------------

_GOAL_ID = {"type": "integer", "description": "Goal this serves (see the goal tree). Omit only if none fits: it goes to the Inbox."}

GOAL_ADD = {
    "name": "ha_goal_add",
    "description": ("Record one of the user's goals in their objective tree (life > year > quarter > week). "
                    "Use when the user states something they want to achieve, including 'X by <day>' (horizon "
                    "week). Link it to a parent goal when one fits (see the goal tree in the system prompt). Pass "
                    "follow_up_in to schedule one check-in; that is usually all a new goal needs."),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "The goal, short and concrete."},
            "horizon": {"type": "string", "enum": list(store.HORIZONS), "description": "Time horizon."},
            "parent_id": {"type": "integer", "description": "Parent goal id, if any."},
            "why": {"type": "string", "description": "Why it matters to the user, in their words."},
            "follow_up_in": {"type": "string", "description": "Optional: when to check in, e.g. 'in 2h', '3d', or ISO time."},
            "follow_up_text": {"type": "string", "description": "What to ask at the check-in, self-contained."},
        },
        "required": ["title", "horizon"],
    },
}

FOLLOWUP = {
    "name": "ha_followup",
    "description": ("Schedule something to say to the user on your own later: a follow-up, reminder or nudge. "
                    "Delivered even if the user never messages again. Quiet hours defer it, never drop it."),
    "parameters": {
        "type": "object",
        "properties": {
            "goal_id": _GOAL_ID,
            "text": {"type": "string", "description": "The message, self-contained: it may be read hours later."},
            "when": {"type": "string", "description": "'in 30m', '2h', '1d', or ISO timestamp (local if no zone)."},
            "kind": {"type": "string", "enum": ["followup", "reminder", "nudge"]},
            "priority": {"type": "string", "enum": list(store.PRIORITIES), "description": (
                "urgent: goes out even in quiet hours and past the daily cap (only for things that truly can't "
                "wait); normal (default); fyi: no ping of its own, it rides along in the next brief or review.")},
        },
        "required": ["text", "when"],
    },
}

CARD = {
    "name": "ha_card",
    "description": (
        "Ask the user a quick question with a recommended answer (a tap card), or record their answer. "
        "Ask: question + options + recommended + stakes. If unanswered it is re-asked once after an hour; "
        "an hour later the recommendation is applied ONLY when stakes is 'low'. Use stakes money, public or "
        "irreversible for anything that spends money, is visible to others, or can't be undone: those wait "
        "for the user forever. `action` is what the plugin itself does if the recommended answer wins: "
        "{type: reschedule, followup_id, when, text (optional new wording)} | {type: schedule, text, when} | "
        "{type: goal_status, goal_id, status}; scheduled follow-up ids are in the system prompt and ha_status. "
        "A low-stakes card without an action only records the answer. "
        "Answer: card_id + answer (when the user replies to a card, even loosely: 'yeah move it')."),
    "parameters": {
        "type": "object",
        "properties": {
            "question": {"type": "string", "description": "Short, phone-sized question."},
            "options": {"type": "array", "items": {"type": "string"}, "description": "2-4 one-word options. Default yes/no."},
            "recommended": {"type": "string", "description": "The option you recommend."},
            "stakes": {"type": "string", "enum": list(store.STAKES)},
            "goal_id": _GOAL_ID,
            "action": {"type": "object", "description": "Optional typed action, see above."},
            "when": {"type": "string", "description": "When to ask. Default now (next pulse)."},
            "card_id": {"type": "integer", "description": "To answer: the card's id."},
            "answer": {"type": "string", "description": "To answer: the option the user chose."},
        },
    },
}

COMMIT = {
    "name": "ha_commit",
    "description": ("Track a promise between the user and another named person, in either direction: i_owe "
                    "(the user promised someone something) or they_owe (someone promised the user). A deadline "
                    "the user sets for themselves is a goal (ha_goal_add), not a commitment. "
                    "hyperactive brings it up when it's due. "
                    "To close one: commitment_id + status done|dropped."),
    "parameters": {
        "type": "object",
        "properties": {
            "direction": {"type": "string", "enum": ["i_owe", "they_owe"]},
            "person": {"type": "string", "description": "Who it's with, by first name."},
            "what": {"type": "string", "description": "The thing promised, e.g. 'the deck'."},
            "due": {"type": "string", "description": "When it's due: 'in 2d', ISO time. Optional."},
            "goal_id": _GOAL_ID,
            "commitment_id": {"type": "integer"},
            "status": {"type": "string", "enum": ["done", "dropped"]},
        },
    },
}

DECIDE = {
    "name": "ha_decide",
    "description": ("Record a decision the user made, with its rationale and a date to review it; hyperactive "
                    "asks 'still right?' on that date. To review one: decision_id + verdict keep|revise "
                    "(+ new choice, + review_in to look again later)."),
    "parameters": {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "What was decided about, e.g. 'Database'."},
            "choice": {"type": "string", "description": "What they chose, e.g. 'SQLite'."},
            "rationale": {"type": "string", "description": "Why, in their words."},
            "review_in": {"type": "string", "description": "When to revisit: '2w', '30d', ISO time."},
            "goal_id": _GOAL_ID,
            "decision_id": {"type": "integer"},
            "verdict": {"type": "string", "enum": ["keep", "revise"]},
        },
    },
}

STATUS = {
    "name": "ha_status",
    "description": "Show the user's goal tree and everything hyperactive is tracking or has scheduled.",
    "parameters": {"type": "object", "properties": {}},
}

_GOALS = {"type": "array", "items": {"type": "integer"}, "description": "Goal ids this is about. A memory linked "
          "to an active goal doesn't fade while the goal lives."}

REMEMBER = {
    "name": "ha_remember",
    "description": ("Remember one small fact about the user for the long run: a preference, a habit, context about "
                    "their life or work, a lesson learned. One claim per call, in plain words ('Prefers calls after "
                    "4pm', 'Sam is their co-founder'). importance 1-10 sets how slowly it fades when unused: 8-10 for "
                    "things that shape most conversations, 3-5 for useful details, 1-2 for trivia. The strongest "
                    "memories are shown to you at the start of conversations. Saying an existing fact again only "
                    "strengthens it. Don't store secrets (passwords, card numbers)."),
    "parameters": {"type": "object", "properties": {
        "text": {"type": "string"}, "kind": {"type": "string", "enum": list(memory.KINDS)},
        "importance": {"type": "integer", "minimum": 1, "maximum": 10}, "goal_ids": _GOALS,
        "people": {"type": "array", "items": {"type": "string"}, "description": "Names of people it's about."},
        "pinned": {"type": "boolean", "description": "Only when the user asks you to always keep it in mind."}},
        "required": ["text"]},
}

RECALL = {
    "name": "ha_recall",
    "description": ("Search what you remember about the user, before asking them something you may already know or "
                    "when a topic comes up. Matches words; empty query = strongest memories. Recalling strengthens "
                    "what it finds. history_of: every version of one memory."),
    "parameters": {"type": "object", "properties": {
        "query": {"type": "string"}, "kind": {"type": "string", "enum": list(memory.KINDS)},
        "limit": {"type": "integer"}, "include_archived": {"type": "boolean"},
        "history_of": {"type": "integer", "description": "A memory id: show its revisions instead of searching."}}},
}

REVISE = {
    "name": "ha_revise",
    "description": "Correct or update a memory that changed ('moved to Berlin' replaces 'lives in Lisbon'). Writes a "
                   "new version; the old one is kept as history, out of recall.",
    "parameters": {"type": "object", "properties": {
        "memory_id": {"type": "integer"}, "text": {"type": "string"},
        "importance": {"type": "integer", "minimum": 1, "maximum": 10},
        "kind": {"type": "string", "enum": list(memory.KINDS)}}, "required": ["memory_id", "text"]},
}

FORGET = {
    "name": "ha_forget",
    "description": "Take a memory out of recall and context (archived with the reason, not erased): when it's wrong, "
                   "no longer true, or the user asks you to forget it.",
    "parameters": {"type": "object", "properties": {
        "memory_id": {"type": "integer"}, "reason": {"type": "string"}}, "required": ["memory_id", "reason"]},
}

PIN = {
    "name": "ha_pin",
    "description": "Pin a memory so it never fades and is always in context (pinned: false to unpin). Keep pins "
                   "few: the things the user wants you to always keep in mind.",
    "parameters": {"type": "object", "properties": {
        "memory_id": {"type": "integer"}, "pinned": {"type": "boolean"}}, "required": ["memory_id"]},
}

PERSON = {
    "name": "ha_person",
    "description": ("The people in the user's life. Upsert by name: relation ('sister', 'investor'), notes "
                    "(appended), birthday (YYYY-MM-DD or MM-DD), contact_every_days (how often the user wants to be "
                    "in touch; the brief says when it's overdue), contacted: true when they just talked. "
                    "With only a name: shows the person. With no name: lists everyone."),
    "parameters": {"type": "object", "properties": {
        "name": {"type": "string"}, "relation": {"type": "string"}, "notes": {"type": "string"},
        "birthday": {"type": "string"}, "contact_every_days": {"type": "integer"}, "contacted": {"type": "boolean"}}},
}

NOTE = {
    "name": "ha_note",
    "description": ("The user's notes: longer things worth keeping (meeting notes, ideas, a list, research). "
                    "Add: title + body (+ tags, goal_id). Update: note_id + body/append/title/tags/archive. "
                    "Read: note_id alone. Search: query and/or tag. A short fact about the user belongs in "
                    "ha_remember instead."),
    "parameters": {"type": "object", "properties": {
        "title": {"type": "string"}, "body": {"type": "string"}, "append": {"type": "string"},
        "tags": {"type": "string", "description": "Comma separated."}, "goal_id": _GOAL_ID,
        "note_id": {"type": "integer"}, "query": {"type": "string"}, "tag": {"type": "string"},
        "archive": {"type": "boolean"}}},
}

TASK = {
    "name": "ha_task",
    "description": ("Tasks: concrete next actions under a goal. owner user (the user does it; reminded when due) or "
                    "assistant (you do it: when it comes due you are woken to work on it, so use this to schedule "
                    "your own work). Add: title (+ goal_id, due, priority high|normal|low, owner, notes). Update: "
                    "task_id + status open|waiting|done|dropped, due, priority, notes. List: no title and no "
                    "task_id (optional owner)."),
    "parameters": {"type": "object", "properties": {
        "title": {"type": "string"}, "goal_id": _GOAL_ID, "due": {"type": "string"},
        "priority": {"type": "string", "enum": list(records.TASK_PRIORITIES)},
        "owner": {"type": "string", "enum": list(records.OWNERS)}, "notes": {"type": "string"},
        "task_id": {"type": "integer"}, "status": {"type": "string", "enum": list(records.TASK_STATUSES)}}},
}

EVENT = {
    "name": "ha_event",
    "description": ("The user's own calendar entries (kept here, not synced with any calendar service): a "
                    "reminder goes out remind_min minutes before (default 30, 0 = none). Add: title + starts "
                    "('tomorrow 15:00', ISO) (+ ends or minutes, location, notes, goal_id). Cancel: event_id + "
                    "cancel. List: days (default 7)."),
    "parameters": {"type": "object", "properties": {
        "title": {"type": "string"}, "starts": {"type": "string"}, "ends": {"type": "string"},
        "minutes": {"type": "integer"}, "location": {"type": "string"}, "notes": {"type": "string"},
        "goal_id": _GOAL_ID, "remind_min": {"type": "integer"}, "event_id": {"type": "integer"},
        "cancel": {"type": "boolean"}, "days": {"type": "integer"}}},
}

JOB = {
    "name": "ha_job",
    "description": ("Background jobs: long work that outlives this turn (a build, a download, a long script). "
                    "start: command (+ device to run it on one of the user's computers, else it runs on the "
                    "machine Hermes runs on; title, cwd, timeout seconds (default 7200), goal_id). It runs detached; "
                    "when it ends you are woken with the exit code and the log's tail, so don't poll or ask the "
                    "user to tell you. Also: status/log/cancel with job_id, list. Starting a job needs the user's "
                    "approval like any device action."),
    "parameters": {"type": "object", "properties": {
        "action": {"type": "string", "enum": ["start", "status", "log", "list", "cancel"]},
        "command": {"type": "string"}, "device": {"type": "string"}, "title": {"type": "string"},
        "cwd": {"type": "string"}, "timeout": {"type": "integer"}, "goal_id": _GOAL_ID,
        "job_id": {"type": "integer"}, "bytes": {"type": "integer"}}},
}

TOOLS = (GOAL_ADD, FOLLOWUP, CARD, COMMIT, DECIDE, STATUS, REMEMBER, RECALL, REVISE, FORGET, PIN, PERSON, NOTE, TASK,
         EVENT, JOB)


def _status_text(conn) -> str:
    lines = ["Goals:", store.render_tree(conn)]
    cards = store.open_cards(conn)
    if cards:
        lines += ["", "Open cards:"] + [
            f"- card {c['id']}: {c['question']}  {' / '.join(c['options'])} (rec. {c['recommended']}, {c['stakes']})"
            for c in cards]
    commits = store.commitments(conn)
    if commits:
        lines += ["", "Commitments:"] + [
            f"- #{c['id']} {store.commitment_text(c)}" + (f", due {store.local_time(c['due_at'])}" if c["due_at"] else "")
            for c in commits]
    decisions = conn.execute("SELECT * FROM decisions WHERE status='open' ORDER BY review_at").fetchall()
    if decisions:
        lines += ["", "Decisions:"] + [
            f"- #{d['id']} {d['title']}: {d['choice']}" + (f", review {store.local_time(d['review_at'])}" if d["review_at"] else "")
            for d in decisions]
    open_tasks = records.tasks(conn, limit=15)
    if open_tasks:
        lines += ["", "Tasks:"] + [f"- {records.task_line(t)}" for t in open_tasks]
    at = store.now()
    cal = records.events_between(conn, at - timedelta(hours=1), at + timedelta(days=7))
    if cal:
        lines += ["", "Calendar (7 days):"] + [f"- #{e['id']} {records.event_line(e, at)}" for e in cal]
    running = jobs.jobs(conn, running_only=True)
    if running:
        lines += ["", "Background jobs running:"] + [f"- job {j['id']} {j['title']} on {j['where']}, since "
                                                     f"{j['started_local']}" for j in running]
    devs = hands.devices(conn)
    if devs:
        lines += ["", "Devices:"] + [f"- {d['name']} ({hands.where(d)}, {d['os'] or 'not checked'}): actions "
                                     f"{d['level']}, looks {d['read_level']}" for d in devs]
    pend = store.pending_followups(conn)
    lines += ["", "Scheduled:"] + ([f"- #{f['id']} {f['kind']} {store.local_time(f['due_at'])} (goal #{f['goal_id']})"
                                    + ("" if f["priority"] == "normal" else f" [{f['priority']}]") + f": {f['text']}"
                                    for f in pend] or ["(nothing)"])
    return "\n".join(lines)


def _card_timing(stakes: str, card_timeout: str) -> str:
    """What happens to an unanswered card, in the configured timing, for the model to repeat."""
    t = (card_timeout or pulse.DEFAULTS["card_timeout"]).strip()
    if stakes == "low":
        return f"re-asked {t} after it is sent; {t} after that the recommendation is applied"
    return f"re-asked {t} after it is sent, then it waits for the user ({stakes} is never decided for them)"


def _make_hands(ctx) -> hands_tools.Hands:
    def local_jobs_level():
        return _settings(ctx)["local_jobs"] if ctx is not None else "ask"
    def images():
        mode = str((ctx.get_config("screenshots", default="image") if ctx is not None else "image") or "image")
        return mode.strip().lower() != "file"
    return hands_tools.Hands(_db, _data_dir, local_jobs_level=local_jobs_level, images=images)


def _make_handlers(ctx, hands_ctl=None):
    hands_ctl = hands_ctl or _make_hands(ctx)

    def scheduled(row: dict) -> dict:
        row["pulse"] = ensure_pulse(ctx)
        return row

    def goal_add(conn, a):
        gid = store.add_goal(conn, a.get("title", ""), a.get("horizon", "week"), a.get("parent_id"), a.get("why", ""))
        out = {"goal_id": gid, "filed_under": [g["title"] for g in store.goal_chain(conn, gid)[1:]]}
        if a.get("follow_up_in"):
            text = a.get("follow_up_text") or f"How is \"{a['title']}\" going? What moved, and what's next?"
            out["followup"] = scheduled(store.add_followup(conn, gid, text, a["follow_up_in"]))
        return out

    def followup(conn, a):
        return scheduled(store.add_followup(conn, a.get("goal_id"), a.get("text", ""), a.get("when", ""),
                                            a.get("kind", "followup"), a.get("priority") or "normal"))

    def card(conn, a):
        if a.get("card_id"):
            return store.answer_card(conn, a["card_id"], a.get("answer", ""))
        row = scheduled(store.add_card(conn, a.get("question", ""), a.get("recommended", ""),
                                       options=a.get("options"), stakes=a.get("stakes", "low"),
                                       goal_id=a.get("goal_id"), action=a.get("action"), when=a.get("when", "now")))
        # The tool description can only say "an hour"; tell the model the configured timing.
        row["if_unanswered"] = _card_timing(row["stakes"], _settings(ctx)["card_timeout"])
        if row["stakes"] == "low" and not a.get("action"):
            row["note"] = ("No action attached: if the recommendation is applied, nothing changes but the "
                           "record. Ask again with an action if it should do something.")
        return row

    def commit(conn, a):
        if a.get("commitment_id"):
            return store.close_commitment(conn, a["commitment_id"], a.get("status", "done"))
        row = store.add_commitment(conn, a.get("direction", ""), a.get("person", ""), a.get("what", ""),
                                   a.get("due"), a.get("goal_id"))
        return scheduled(row) if row["due_at"] else row

    def decide(conn, a):
        if a.get("decision_id"):
            return store.review_decision(conn, a["decision_id"], a.get("verdict", "keep"), a.get("choice", ""),
                                         a.get("review_in"))
        row = store.add_decision(conn, a.get("title", ""), a.get("choice", ""), a.get("rationale", ""),
                                 a.get("review_in"), a.get("goal_id"))
        return scheduled(row) if row["review_at"] else row

    def status(conn, _a):
        return {"status": _status_text(conn)}

    def remember(conn, a):
        return {"memory": memory.remember(conn, a.get("text", ""), a.get("kind") or "fact",
                                          a.get("importance") or 5, goal_ids=a.get("goal_ids"),
                                          people=a.get("people"), pinned=bool(a.get("pinned")))}

    def recall(conn, a):
        if a.get("history_of"):
            return {"history": memory.history(conn, a["history_of"])}
        found = memory.recall(conn, a.get("query", ""), kind=a.get("kind"), limit=a.get("limit") or 8,
                              include_archived=bool(a.get("include_archived")))
        return {"memories": found} if found else {"memories": [], "note": "nothing matched"}

    def revise(conn, a):
        return {"memory": memory.revise(conn, a.get("memory_id", 0), a.get("text", ""),
                                        importance=a.get("importance"), kind=a.get("kind"))}

    def forget(conn, a):
        return memory.forget(conn, a.get("memory_id", 0), a.get("reason", ""))

    def pin(conn, a):
        return {"memory": memory.pin(conn, a.get("memory_id", 0), a.get("pinned", True) is not False)}

    def person(conn, a):
        if not a.get("name"):
            return {"people": [{k: p[k] for k in ("name", "relation", "birthday", "contact_every_days")}
                               for p in records.people(conn)]}
        fields = {k: a.get(k) for k in ("relation", "notes", "birthday", "contact_every_days")}
        if any(v not in (None, "") for v in fields.values()) or a.get("contacted"):
            return {"person": records.upsert_person(conn, a["name"], contacted=bool(a.get("contacted")), **fields)}
        return {"person": records.person(conn, a["name"])}

    def note(conn, a):
        if a.get("note_id"):
            if any(a.get(k) is not None for k in ("title", "body", "append", "tags")) or a.get("archive"):
                return {"note": records.update_note(conn, a["note_id"], title=a.get("title"), body=a.get("body"),
                                                    append=a.get("append"), tags=a.get("tags"),
                                                    archive=bool(a.get("archive")))}
            return {"note": records.note(conn, a["note_id"])}
        if a.get("title"):
            return {"note": records.add_note(conn, a["title"], a.get("body", ""), a.get("tags", ""), a.get("goal_id"))}
        return {"notes": records.search_notes(conn, a.get("query", ""), a.get("tag", ""))}

    def task(conn, a):
        if a.get("task_id"):
            return {"task": records.update_task(conn, a["task_id"], status=a.get("status"), due=a.get("due"),
                                                priority=a.get("priority"), title=a.get("title"),
                                                owner=a.get("owner"), notes=a.get("notes"))}
        if a.get("title"):
            row = records.add_task(conn, a["title"], goal_id=a.get("goal_id"), due=a.get("due"),
                                   priority=a.get("priority") or "normal", owner=a.get("owner") or "user",
                                   notes=a.get("notes") or "")
            return {"task": scheduled(row) if row["due_at"] else row}
        return {"tasks": [records.task_line(t) for t in records.tasks(conn, owner=a.get("owner"))]}

    def event(conn, a):
        if a.get("event_id"):
            return {"event": records.cancel_event(conn, a["event_id"]) if a.get("cancel")
                    else records.event(conn, a["event_id"])}
        if a.get("title"):
            row = records.add_event(conn, a["title"], a.get("starts", ""), ends=a.get("ends"), minutes=a.get("minutes"),
                                    location=a.get("location") or "", notes=a.get("notes") or "",
                                    goal_id=a.get("goal_id"),
                                    remind_min=30 if a.get("remind_min") is None else a["remind_min"])
            return {"event": scheduled(row) if row["remind_min"] else row}
        at = store.now()
        days = max(1, min(60, int(a.get("days") or 7)))
        return {"events": [records.event_line(e, at) + f" (#{e['id']})"
                           for e in records.events_between(conn, at, at + timedelta(days=days))]}

    def job(conn, a):
        out = hands_ctl.job(conn, a)
        if (a.get("action") or "start") == "start":
            out["pulse"] = ensure_pulse(ctx)
        return out

    return {"ha_goal_add": goal_add, "ha_followup": followup, "ha_card": card, "ha_commit": commit,
            "ha_decide": decide, "ha_status": status, "ha_remember": remember, "ha_recall": recall,
            "ha_revise": revise, "ha_forget": forget, "ha_pin": pin, "ha_person": person, "ha_note": note,
            "ha_task": task, "ha_event": event, "ha_job": job}


# --- slash + CLI commands ----------------------------------------------------------------------

USAGE = """/ha                          goals, cards, commitments, schedule
/ha answer <card> <option>   answer a tap card
/ha why [event]              why hyperactive sent its last message
/ha brief                    the data today's brief is written from
/ha decision <id> keep|revise [new choice]
/ha done <commitment>        close a commitment
/ha goal <horizon> <title> [--parent N] [--why '...'] [--follow-up 'in 2h']
/ha followup <goal> <when> <text>
/ha memory [query] | /ha forget <id> <reason> | /ha pin <id> | /ha unpin <id>
/ha people | /ha tasks | /ha notes [query] | /ha jobs
/ha device                     devices and their levels
/ha device add <name> <user@host[:port]> [--key PATH] [--display :0]
/ha device check|remove <name>
/ha device level <name> off|ask|on        actions (shell, input, files, ...)
/ha device read-level <name> off|ask|on   looks (screenshot, file read/list, clipboard read)
/ha device log [name]          the audit log of device actions
/ha setup | /ha uninstall"""


def _command(ctx, handlers, raw: str) -> str:
    try:
        argv = shlex.split(raw or "")
    except ValueError as exc:
        return f"hyperactive: {exc}"
    cmd, args = (argv[0], argv[1:]) if argv else ("status", [])
    try:
        if cmd == "setup":
            r = ensure_pulse(ctx)
            if r.get("skipped"):
                return f"Pulse job not changed: {r['skipped']}."
            cfg = _settings(ctx)
            state = "created" if r.get("created") else ("updated" if r.get("updated") else "already running")
            return (f"Pulse job {state}: {cfg['every']}, delivering to {cfg['deliver']}"
                    + (f", quiet {cfg['quiet_hours']}" if cfg["quiet_hours"] else "") + ". "
                    + (f"Daily brief at {cfg['brief_at']}." if cfg["brief_at"] else "No daily brief (brief_at is empty)."))
        if cmd == "brief":
            return pulse.brief(_data_dir()) or "Nothing for a brief: no active goals or due items."
        if cmd == "uninstall":
            return remove_pulse(ctx)
        conn = _db()
        try:
            if cmd == "status":
                return _status_text(conn)
            if cmd == "why":
                return pulse.explain(conn, int(args[0]) if args else None)
            if cmd == "answer" and len(args) >= 2:
                r = store.answer_card(conn, int(args[0]), " ".join(args[1:]))
                return f"card {r['id']}: {r['answer']}." + (f" Done: {r['result']}." if r["result"] else "")
            if cmd == "decision" and len(args) >= 2:
                r = store.review_decision(conn, int(args[0]), args[1], " ".join(args[2:]))
                return f"decision {r['id']}: {r['verdict']} ({r['choice']})."
            if cmd == "done" and args:
                r = store.close_commitment(conn, int(args[0]))
                return f"commitment {r['id']}: done."
            if cmd == "goal" and len(args) >= 2:
                horizon, rest = args[0], args[1:]
                parent = follow = None
                why = ""
                if "--parent" in rest:
                    i = rest.index("--parent"); parent = int(rest[i + 1]); del rest[i:i + 2]
                if "--follow-up" in rest:
                    i = rest.index("--follow-up"); follow = rest[i + 1]; del rest[i:i + 2]
                if "--why" in rest:
                    i = rest.index("--why"); why = rest[i + 1]; del rest[i:i + 2]
                out = handlers["ha_goal_add"](conn, {"title": " ".join(rest), "horizon": horizon,
                                                     "parent_id": parent, "follow_up_in": follow, "why": why})
                msg = f"goal {out['goal_id']}: {' '.join(rest)}"
                return msg + (f"; check-in at {out['followup']['due_local']}" if follow else "")
            if cmd == "device":
                return _device_command(conn, args)
            if cmd == "memory":
                found = memory.recall(conn, " ".join(args), limit=15, reinforce=False)
                return "\n".join(f"#{m['id']} [{m['kind']}, {m['importance']}, strength {m['strength']}] {m['text']}"
                                 for m in found) or "No memories yet."
            if cmd == "forget" and len(args) >= 2:
                return f"memory {memory.forget(conn, int(args[0]), ' '.join(args[1:]))['id']} archived."
            if cmd in ("pin", "unpin") and args:
                return f"memory {memory.pin(conn, int(args[0]), cmd == 'pin')['id']} {cmd}ned."
            if cmd == "people":
                return "\n".join(f"{p['name']}" + (f" ({p['relation']})" if p["relation"] else "")
                                 + (f", birthday {p['birthday'].lstrip('-')}" if p["birthday"] else "")
                                 + (f", every {p['contact_every_days']}d" if p["contact_every_days"] else "")
                                 for p in records.people(conn)) or "No people yet."
            if cmd == "tasks":
                return "\n".join(records.task_line(t) for t in records.tasks(conn, limit=50)) or "No open tasks."
            if cmd == "notes":
                return "\n".join(f"#{n['id']} {n['title']} ({n['updated']})" for n in
                                 records.search_notes(conn, " ".join(args), limit=30)) or "No notes."
            if cmd == "jobs":
                return "\n".join(f"job {j['id']} {j['status']}" + (f" (exit {j['exit_code']})" if j["exit_code"] is not None
                                                                    else "") + f": {j['title']} on {j['where']}"
                                 for j in jobs.jobs(conn, limit=20)) or "No background jobs."
            if cmd == "followup" and len(args) >= 3:
                f = handlers["ha_followup"](conn, {"goal_id": int(args[0]), "when": args[1], "text": " ".join(args[2:])})
                return f"follow-up {f['id']} at {f['due_local']}"
        finally:
            conn.close()
    except (store.StoreError, ValueError, IndexError) as exc:
        return f"hyperactive: {exc}"
    return USAGE


def _device_command(conn, args: list[str]) -> str:
    """/ha device ...: typed by the user, so it may change levels (no tool can)."""
    sub, rest = (args[0], args[1:]) if args else ("list", [])
    if sub == "list":
        devs = hands.devices(conn)
        return "\n".join(f"{d['name']}: {hands.where(d)}, {(d['info'] or {}).get('version') or d['os'] or 'not checked'}"
                         f"; actions {d['level']}, looks {d['read_level']}" for d in devs) or (
            "No devices. Add one: /ha device add laptop me@laptop.local")
    if sub == "add" and len(rest) >= 2:
        key = disp = None
        if "--key" in rest:
            i = rest.index("--key"); key = rest[i + 1]; del rest[i:i + 2]
        if "--display" in rest:
            i = rest.index("--display"); disp = rest[i + 1]; del rest[i:i + 2]
        d = hands.add_device(conn, rest[0], rest[1], identity_file=key, display=disp)
        return f"added {d['name']}.\n" + _check_text(hands.check(conn, hands.SSHRunner(), d["name"]))
    if sub == "check" and rest:
        return _check_text(hands.check(conn, hands.SSHRunner(), rest[0]))
    if sub == "remove" and rest:
        return f"removed {hands.remove_device(conn, rest[0])['removed']}."
    if sub in ("level", "read-level") and len(rest) == 2:
        read = sub == "read-level"
        if rest[1] == "on" and not _confirm_on(rest[0], read):
            return "Not changed: setting a level to on from the command line needs a terminal to confirm in."
        d = hands.set_level(conn, rest[0], rest[1], read=read)
        return f"{d['name']}: actions {d['level']}, looks {d['read_level']}."
    if sub == "log":
        rows = hands.recent_actions(conn, rest[0] if rest else None, 25)
        def outcome(r) -> str:
            if r["decision"] == "not approved":
                return " (not run)"
            if r["ok"] is None:
                return " (not run: denied or unanswered)" if r["decision"] == "asked" else ""
            return ", ok" if r["ok"] else f", failed: {(r['result'] or '').splitlines()[0][:80] if r['result'] else ''}"
        return "\n".join(f"{store.local_time(r['at'])} {r['device']}: {r['summary']} -> {r['decision']}{outcome(r)}"
                         for r in reversed(rows)) or "No device actions yet."
    return USAGE


def _confirm_on(name: str, read: bool) -> bool:
    """`hermes hyperactive device level X on` from a shell: only with a person at a terminal, so the
    model can't raise its own permissions through Hermes's terminal tool. /ha in chat is the user."""
    if not _IN_CLI:
        return True
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    what = "screenshots, file reads and clipboard reads" if read else "shell, input, files and every other action"
    answer = input(f"Let hyperactive run {what} on {name} without asking each time? Type yes: ")
    return answer.strip().lower() == "yes"


_IN_CLI = False


def _check_text(r: dict) -> str:
    if not r.get("reachable"):
        return f"{r['device']}: not reachable. {r['problem']}"
    lines = [f"{r['device']}: {r['os']} ({r['user']}@{r['host']}), reached in {r['ms']} ms",
             f"can: {', '.join(r['can'])}" + (f"; cannot: {', '.join(r['cannot'])}" if r["cannot"] else ""),
             f"levels: actions {r['level']}, looks {r['read_level']}"]
    lines += [f"- {m}" for m in r["missing"]]
    return "\n".join(lines)


def _cli_handler(command):
    def handle(args):
        global _IN_CLI
        _IN_CLI = True
        print(command(shlex.join(getattr(args, "words", []) or [])))
    return handle


def _setup_cli(subparser):
    subparser.add_argument("words", nargs=argparse.REMAINDER, help="same grammar as the /ha slash command")


# --- prompt context ----------------------------------------------------------------------------

GUIDE = """## hyperactive: how to work with this user
You are their chief of staff, not a chatbot waiting for prompts. Think with them: say plainly when a plan looks weak, \
and don't cheer. Tie what you do to one of their goals below; record goals ('X by <day>' is a week goal, ha_goal_add \
with follow_up_in), promises with other people (ha_commit), real decisions (ha_decide with a review date), next \
actions (ha_task) and lasting facts about them (ha_remember). Schedule your own check-ins (ha_followup) instead of \
waiting or asking 'want a reminder?'; one per thing. Long work goes in ha_job, which wakes you when it ends: never \
poll. Small reversible calls: decide, or send a tap card (ha_card) with your recommendation. Anything that spends \
money, is seen by others or can't be undone: ask, always. Messages are read on a phone: short, one point, no \
preamble. Respect their attention: urgent only when it truly can't wait, fyi for things that can ride along in the \
next brief. Skill hyperactive:proactive has the details; hyperactive:hands covers their computers."""


def _system_prompt_section(_info) -> str:
    try:
        conn = _db()
        try:
            tree = store.render_tree(conn, max_lines=25)
            pend = store.pending_followups(conn)[:10]
            devs = hands.devices(conn)
        finally:
            conn.close()
    except Exception:
        return ""
    dev_lines = "".join(
        f"\n- {d['name']} ({(d['info'] or {}).get('version') or d['os'] or 'not checked yet'}): actions {d['level']}, "
        f"looks {d['read_level']}" for d in devs)
    return (GUIDE + "\n\nThe user's objective tree (life > year > quarter > week):\n" + tree
            + ("\nScheduled (follow-up ids, for card actions):\n" + "\n".join(
                f"- follow-up {f['id']} {store.local_time(f['due_at'])} (goal #{f['goal_id']}): {f['text'][:80]}"
                for f in pend) if pend else "")
            + (f"\nTheir computers (ha_device_* tools; 'ask' means each action waits for their approval):{dev_lines}"
               if devs else ""))


def _attention_lines(conn, at) -> list[str]:
    att = store.attention(conn, at)
    lines = [f"- card {c['id']} awaits an answer: {c['question']} ({' / '.join(c['options'])}; "
             f"recommended {c['recommended']}, {c['stakes']} stakes)" for c in att["cards"][:3]]
    for c in att["commitments"][:3]:
        late = store.parse_iso(c["due_at"]) <= at
        lines.append(f"- commitment {c['id']}, {store.commitment_text(c)}: "
                     f"{'overdue since' if late else 'due'} {store.local_time(c['due_at'], at=at)}")
    lines += [f"- decision {d['id']} \"{d['title']}\" ({d['choice']}) is up for review"
              for d in att["decisions"][:2]]
    return lines


def _approval_waiting() -> bool:
    """True while a native approval ask waits in this session: a bare yes or no belongs to that ask first, never to a tap card."""
    try:
        from tools.approval import has_blocking_approval
        from tools.approval_context import get_current_session_key
        return bool(has_blocking_approval(get_current_session_key()))
    except Exception:
        return False  # outside Hermes, or no approval layer: nothing can be waiting


_MEMORY_SHOWN: dict[str, str] = {}


def _memory_note(conn, session_id: str, first: bool) -> str | None:
    """The strongest memories, shown at a session's first turn and again whenever that set changes."""
    lines = memory.context_lines(conn)
    if not lines:
        return None
    digest = "\n".join(lines)
    key = session_id or "default"
    if not first and _MEMORY_SHOWN.get(key) == digest:
        return None
    if len(_MEMORY_SHOWN) > 500:
        _MEMORY_SHOWN.clear()
    _MEMORY_SHOWN[key] = digest
    return ("What you remember about the user (strongest first; ha_recall for more, ha_revise if something "
            "changed):\n" + digest)


def pre_llm_call(user_message="", session_id="", is_first_turn=False, **_kw):
    """Before each turn: (1) if the user's whole message is one option of the only card awaiting an
    answer ("skip"), or names a card and an option ("2 skip"), answer it here, deterministically;
    (2) inject what needs attention, a few lines max."""
    try:
        text = user_message if isinstance(user_message, str) else ""
        conn = _db()
        try:
            at = store.now()
            notes = []
            awaiting = [] if _approval_waiting() else store.open_cards(conn, asked_only=True)
            targeted = re.fullmatch(r"\s*(?:card\s*)?(\d+)[\s:,]+(\S+)\s*", text, re.I)
            if targeted:  # "2 skip" / "card 2: skip" picks the card when several are waiting
                awaiting = [c for c in awaiting if c["id"] == int(targeted.group(1))]
                text = targeted.group(2)
            if len(awaiting) == 1 and len(text) <= 40:
                card = awaiting[0]
                choice = store.match_option(card["options"], text)
                if choice:
                    r = store.answer_card(conn, card["id"], choice, by="reply")
                    notes.append(f"The user's message answers card {card['id']} (\"{card['question']}\"): "
                                 f"{r['answer']}. It is recorded"
                                 + (f" and done: {r['result']}" if r["result"] else "")
                                 + ". Confirm in one short line.")
            lines = _attention_lines(conn, at)
            remembered = _memory_note(conn, session_id, bool(is_first_turn))
        finally:
            conn.close()
    except Exception:
        logger.exception("hyperactive pre_llm_call failed")
        return None
    if remembered:
        notes.insert(0, remembered)
    if lines:
        notes.append("Needs the user's attention (bring up only if relevant; answer cards with ha_card, "
                     "close commitments with ha_commit):\n" + "\n".join(lines))
    return {"context": "[hyperactive]\n" + "\n\n".join(notes)} if notes else None


# --- Telegram reactions (UNTESTED: written against hooks.md, no test bot yet) -----------------

YES_EMOJI = {"👍", "✅", "👌", "🙏", "❤", "❤️", "🔥"}
NO_EMOJI = {"👎", "❌"}


def on_platform_event(platform="", event_type="", payload=None, **_kw):
    """A reaction answers the most recently asked card: thumbs up = recommended, thumbs down = the
    other option of a two-option card. Hermes doesn't tell the pulse script which Telegram message
    id it delivered, so we can't match the exact message; we only act when one card was (re)asked
    in the last two card timeouts, and never on anything else."""
    if platform != "telegram" or event_type != "reaction" or not payload:
        return
    emojis = set(payload.get("emojis") or [])
    try:
        conn = _db()
        try:
            cfg = pulse.load_settings(_data_dir())
            window = 2 * store.parse_duration(cfg["card_timeout"])
            at = store.now()
            recent = [c for c in store.open_cards(conn, asked_only=True)
                      if at - store.parse_iso(c["reasked_at"] or c["asked_at"]) <= window]
            if len(recent) != 1:
                return
            card = recent[0]
            if emojis & YES_EMOJI:
                choice = card["recommended"]
            elif emojis & NO_EMOJI and len(card["options"]) == 2:
                choice = next(o for o in card["options"] if o != card["recommended"])
            else:
                return
            store.answer_card(conn, card["id"], choice, by="reaction")
        finally:
            conn.close()
    except Exception:
        logger.exception("hyperactive reaction handling failed")


# --- registration ------------------------------------------------------------------------------

def register(ctx):
    store.set_timezone(_hermes_timezone())
    hands_ctl = _make_hands(ctx)
    handlers = _make_handlers(ctx, hands_ctl)
    for schema in TOOLS:
        ctx.register_tool(name=schema["name"], toolset=PLUGIN, schema=schema, handler=_tool(handlers[schema["name"]]))
    for schema in hands_tools.SCHEMAS:
        ctx.register_tool(name=schema["name"], toolset=PLUGIN, schema=schema, handler=hands_ctl.handler(schema["name"]))
    ctx.register_hook("pre_tool_call", hands_ctl.pre_tool_call)
    ctx.register_hook("post_tool_call", hands_ctl.post_tool_call)

    def command(raw):
        return _command(ctx, handlers, raw)

    ctx.register_command("ha", command, description="hyperactive: goals, cards and proactive follow-ups",
                         args_hint="[answer|why|brief|decision|done|goal|followup|setup]")
    ctx.register_cli_command(name=PLUGIN, help="hyperactive goals, cards and proactive follow-ups",
                             setup_fn=_setup_cli,
                             handler_fn=_cli_handler(command))

    ctx.register_system_prompt_section("hyperactive.goals", _system_prompt_section, max_chars=4000)
    ctx.register_hook("pre_llm_call", pre_llm_call)
    ctx.register_hook("gateway_platform_event", on_platform_event)

    def heal(**_kw):
        # Only once the user has set hyperactive up (pulse.json exists): re-create a deleted shim or
        # job, and push changed settings to the job. Never creates a job for someone who never used it.
        if (_data_dir() / "pulse.json").exists():
            try:
                ensure_pulse(ctx)
            except Exception:
                logger.exception("hyperactive pulse self-heal failed")

    ctx.register_hook("on_session_start", heal)

    for child in sorted((_HERE / "skills").iterdir()):
        if (child / "SKILL.md").exists():
            ctx.register_skill(child.name, child / "SKILL.md")
