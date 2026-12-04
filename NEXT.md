# NEXT: what's left after v2 (Dec 4)

## Shipped in v2 (0.4.0)
- Hands over SSH: `ha_device_add/list/remove/check`, shell, files, screenshot, click, move, drag,
  scroll, type, key, AppleScript, open, clipboard, notify. Per-device levels (off/ask/on) for
  actions and for looks, both `ask` by default, through Hermes's approval prompt; audit log with
  secrets redacted.
- Layered memory (remember, recall, revise, forget, pin; fades unless used, linked or pinned; the
  strongest in context).
- People with birthdays and stay-in-touch intervals; notes; tasks for the user or the assistant;
  a light calendar with reminders.
- Background jobs, here or on a device, that wake the assistant with exit code and log tail.
- The wake job: finished jobs, the assistant's own due tasks, evening review, weekly review.
- Follow-up priorities: urgent / normal / fyi.

## Tested
- pytest: core, life, hands (fake SSH runner; a throwaway sshd on 127.0.0.1; GUI input on a
  private Xvfb display) and `register()` on a real Hermes v0.23.6.
- Approval through Hermes's real dispatch (`tools.calls.handle_function_call`), direct and through
  Tool Search's `tool_call` bridge: denied = nothing ran; approved = ran; both audited.
- `dev/demo.sh` against the stub model, all five moments.
- Not tested on a real Mac. The macOS scripts (screencapture, osascript, JXA CoreGraphics events,
  cliclick, pbcopy) are covered by script-level tests only.

## Ranked
1. **A real Mac pass.** Register a Mac, grant Screen Recording and Accessibility to
   `sshd-keygen-wrapper`, and walk every `ha_device_*` tool with and without `cliclick`. Watch:
   the JXA scroll (`CGEventCreateScrollWheelEvent2`), the pointer position without cliclick, and
   a second display.
2. **A real-model pass on v2.** One full `dev/demo.sh` with a real OpenAI-compatible model, plus a
   forced wake run with an ended job and an evening review, to judge the `wake` skill's prose.
3. **Telegram on a test bot.** Approval buttons for hands actions from the phone, plain replies
   and the 👍/👎 reaction path (still untested).
4. **Wayland pointer input** (ydotool needs a daemon and uinput access; maybe document only).
5. **Multi-display screenshots** (`display` argument; macOS `screencapture -D`, X11 per-monitor crop).
6. **Nice to have:**
   - Protected focus blocks (like quiet hours, for deep work).
   - `post_llm_call` to spot unrecorded commitments ("I'll send it Friday").
   - Calendar import from an `.ics` URL (read-only).
   - Memory recall by meaning (embeddings) when the store grows past a few hundred facts.

## Known limits (also in the plugin README)
- Screenshots cover the main display only.
- No pointer input on Wayland.
- A Telegram reaction can't be matched to the exact message (Hermes doesn't return the delivered
  message id to the pulse script); it answers the only card (re)asked within two timeouts.
- A running gateway keeps the plugin code it loaded; restart it after updating the plugin.
- A background job on this machine is detached from Hermes's process but not from its service
  manager: if Hermes runs under systemd with the default KillMode, restarting the service also
  stops running local jobs. Jobs on devices aren't affected.
