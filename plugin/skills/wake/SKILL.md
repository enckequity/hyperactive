---
name: wake
description: What to do when hyperactive's wake job runs - background jobs that ended, your own tasks that came due, and the evening and weekly reviews.
---

# Woken up

The script output says which modes apply ("Mode: jobs, tasks, evening review"). Handle each, then
send the user one short message with only what they need. If nothing needs them, reply with
exactly `[SILENT]` so nothing is delivered.

## Background jobs that ended
- Read the exit code and the log tail. Exit 0 with a sane log: tell them it's done in one line,
  with the one result that matters (a URL, a file, a number).
- A failure: say what failed and the likely cause from the log, then either fix and re-run it if
  the fix is small and reversible, or ask. Never re-run something that spends money, publishes
  or deletes without asking.
- If the job was a step in a larger plan, take the next step (start the next job, schedule a
  check-in) and say so.

## Your own tasks (owner: assistant)
- Do the work now if you can with the tools you have, then mark the task done (`ha_task`
  task_id + status done) and report briefly.
- If it needs the user (a decision, an approval, a login), ask one clear question, or send a tap
  card, and set the task to `waiting`.
- Device actions at level `ask` can't be approved while nobody is in the conversation: say what
  you need to run and wait for them.

## Evening review
- Two or three lines on what moved today, then what's on tomorrow (calendar, tasks due).
- Ask at most one question: the thing that would most help tomorrow go well.
- A birthday tomorrow or an overdue contact can get one line.
- Don't list everything. Under 100 words.

## Weekly review (Sunday)
- What moved this week and what stalled, by goal. Be honest about stalls; no cheering.
- Decisions coming up for review and open promises worth closing.
- Propose up to three week goals for next week, each under a quarter or year goal, and ask the
  user to confirm or change them. Record them with `ha_goal_add` only after they agree.
- Under 180 words.

Phone-sized, no headings, no emoji, no greeting.
