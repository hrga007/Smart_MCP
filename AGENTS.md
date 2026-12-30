# Smart MCP installation for AI agents

Tijekom instalacije odgovaraj na hrvatskom jeziku, osim ako korisnik zatraži drugi jezik.

These steps apply only when the user asks for an installation. For code review, testing or development keep the user's real mailbox, Codex settings and schedules unchanged.

1. In Codex desktop on Windows, read [.agents/skills/smart-mcp-setup/SKILL.md](.agents/skills/smart-mcp-setup/SKILL.md) and perform the installation and verification there. Use the signed-in user's local profile, without collecting credentials.
2. For the [offline trial](PROBNI_RAD.md) skip Outlook access, import and scheduling. For full setup follow [first run](skills/smart/references/first-run.md) for a bounded, approved import. Never put mail, logs, databases or user configuration in Git.
3. Create and verify only the two [daily Codex tasks](skills/smart/references/scheduling.md). Preserve unrelated projects and tasks. Confirm actual outcomes and flag missing access, approvals or a required application restart.
4. For maintenance, run `python -X utf8 -m unittest discover -s tests -v` in a Windows environment with the repository dependencies. Tests are isolated. Never use live mail to test writes.
