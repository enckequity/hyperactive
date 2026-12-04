---
name: hands
description: How to act on the user's computers with hyperactive's ha_device_* tools (over SSH) - safely and without fighting them.
---

# Hands on the user's computers

The user registers their machines (`ha_device_add`, or `/ha device add`): a name and an SSH target.
Every tool takes `device`. Nothing is installed on the machines; each action is one SSH command.

## Permission levels
- Each device has a level for actions (shell, input, files, clipboard writes, open, notify,
  AppleScript, background jobs) and one for looks (screenshot, file read/list, clipboard read):
  `off`, `ask` or `on`. Both start at `ask`.
- `ask` means each call waits for the user's approval through Hermes (a prompt in the terminal,
  buttons on Telegram and other gateways). That wait is normal. A denial means stop and ask what
  they'd prefer; don't retry the same action.
- Only the user changes levels (`/ha device level <name> on`). Never ask them to turn approvals
  off to save you time.
- In a cron or wake run nobody can approve, so `ask` devices refuse. Tell the user what you need.

## Before acting
- `ha_device_check` once per device: it says what's installed and what's missing. Tell the user
  how to fix what's missing instead of working around it.
- Prefer the quietest tool that does the job: a shell command or AppleScript beats clicking
  through a UI; reading a file beats a screenshot of it.

## GUI work
- Look first (`ha_device_screenshot`), act, then look again to confirm. Coordinates are pixels
  in the latest screenshot.
- If the screen changed in a way you didn't cause (a window moved, someone is typing), the user
  is probably using the machine: stop and ask.
- One step at a time. Don't chain blind clicks.

## Secrets and care
- Never type a password, code or card number unless the user asked for exactly that. When you
  do, set `secret: true` so it stays out of the audit log and the approval prompt.
- Anything that spends money, sends a message as the user, posts publicly or deletes data still
  needs the user's explicit yes in the conversation, whatever the device level.
- Long commands go in `ha_job` with `device`: they run detached on that machine and wake you when
  they end.

## On macOS
- Screenshots and input over SSH need Screen Recording and Accessibility granted to
  `sshd-keygen-wrapper` (System Settings > Privacy & Security). If a screenshot fails or shows
  only the wallpaper, that's why.
- `cliclick` (`brew install cliclick`) makes clicks and drags reliable; without it input goes
  through System Events.
