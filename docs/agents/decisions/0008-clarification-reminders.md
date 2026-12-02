# 0008. Clarification replies, reminders and no timeout

- Status: Accepted
- Date: 2026-12-02 (product decision by project owner)

## Context
The spec forbids posting identical clarification comments. The first version stayed silent when a reply didn't answer the questions, so the person got no response. The spec also says nothing about tasks that wait forever.

## Decision
1. **No timeout.** A task in `WAITING_FOR_CONTEXT` waits indefinitely. Only a trusted reply or an issue edit (webhook) resumes it.
2. **A reply that doesn't answer the questions** (the validator returns the same questions) gets a short "still waiting" note linking to the open questions, instead of repeating them. Different questions get a normal follow-up. Question sets are compared by `Clarification.questions_hash` (normalized).
3. **Reminders while nobody replies**, with exponential gaps: **1 day, then 2 days, then 4 days** after the previous Odin comment. That is at most **3 reminders**, configured by `ODIN_CLARIFICATION_REMINDER_DELAYS_HOURS` (default `[24, 48, 96]`). After the third, Odin waits silently.
4. Every Odin comment that asks for input (question or still-waiting note) **restarts** the series: `reminders_sent = 0` and `next_reminder_at = now + 1d`. Leaving `WAITING_FOR_CONTEXT` clears `next_reminder_at`.
5. A periodic job (part of the worker, not built yet) calls `due_reminder_tasks(now)` and then `send_reminder_if_due()` for each task. Due tasks are found through the indexed `Task.next_reminder_at`.

## Interpretation note
"Exponential retry 1d–2d–4d, max 3" has been read as reminders when there is **no reply**. Replies are always answered at once (point 2). If the intent was to also rate-limit responses to replies, point 2 needs revisiting.

## Consequences
- Each reminder and note carries `CLARIFICATION_MARKER`, so Odin never re-triggers itself.
- If the worker is down, overdue reminders are sent once when it comes back. They don't pile up, because only the next one is ever due.
