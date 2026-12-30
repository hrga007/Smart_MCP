# Four daily routines in Codex

On explicit setup request, create these four standalone tasks in the desktop app's Scheduled interface for the current local project, in the user's local time. Each runs every day, including weekends. Keep the local project available. Respect any narrower user-approved scope. If mailbox access was declined, do not enable mail processing.

Inspect existing schedules first. Match each name and project, reuse identical tasks and preserve customizations. Ask before duplicating another workflow. Use native Codex scheduling only. Never edit internal automation files or register OS tasks. Verify active state, local target, prompt and time after approval. If local scheduling is unavailable, report the missing tasks and give their exact prompts for Scheduled → New task. Never claim they were created without verification.

## Daily Sync

RRULE:FREQ=DAILY;BYHOUR=7;BYMINUTE=30

> $smart-memory Use only smart_mcp. Follow references/presweep.md for yesterday's default Outlook Classic Inbox and Sent Items. Capture sourced changes and necessary attachments, then record coverage and gaps. Never send or draft mail.

## Knowledge Update

RRULE:FREQ=DAILY;BYHOUR=8;BYMINUTE=0

> $smart-memory Check the latest Daily Sync in smart_mcp using search_sessions(query="Daily Sync", recent=true) and review its evidence. Update project facts, decisions, deadlines and open questions only from verified sources. Preserve prior versions. If sync is incomplete or missing, flag the gap.

## Knowledge Maintenance

RRULE:FREQ=DAILY;BYHOUR=12;BYMINUTE=0

> $smart-memory Review smart_mcp duplicates, missing evidence, stale entries and failed document ingestion. Run routine topic maintenance. Report ambiguous merges and unresolved conflicts for review. Never delete or overwrite knowledge automatically.

## Learning Review

RRULE:FREQ=DAILY;BYHOUR=16;BYMINUTE=0

> $smart-memory Review smart_mcp lessons, explicit user corrections and verified draft edits. Propose reusable improvements with evidence. Never infer facts from style edits, apply skill changes or create drafts without approval.
