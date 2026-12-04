# hyperactive: design (v1 Nov 6, v2 Dec 4)

**What it is.** Most agents wait to be asked; hyperactive is a Hermes plugin that keeps a person's
objective tree (life > year > quarter > week), commitments and decisions, and then acts on its own
schedule: follow-ups, reminders, a daily brief, nudges on stalled goals and "tap cards". Every
proactive message names the goal it serves, and nothing irreversible is ever decided for the person.
v2 (section at the end) makes it a full chief of staff: memory, people, notes, tasks, a light
calendar, background jobs that wake it, evening and weekly reviews, and hands on the user's other
computers over SSH.

```
 user (Telegram / CLI / Desktop)                       Hermes core (unmodified)
   │  "I want to ship X by Fri"                       ┌──────────────────────────────┐
   ▼                                                  │ agent loop ── system prompt  │
 ┌────────────── hyperactive plugin ──────────────┐   │   ▲  "objective tree" section│
 │ tools: ha_goal_add  ha_followup  ha_status ... │◄──┤   │                          │
 │ /ha slash cmd · `hermes hyperactive` CLI       │   │ cron scheduler (gateway     │
 │ skill hyperactive:proactive                    │   │  ticker or `hermes cron     │
 │ store.py ──► plugin-data/hyperactive/*.db      │   │  tick`)                      │
 │   goals tasks commitments decisions people     │   │   │ every N min             │
 │   memories followups cards events(audit)       │   │   ▼                          │
 │ pulse.py (no LLM) ◄── scripts/hyperactive_pulse│◄──┤ job "hyperactive-pulse"      │
 │   due items -> stdout ───────────────────────────►│   no_agent, deliver=telegram │
 └────────────────────────────────────────────────┘   └──────────────────────────────┘
```

**Hermes mechanisms used (all public; verified on the scratch install unless marked)**
- `ctx.register_tool` ×6: `ha_goal_add`, `ha_followup`, `ha_card`, `ha_commit`, `ha_decide`,
  `ha_status`. By default, plugin tools sit behind Tool Search (`tool_search`/`tool_call`).
- `ctx.register_system_prompt_section("hyperactive.goals")`: the live goal tree, frozen per session.
- `ctx.register_command("ha")` + `ctx.register_cli_command("hyperactive")`, `ctx.register_skill`.
- `ctx.dispatch_tool("cronjob_manage", …)` keeps two recurring cron jobs in place, each fed by a
  shim the plugin writes to `HERMES_HOME/scripts/`. It also syncs schedule and deliver drift, and
  outside a session (CLI) it falls back to `hermes cron list/create/edit/remove`.
  - `hyperactive-pulse`: `no_agent=True`, `script=hyperactive_pulse.py`.
  - `hyperactive-brief`: agent mode at `brief_at`, `script=hyperactive_brief.py`,
    `skills=[hyperactive:brief]`. The script prints the day's facts. Empty output makes Hermes skip
    the model call.
- Hooks:
  - `pre_llm_call`: answers a card on a bare-option reply and injects due items.
  - `on_session_start`: self-heals the job and shim once set up.
  - `gateway_platform_event`: a Telegram reaction answers a card. *Written, untested: no bot yet.*
- `plugins.plugin_storage.plugin_data_dir` for SQLite, `ctx.get_config` + `config_schema`.
- *Not used:* `register_automation_blueprint`. A blueprint can't carry a pre-run script, so a
  blueprint brief would call the model every day even with nothing to say, and it would have to
  fetch its data through a tool. *Planned:* `post_llm_call` to spot new commitments such as "I'll
  send it Friday".
- Hermes's timezone (`hermes_time.get_timezone_name`) is written to `pulse.json`, so the cron
  scripts use it for local times and quiet hours.

**Decision: no MCP server.** Native plugin tools get Hermes approvals, hooks and catalog
capability checks for free, with no extra process. An MCP or plugin-RPC read API for other apps
can come later on top of the same `store.py`.

**Data model** (`plugin/store.py`, one SQLite file). `goals(parent_id, horizon, title, why,
status, last_moved_at, nudged_at)` · `tasks(goal_id, due_at, status)` · `commitments(goal_id,
direction i_owe|they_owe, person_id, what, due_at)` · `decisions(goal_id, choice, rationale,
review_at)` · `people(name, notes, last_contact_at)` · `memories(text, tags)` ·
`followups(goal_id, kind followup|reminder|nudge|brief, text, due_at, status)` ·
`cards(goal_id, question, options, recommended, stakes low|money|public|irreversible, action,
asked_at, reasked_at, held_at, answer, answered_by)` · `events(kind, goal_id, ref)`: an append-only
audit of every autonomous act, with its goal and cause, which `/ha why` reads. Rows without a
goal are filed under an "Inbox" goal.

**Proactive loop.** (1) Capture: the model records goals and commitments through tools and
schedules its own check-ins. (2) Pulse: a cron job runs every N minutes with **no LLM**. It
delivers due follow-ups, re-asks unanswered cards, and defers (never drops) anything inside quiet
hours. Empty output means silence. (3) Think: the daily brief is an agent-mode cron job. Its
script reads the store (`pulse.brief`, read-only) and the model writes the prose. Stale-goal
nudges and decision reviews stay in the LLM-free pulse. (4) Card rule (`store.card_action`):
ask, re-ask after 1h, and after another hour apply the recommendation **only if stakes=low**.
Money, public and irreversible cards get one hold notice, then wait for a human. "Apply" runs a
typed action that the plugin performs itself (`reschedule`, `schedule`, `goal_status`), never a tool
call. The rule is unit-tested and has run live through cron.

**In scope for v1:** goal tree, follow-ups and reminders, commitments both ways, decisions
with review dates, daily brief, stale-goal nudge, tap cards with the timeout rule, quiet hours,
Telegram delivery, README with disclosures, a clean `validate`, and the catalog PR.
**Out of scope:** calendar sync and protected blocks from a real calendar (config-only windows),
people/CRM depth, embeddings, a Desktop UI, MCP and multi-user.

**Demo, 3 moments (<90 s).**
1. *It listens and commits.* In Telegram: "I want the hackathon PR open by Tuesday." Hermes files
   it under "Win a hackathon prize (year)" and replies "I'll check in at 6 pm." Cut to
   `hermes cron list` showing the pulse.
2. *It speaks first.* The phone buzzes with nobody typing: "[goal: Ship catalog PR] Is the PR
   open? Yesterday you were blocked on screenshots." Then a quiet-hours message held overnight
   lands at 07:00.
3. *It knows its limits.* Two tap cards go unanswered. "Move gym to 7am? (low)" re-asks, then
   applies itself. "Pay the $40 domain renewal? (money)" stays held: "I won't decide money for you."

**Compatibility.** `requires_hermes >=0.21.7`. Tests, validate, pulse delivery and a brief run
pass on v0.21.7, v0.22.0, v0.22.7, v0.23.0 and 981791d (`.scratch/floor/`, one venv each).
`hermes cron create --catch-up` only exists from 0.22.7, so the plugin doesn't pass it.

**Dev setup.** `vendor/hermes-agent` is a read-only clone at 981791d. `.scratch/` holds a Python 3.14
venv with an editable install of a local clone (Hermes refuses wheel builds), `HERMES_HOME`
(`.scratch/env.sh`), and a stub model (`dev/stub_llm.py`). `dev/smoke.sh` runs the end-to-end test;
`dev/demo.sh` runs the 3 demo moments with 1-minute timings and prints what the phone shows. With
`DEMO_MODEL_URL/DEMO_MODEL/DEMO_MODEL_KEY_ENV` it uses a real OpenAI-compatible model instead. Its
key lives in the scratch `.env`. Gotcha: `hermes chat` may hand turns to an idle scratch gateway,
which keeps the plugin code it loaded, so stop scratch gateways after editing the plugin.

## v2: hands and the rest of a chief of staff (Dec 4)

**Goal.** Someone who installs Hermes and then this plugin gets a proactive chief of staff, not a
to-do list: it remembers them, keeps their people and plans, works in the background, reviews the
day and the week, and can act on their other computers. All of it under the same two v1 rules
(every message traces to a goal; money, public and irreversible calls wait for the person), plus
a third: it never touches a computer without the person's say-so.

**Hands over SSH (decided by Justin).** Users register machines: a name, `user@host[:port]`, an
optional identity file. Nothing is installed on the targets. Each operation is one
`ssh -T -o BatchMode=yes -o ControlMaster=auto -o ControlPersist=120 ... target /bin/sh -s` with a
small POSIX script on stdin (`plugin/hands.py`):
- *Why stdin:* typed text, file contents, AppleScript and clipboard data never appear in a
  process list on either machine (base64 into the `printf` builtin, or a heredoc), and the remote
  login shell (zsh, bash, fish) never parses our script: only `/bin/sh -s` is on the command line.
- *Auth:* the user's keys or agent; BatchMode means no password prompt ever. Unknown host keys
  fail with a plain "run ssh once yourself" (no trust-on-first-use).
- *OS detection* (`ha_device_check`): `uname`, `sw_vers`/`os-release`, which tools exist, and on
  Linux the graphical session (DISPLAY/WAYLAND_DISPLAY, XAUTHORITY and the D-Bus address are read
  from one of the user's session processes). It reports what is missing with install hints.
- *macOS:* `screencapture`, `osascript` (AppleScript, JXA, System Events keystrokes, CoreGraphics
  events), `pbcopy/pbpaste`, `open`; `cliclick` when present. Screen size in points comes from
  `NSScreen` through JXA, so Retina scale never reaches the model. TCC: processes started by sshd
  need Screen Recording and Accessibility granted to `sshd-keygen-wrapper`.
- *Linux:* X11 with `xdotool` + `scrot`/`maim`/`import`; Wayland with `grim`, `wl-clipboard`,
  `wtype` (no pointer input).
- *Screenshots* are scaled with Pillow (a Hermes dependency) so the long edge is at most 1568 px,
  and returned as Hermes's `_multimodal` tool result (the shape its computer-use tool uses), or as
  a saved file with `screenshots: file` for models that can't take images. (Hermes's own "can
  this model take images" check is private, so the plugin doesn't call it.) Click coordinates are
  in screenshot pixels; the device row keeps the mapping to input space.

**Approval.** Hermes plugins can escalate any tool call to the human gate: a `pre_tool_call` hook
returns `{"action": "approve", "message", "rule_key"}`, and Hermes asks through its normal flow
(CLI prompt, gateway buttons), failing closed on deny, timeout or error, and honoring
`approvals.cron_mode` (deny by default) in cron. The same mechanism exists back to v0.21.7, so the
floor didn't move. Verified on v0.23.6 through `tools.calls.handle_function_call`, both direct and
through Tool Search's `tool_call` bridge (which re-dispatches the real tool through the hook).
- Per device: `level` for actions and `read_level` for looks, each off/ask/on, both `ask` by
  default. `off` returns a `block` directive. Levels change only through `/ha device level`
  (typed by the user) or the CLI, which asks for a typed "yes" at a real terminal before raising
  a level to `on`, so the model can't raise its own permissions through Hermes's terminal tool.
- The hook records each call it saw (tool + canonical args + tool call id). The handler refuses an
  `ask` call the hook never saw, so a dispatch path that skipped the hook fails closed. When the
  gate blocks a call, Hermes fires `post_tool_call` with `status="blocked"`; the plugin removes that
  call's record (so it can't admit a later identical call) and audits it as "not approved".
  Handlers don't receive the tool call id, so they take the newest record for their exact args.
- `rule_key` is `hyperactive:<device>:<op>` (plus a hash of the command for shell/AppleScript), so
  Hermes's "session"/"always" answers have a sensible grain.
- Audit: `device_actions(at, device, tool, summary, decision, ok, exit_code, ms, result)`. The
  summary is built by one function that never includes `secret` text; the hook writes the row,
  the handler fills in the outcome. Denied calls stay as "asked, not run".

**Layered memory** (`plugin/memory.py`, the old `memories` table grown in place). A memory is one
claim with a kind (fact, preference, habit, context, lesson) and an importance 1-10. Strength =
importance/10 × 0.5^(days unused / half-life) × (1 + 0.25·ln(1+recalls)); half-life = 3·2^(imp/2)
days. A link to an active goal stops the decay; pinning makes it infinite. A daily pass archives
memories below 0.04 ("faded"). Revise writes a new row and archives the old as "superseded" (a
linked list both ways). Forget archives with the reason. The strongest 12 (pinned first, ≤1200
characters) go into `pre_llm_call` context on a session's first turn and again whenever that set
changes. Recall is word matching weighted by strength; no embeddings.

**People, notes, tasks, calendar** (`plugin/records.py`). People gain relation, birthday
(`YYYY-MM-DD`, or `--MM-DD` with no year) and `contact_every_days`; the brief and reviews list
upcoming birthdays and overdue contacts. Tasks gain priority, owner (user|assistant) and notes:
the pulse reminds the user of theirs; the assistant's own wake it. The calendar is the user's own
entries with one reminder before each (no sync).

**Background jobs** (`plugin/jobs.py`). A job is a folder (here under plugin-data, on a device
under `~/.cache/hyperactive/jobs/`) with run.sh, a wrapper, log, pid and exit. The wrapper writes
the exit code itself and has a watchdog that stops the process group at the timeout (exit 124).
Local jobs start with `start_new_session`; remote ones with `set -m; nohup ... &`, so the job
survives the SSH session. The pulse polls running jobs (one SSH call per remote job; an
unreachable device is retried next pulse) and records exit code and log tail.

**The wake job.** A third cron job, `hyperactive-wake`, agent mode, on the pulse schedule, script
`pulse.wake()`. It prints only when the model has something to do: jobs that ended, the
assistant's due tasks, or the evening review at `review_at` (a weekly review on
`weekly_review_day`), each once. Empty output skips the model call, as with the brief, so the
cost is zero on idle ticks. Skill `hyperactive:wake` says what to do with each; `[SILENT]` (Hermes
cron's no-delivery marker) when nothing needs the user. Quiet hours hold it.

**Attention.** `followups.priority`: `urgent` goes out in quiet hours and past the daily cap;
`fyi` never pushes on its own and is handed to the next brief or review (marked sent there), with
a 24-hour fallback through the pulse.

**Behavior guidance** lives in the skills (`proactive`, `brief`, `wake`, `hands`), the tool
descriptions and a ~1,100-character guide at the top of the system prompt section. It was written
for this plugin from scratch.

**Schema** v3, upgraded in place by `store.connect()` (new tables; `ALTER TABLE ADD COLUMN` for the
old ones), tested against a v2 database.

**Demo, v2 moments** (`dev/demo.sh` 4 and 5). 4: "remember I prefer messages before 9pm", then a
20-second background job; the pulse notices it ended and the wake job's model call reports it.
5: a throwaway sshd on 127.0.0.1 stands in for a laptop: `device add` checks it; at level `ask`
with nobody to approve, Hermes refuses the shell call; after the user raises the level at a
terminal, it runs; `device log` shows all three.

**Tests** (pytest): stdlib-only core and life tests; hands with a fake SSH runner (scripts,
quoting, secrets never in argv, policy, audit) and against a throwaway sshd on 127.0.0.1 with its
own host key and authorized_keys (shell, files, jobs), plus GUI input on a private Xvfb display
(`-noreset`: a bare Xvfb resets the pointer whenever its last client leaves) when Xvfb, xterm,
xdotool and scrot exist; and `register()` against a real Hermes `PluginManager`.

