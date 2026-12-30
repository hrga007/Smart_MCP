# Two daily presweeps in Codex

On explicit setup request, create two standalone tasks in the desktop app's Scheduled interface. Use the same local project, the user's local time and all seven days of the week. Respect the approved mailbox scope. Do not enable the tasks if access was declined.

Inspect existing schedules first. When upgrading an existing Smart MCP task, replace the old $smart-memory invocation with $smart in place. Preserve user-defined timing and scope. Reuse identical tasks and preserve customizations. For an authorized upgrade from Daily Sync, Knowledge Update, Knowledge Maintenance and Learning Review, identify only Smart MCP tasks in this project. Replace the old schedule with the pair below. Pause superseded tasks only after verifying the new pair. If ownership or permission is unclear, ask before enabling duplicates. Leave unrelated tasks alone.

Use native Codex scheduling only. Never edit internal automation files or register OS tasks. Verify the active state, project, time and prompt of each task. If scheduling is unavailable, report the pending work and give the user these prompts for Scheduled → New task.

## Morning Presweep

RRULE:FREQ=DAILY;BYHOUR=7;BYMINUTE=30

> $smart Odgovaraj na hrvatskom osim ako korisnik zatraži drugi jezik. Use only smart_mcp. Start with get_briefing(topic="Morning Presweep"). Follow references/presweep.md and references/organization.md for all four phases using the shared window. Finish with today's priorities, deadlines, decisions needed and any gaps. Never create drafts or send mail.

## Evening Presweep

RRULE:FREQ=DAILY;BYHOUR=16;BYMINUTE=0

> $smart Odgovaraj na hrvatskom osim ako korisnik zatraži drugi jezik. Use only smart_mcp. Start with get_briefing(topic="Evening Presweep"). Follow references/presweep.md and references/organization.md for all four phases using the shared window. Focus on sent replies, changes to assignments and verified draft edits. Report outstanding work and any gaps. Never create drafts or send mail.
