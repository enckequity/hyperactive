# hyperactive

**Hermes, but it texts you first.**

Most agents wait to be asked. hyperactive makes Hermes act like a chief of staff. It keeps your
goals (life > year > quarter > week), the promises you've made and the ones owed to you, the
decisions you want to revisit, your tasks, the people in your life, your notes and a light
calendar. It remembers what matters about you. Then it speaks up on its own schedule: a morning
brief, an evening review, a weekly review, check-ins, reminders, decision reviews, birthdays,
people you meant to call, a nudge when a goal stalls, and small yes/no "tap cards" it can settle
for you. It runs long work in the background and wakes itself up when it ends, and it can act on
your other computers over SSH.

Three rules make it safe to leave running:

- **Every message names the goal it serves.** `/ha why` explains any message: what caused it and
  which goals it traces up to.
- **It never decides money, public or irreversible things for you.** An unanswered card is asked
  again after an hour. If it's low stakes, the recommendation is applied an hour after that. Anything
  else waits for you, however long that takes.
- **It never touches your computers without asking.** Each action on a device goes through
  Hermes's approval prompt until you choose otherwise for that device, and every action is logged.

```
Move gym to 7am tomorrow?  yes / no
I'd go with yes. If I don't hear back, I'll do that in 2h.
Reply yes or no.
goal: Stay fit (quarter) · card 3
```

## Quickstart

```bash
hermes plugins install hyperactive        # from the catalog
hermes plugins enable hyperactive
hermes config set plugins.entries.hyperactive.settings.deliver telegram   # or origin, local, ...
hermes config set plugins.entries.hyperactive.settings.quiet_hours 22:00-07:00
hermes hyperactive setup                  # optional: the first scheduled item does this too
```

Then talk to Hermes as usual: "I want the hackathon PR open by Tuesday", "I'll send Sam the deck
Friday", "We're going with SQLite, let's revisit in a month", "Ana's birthday is March 3, I want to
call her every couple of weeks", "run the test suite on my laptop and tell me when it's done".
Hermes files these and schedules its own check-ins. A gateway (`hermes gateway`) has to be
running for cron to fire.

### Your other computers (hands)

hyperactive reaches your machines with plain SSH, using your own keys or agent. Nothing is
installed on them and passwords are never used.

```bash
hermes hyperactive device add laptop me@laptop.local        # or me@host:2222, --key PATH
hermes hyperactive device check laptop                       # OS, what works, what's missing
```

- The machine needs an SSH server you can already log in to with a key (`ssh me@laptop.local`
  works without a password prompt). On a Mac: System Settings > General > Sharing > Remote Login.
- **macOS:** screenshots and input over SSH need Screen Recording and Accessibility for
  `sshd-keygen-wrapper` (System Settings > Privacy & Security). `brew install cliclick` makes
  clicks and drags more reliable; without it, input goes through System Events.
- **Linux:** an X11 desktop session with `xdotool` and `scrot` (or `maim`/ImageMagick) for input
  and screenshots, `xclip` for the clipboard, `notify-send` for notifications. On Wayland,
  screenshots (`grim`), clipboard (`wl-clipboard`) and typing (`wtype`) work; pointer input doesn't.
  `check` tells you what's missing and how to install it.

Each device has two levels, both `ask` by default:

| Level | Covers | off | ask | on |
|---|---|---|---|---|
| actions | shell, file writes, click, move, drag, scroll, type, keys, AppleScript, open, clipboard writes, notifications, background jobs | refused | Hermes asks you each time | runs |
| looks | screenshot, file read and list, clipboard read | refused | Hermes asks you each time | runs |

`ask` uses Hermes's own approval prompt: in the terminal, or as buttons on Telegram and other
gateways. Hermes's "allow for this session" and "always" answers apply per device and kind of
action (shell commands and scripts: per exact command). Cron and other unattended runs can't be
approved, so `ask` devices refuse there (Hermes's `approvals.cron_mode`, `deny` by default).
Only you change levels; no tool can:

```bash
/ha device level laptop on            # in chat, or `hermes hyperactive device level ...` in a terminal
/ha device read-level laptop on       # screenshots etc. without asking
/ha device log laptop                 # every action: what, how it was decided, how it ended
```

Typed text and clipboard writes marked `secret` never appear in the audit log or the approval
prompt. The model still sees what it typed, so only ask it to type secrets you'd show it anyway.

## What it adds to Hermes

| Tool | Does |
|------|------|
| `ha_goal_add` | Adds a goal to the tree, optionally with a check-in. |
| `ha_followup` | Schedules something to say later. Priority `urgent` (past quiet hours), `normal`, or `fyi` (rides along in the next brief or review). |
| `ha_card` | Asks a quick question with a recommended answer, or records the answer. |
| `ha_commit` | Tracks a promise either way: `i_owe` or `they_owe`, with a due date. |
| `ha_decide` | Records a decision, its rationale and a review date. |
| `ha_status` | Shows the tree and everything tracked or scheduled. |
| `ha_remember` `ha_recall` `ha_revise` `ha_forget` `ha_pin` | Memory: one fact each, importance 1-10. |
| `ha_person` | People: relation, notes, birthday, how often to stay in touch. |
| `ha_note` | Notes with tags and search. |
| `ha_task` | Tasks under goals, owned by you or by the assistant. |
| `ha_event` | Your own calendar entries, with a reminder before each. |
| `ha_job` | Background jobs, here or on a device, that wake the assistant when they end. |
| `ha_device_add` `_list` `_remove` `_check` | Register and check your computers. |
| `ha_device_shell` `_file_read` `_file_write` `_file_list` | Shell and files on a device. |
| `ha_device_screenshot` `_click` `_move` `_drag` `_scroll` `_type` `_key` | See and drive the screen. |
| `ha_device_applescript` `_open` `_clipboard_read` `_clipboard_write` `_notify` | The rest. |

`/ha` (also available as `hermes hyperactive …`):

```
/ha                          goals, cards, commitments, tasks, calendar, jobs, devices, schedule
/ha answer <card> <option>   answer a tap card (a plain reply like "yes" or "2 skip" works too)
/ha why [event]              why hyperactive sent its last message
/ha brief                    the data today's brief is written from
/ha decision <id> keep|revise [new choice]
/ha done <commitment>        close a commitment
/ha goal <horizon> <title> [--parent N] [--why '...'] [--follow-up 'in 2h']
/ha followup <goal> <when> <text>
/ha memory [query] | /ha forget <id> <reason> | /ha pin <id> | /ha unpin <id>
/ha people | /ha tasks | /ha notes [query] | /ha jobs
/ha device [add|check|remove|level|read-level|log] ...
/ha setup | /ha uninstall
```

## How it works

- **Pulse.** One Hermes cron job, `hyperactive-pulse`, runs a small script every few minutes
  (`no_agent`, so no model call). It prints what is due, and Hermes delivers that to your
  `deliver` target. An empty run sends nothing. It also notices background jobs that ended, and
  once a day lets weak memories fade.
- **Wake.** A second job, `hyperactive-wake`, runs on the same schedule in agent mode. Its script
  prints only when something needs thinking: a background job ended (exit code and log tail),
  one of the assistant's own tasks came due, or it's time for the evening review (`review_at`)
  or, on `weekly_review_day`, the weekly review. When it prints nothing, Hermes skips the model
  call, so an idle day costs nothing.
- **Morning brief.** A third job, `hyperactive-brief`, runs at `brief_at` in agent mode, written
  from today's facts (cards, calendar, tasks, promises, reviews, birthdays and overdue contacts,
  stalled and week goals) with the `hyperactive:brief` skill. Skipped when there is nothing to brief.
- **Attention.** Quiet hours hold messages back; they are never dropped. `urgent` follow-ups are
  the only exception. `fyi` items never buzz on their own: they ride along in the next brief or
  review (or go out after 24 hours if there is none). `max_messages_per_day` caps the rest.
- **Memory.** Each memory has an importance. Unused, it fades (importance 2 halves in about 6
  days, importance 9 in about 2 months). Recalling it renews it; a link to an active goal holds
  it; pinning keeps it forever. Faded memories are archived, not deleted. Revising keeps the old
  version as history. The strongest dozen are added to the first turn of each conversation, and
  again when they change.
- **Tap cards.** `ask → re-ask after card_timeout → apply` only when `stakes: low`. Money,
  public and irreversible cards get one "still yours to decide" notice, then silence. "Apply"
  means the plugin runs a typed action itself (move a reminder, schedule a follow-up, set a goal's
  status). It never makes an arbitrary tool call.
- **Background jobs.** `ha_job` starts a command detached, on this machine or on a device, in a
  folder of its own (`plugin-data/hyperactive/jobs/` here, `~/.cache/hyperactive/jobs/` on a
  device) with its log and exit code. A timeout (default 2 hours) stops it. A local job runs on
  the host, not in Hermes's terminal sandbox, with a scrubbed environment (PATH, HOME, USER,
  LOGNAME, LANG, LC_ALL, LC_CTYPE, SHELL, TMPDIR, TERM only), so provider API keys never reach it.
- **Context.** The goal tree, your devices and a short guide go in the system prompt. A few lines
  about due cards, commitments and reviews are added to each turn.
- **Stale goals.** A week goal with no activity for `stale_after` (a quarter goal: 4× that) gets
  one nudge, and only one, until it moves again.

## Settings

| Key | Default | |
|-----|---------|--|
| `pulse_every` | `every 5m` | Pulse and wake schedule. |
| `deliver` | `origin` | Where proactive messages go (Hermes cron `deliver` grammar). |
| `quiet_hours` | empty | Local window, e.g. `22:00-07:00`. |
| `card_timeout` | `1h` | Re-ask after this; apply low-stakes cards after twice this. |
| `stale_after` | `3d` | Stillness before a week goal gets a nudge. |
| `max_items` | `5` | Most items in one message. |
| `max_messages_per_day` | `4` | Most pulse messages per local day; `0` is no cap. Urgent ones ignore it. |
| `brief_at` | `08:00` | Local time of the morning brief. Empty turns it off. |
| `review_at` | `21:00` | Local time of the evening review. Empty turns reviews off. |
| `weekly_review_day` | `sun` | The evening review is a weekly review on this day. Empty: evening only. |
| `local_jobs` | `ask` | Background jobs on the machine Hermes runs on: `off`, `ask` or `on`. |
| `screenshots` | `image` | `image`: device screenshots go to the model as images. `file`: saved, with the path returned, for models that can't take images. |

Local times follow Hermes's `timezone` setting (or `HERMES_TIMEZONE`), else the machine's.
Settings changes reach the cron jobs at the next session start or `hermes hyperactive setup`.

## Disclosure

- **Files.** Its data is in `HERMES_HOME/plugin-data/hyperactive/`: one SQLite file, `pulse.json`,
  the last 20 screenshots (`shots/`) and background job folders (`jobs/`). The first time
  something is scheduled, or on `setup`, it writes three 4-line shims to `HERMES_HOME/scripts/`
  (`hyperactive_pulse.py`, `hyperactive_wake.py`, `hyperactive_brief.py`), because Hermes cron
  only runs scripts from there. On a device, it writes only what you ask it to, plus background
  job folders under `~/.cache/hyperactive/jobs/`.
- **Background work.** Three recurring Hermes cron jobs: `hyperactive-pulse` (no-agent),
  `hyperactive-wake` (agent mode, model called only when its script prints something) and, unless
  `brief_at` is empty, `hyperactive-brief` (agent mode, once a day). Once set up, it re-creates a
  missing job or shim and syncs settings at session start. `hermes hyperactive uninstall` removes
  the jobs and shims and leaves your data in place. Background jobs you start run detached until
  they end or time out.
- **Model calls.** Only through Hermes's cron with your configured model: the morning brief (at
  most once a day), and the wake job when a background job ended, an assistant task came due, or
  a review is due. Each is skipped when there is nothing to say.
- **Network and subprocesses.** It makes no network calls of its own except SSH to devices you
  registered, run with your SSH client and keys (`BatchMode`, connection reuse through a control
  socket in a private temp folder, timeouts). It runs background jobs you start. From the
  `hermes hyperactive` CLI only, it runs `hermes cron list/create/edit/remove`.
- **Hooks.**
  - `pre_llm_call` adds memories and a few lines of context to your turns. When your whole
    message is a card option, it records that answer.
  - `pre_tool_call` puts its own device and job tools behind Hermes's approval prompt (or blocks
    them when a device is `off`). It ignores every other tool.
  - `post_tool_call` notes when Hermes blocked one of those calls, for the audit log. It ignores
    every other tool.
  - `on_session_start` runs the self-heal.
  - `gateway_platform_event` reads Telegram reactions to answer cards.
- **Autonomy.** A low-stakes tap card can be applied without you after two unanswered asks; it
  can only move or schedule hyperactive's own reminders or change a goal's status. Device actions
  and background jobs run without asking only on devices (or `local_jobs`) you set to `on`.
- **None of these.** No telemetry, no secrets stored (SSH auth is your keys or agent), no
  dependencies beyond Hermes (Pillow, which Hermes ships, scales screenshots).

## Known limits

- Screenshots cover the main display only.
- Pointer input on Wayland isn't supported (X11 and macOS are).
- The macOS input paths without `cliclick` (System Events and CoreGraphics through `osascript`)
  have been tested less than the Linux ones.
- Telegram reactions can't be matched to the exact message, because Hermes doesn't tell the
  pulse script the id of the message it delivered. A reaction answers the only card asked in the
  last two timeouts. This path hasn't been tested against a live bot yet.
- By default, Hermes puts plugin tools behind Tool Search, so the model reaches `ha_*` through
  `tool_search`. Approvals work the same on that path.
- After the plugin changes, restart the gateway: a running gateway keeps the code it loaded.

MIT licensed.
