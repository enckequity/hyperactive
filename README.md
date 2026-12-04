# hyperactive

**Hermes, but it texts you first.**

![hyperactive](docs/media/banner.png)

A plugin for [Hermes Agent](https://github.com/NousResearch/hermes-agent) that turns it into a
chief of staff: it keeps the picture, moves things forward between conversations, and speaks up
when something needs you.

- Keeps your goals (life > year > quarter > week), the promises you've made and the ones owed to
  you, decisions with review dates, tasks, people, notes and a light calendar.
- Remembers what matters about you. Memories fade when unused, stay while they're tied to a live
  goal, and the strongest ones are in context every conversation.
- Speaks first on Hermes's own cron: a morning brief, an evening review, a weekly review on
  Sundays, check-ins, reminders, decision reviews, birthdays and people you meant to call.
- Runs long work in the background and wakes itself up when it ends.
- Has hands on your other computers over plain SSH: shell, files, screenshots, mouse, keyboard,
  clipboard, AppleScript. Nothing to install on them, and every action waits for your approval
  unless you say otherwise.
- Asks quick yes/no "tap cards" with a recommended answer. Low-stakes ones are applied if you don't
  reply; money, public and irreversible calls always wait for you.
- Every message names the goal it serves, and `/ha why` explains it.

```bash
hermes plugins install hyperactive
hermes plugins enable hyperactive
```

Setup, settings and commands: [plugin/README.md](plugin/README.md).

---

## Development

A Hermes Agent plugin: **Hermes, but it texts you first.** The plugin itself, and its user README,
live in [`plugin/`](plugin/README.md). That directory is what the catalog installs
(`subdir: plugin`).

```
plugin/     the plugin: __init__.py (tools, /ha, hooks), store.py (SQLite), pulse.py (cron scripts),
            memory.py, records.py (people, notes, tasks, calendar), hands.py + hands_tools.py (SSH),
            jobs.py (background jobs), skills/ (proactive, brief, wake, hands)
tests/      pytest: stdlib-only core, hands with a fake SSH runner and against a throwaway sshd
            (+ Xvfb for GUI input when installed), register() against a real Hermes
dev/        stub_llm.py (scripted fake model, no API key), smoke.sh, demo.sh, media.py (catalog images)
docs/media/ catalog image (2:1) and screenshots, rendered by dev/media.py from dev/media.json
catalog/    catalog entry for NousResearch/hermes-agent plugin-catalog/, pin.sh, PR.md (draft PR text)
DESIGN.md   design and the demo moments; NEXT.md: what's left
```

Development uses an isolated scratch Hermes, never `~/.hermes`. Setup is described under "Dev setup"
in DESIGN.md.

```bash
. .scratch/env.sh
python -m pytest -q tests
hermes plugins validate plugin --install-deps
dev/demo.sh          # the demo moments with 1-minute timings against the stub model
# or against a real OpenAI-compatible model (key in the scratch .env, never here):
DEMO_MODEL_URL=https://host/v1 DEMO_MODEL=name DEMO_MODEL_KEY_ENV=VAR dev/demo.sh
```

Repo: https://github.com/justin06lee/hyperactive. MIT licensed, by Justin.
