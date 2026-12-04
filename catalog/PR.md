<!-- PR text for NousResearch/hermes-agent: update plugin-catalog/hyperactive.yaml to v0.4.0.
     Title: chore(plugin-catalog): bump hyperactive to 0.4.0 (SHORT_SHA)
     Before opening: push, catalog/pin.sh <sha>, run scripts/validate_plugin_catalog.py. -->

## What does this PR do?

Moves the hyperactive pin from 4f5f5f3 (0.3.0) to SHORT_SHA (0.4.0) and updates the entry's
description, capabilities and known issues to match. It replaces #164014, which only moved the pin
to 0755329.

What changed in the plugin:

- New tools for acting on the user's other computers over SSH (`ha_device_*`): shell, files,
  screenshots, mouse, keyboard, clipboard, AppleScript, open, notify. The user registers each
  machine (`user@host`); nothing is installed on it, and SSH runs in BatchMode with the user's own
  keys.
- Each device has an off/ask/on level for actions and another for read-only looks, both `ask` by
  default. `ask` goes through Hermes's own approval prompt: the plugin's new `pre_tool_call` hook
  returns `{"action": "approve"}` for its device and job tools only. Levels can only be changed by
  the user. Every device action is logged in the plugin's database, with text marked secret left out.
- Memory (remember, recall, revise, forget, pin) that fades when unused; people, notes, tasks and
  a light calendar; background jobs that report back when they end; evening and weekly reviews;
  urgent/normal/fyi priorities.
- A third cron job, `hyperactive-wake` (agent mode, on the pulse schedule). Its script prints only
  when there is something for the model to do (a background job ended, one of the assistant's own
  tasks came due, a review is due). When it prints nothing, Hermes skips the model call.

## Type of Change

- [x] Catalog entry update only.

## Disclosure changes

- **Background work:** three cron jobs instead of two (`hyperactive-wake` is new, see above).
  Background jobs the user approves run detached until they end or time out.
- **Model calls:** the morning brief (at most once a day) and the wake job when its script printed
  something. Both go through Hermes's cron with the configured model.
- **Network:** SSH to devices the user registered, nothing else.
- **Files:** a third 4-line shim in `HERMES_HOME/scripts/`; the last 20 screenshots and local job
  folders in `plugin-data/hyperactive/`; on a device, job folders under `~/.cache/hyperactive/jobs/`.
- **Hooks:** `pre_tool_call` and `post_tool_call` are new. `pre_tool_call` returns a directive only
  for the plugin's own `ha_device_*` and `ha_job` tools and never raises; on its own error it blocks
  those tools only. `post_tool_call` only records, in the plugin's audit log, that Hermes blocked
  one of those calls.

## How to Test

1. `hermes plugins install hyperactive && hermes plugins enable hyperactive`, then
   `hermes hyperactive setup`. `hermes cron list` shows `hyperactive-pulse`, `hyperactive-wake`
   and `hyperactive-brief`.
2. `hermes hyperactive device add laptop you@host` with a host you can already reach over SSH by
   key. The command prints the OS and what is missing on it.
3. In a chat, ask Hermes to run `uname -a` on the laptop. Hermes asks for approval before it runs.
   `hermes hyperactive device log` shows the action and the decision.

## Checks run

- `python scripts/validate_plugin_catalog.py plugin-catalog/hyperactive.yaml`: OK.
- `hermes plugins validate plugin --install-deps`: passed on v0.23.6. The floor stays `>=0.21.7`:
  the `approve` directive and the plugin APIs used are present back to v0.21.7.
- The plugin's tests (TEST_COUNT) pass on v0.23.6. They include SSH against a throwaway sshd on
  127.0.0.1 and mouse and keyboard input on a private Xvfb display.
- The approval path was checked through `tools.calls.handle_function_call`, both direct and through
  Tool Search's `tool_call`: a denied call doesn't run, an approved one does, and both are logged.

## Known issues

Listed in `known_issues`: Telegram reactions answer the most recently asked card only. Screenshots
cover the main display only, and there is no pointer input on Wayland. The macOS paths have
script-level tests but haven't been run on a real Mac yet.
