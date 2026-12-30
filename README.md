# Smart MCP

Smart MCP gives Codex a searchable project memory backed by local documents and Outlook Classic. Its 65 tools cover correspondence, evidence, decisions, open questions, semantic retrieval and learning from explicit corrections. The same [SMaRT skill](skills/smart/SKILL.md) works across professions. It starts with an empty database and responds in Croatian by default. Ask for another language whenever needed.

Smart MCP has no activation key, billing service or subscription. Access to Codex and Outlook is separate. Outlook Classic for Windows is the only mailbox connector.

## SMaRT in Codex

The desktop display name is **SMaRT**. Its technical name is `smart`, so the optional manual invocation is `$smart`. The installer adds a [short instruction block](smart_guidance.py) to the user's `$CODEX_HOME/AGENTS.md` (normally `~/.codex/AGENTS.md`). If a nonempty `AGENTS.override.md` takes precedence, it receives the same block. Existing instructions stay in place with a backup beside each changed file. Reinstalling does not duplicate the block.

The instruction asks Codex to use SMaRT at the start of each new work session and reuse the session ID. It defaults to Croatian, including scheduled reports. Ask for another language or ask to skip SMaRT at any time. Mail and document access remain limited to the task or an approved schedule. These settings apply to local Codex, independently of ChatGPT web memory.

After restarting, open a fresh chat and ask **Koji su otvoreni zadaci u ovom projektu?** Check for a single `get_briefing` call and a Croatian response. Project instructions and available tools can affect how Codex responds.

## People, responsibilities and procedures

SMaRT uses [organizational knowledge instructions](skills/smart/references/organization.md) during initial import, both presweeps and ordinary work. It records sourced business contacts, reporting lines, day-to-day responsibilities, process steps, decisions and role changes. It reconstructs a hierarchy from stored facts and topic histories on request. Coverage depends on the approved sources. A job title alone cannot prove signing authority.

For a first evaluation, follow the [six-site test in Croatian](PROBNI_RAD.md). It uses fictional information and requires no access to real mail.

## Install with a Codex agent

Download **Code → Download ZIP**, extract it to a permanent local folder, then open the folder as a local project in Codex desktop. Include the hidden `.agents` folder. Give the agent this request in the project chat.

> Read AGENTS.md and run $smart-mcp-setup. Install Smart MCP and all dependencies, verify the 65 tools and the local Outlook Classic connection, confirm the initial mailbox scope with me, import the approved knowledge and create both daily local Codex tasks. Report each check separately.

Ista uputa na hrvatskom

> Pročitaj AGENTS.md i pokreni $smart-mcp-setup. Instaliraj Smart MCP i sve ovisnosti. Provjeri svih 65 alata i vezu s lokalnim Outlookom Classic. Sa mnom potvrdi opseg prvog pregleda pošte, prikupi znanje i postavi jutarnji i večernji presweep u Codexu. Izvijesti me o rezultatu svake provjere.

### What the agent does

1. Follows the [installation instructions](.agents/skills/smart-mcp-setup/SKILL.md) on Windows with an existing Outlook Classic profile and signed-in Codex desktop. It installs the per-user Python environment, dependencies and local search model, configures the MCP server over standard input/output, installs the skill and checks OCR.
2. Runs isolated tests for all 65 tools, including synthetic Outlook responses and expected rejections for unsafe writes. It checks the installed server, skill coverage and local embedding model, then tests live Outlook folder access via MAPI without reading message bodies.
3. Follows the [first-run guide](skills/smart/references/first-run.md). The suggested starting scope is the last seven complete local days from the default Inbox and Sent Items. The agent checks existing knowledge, records relevant decisions and responsibilities with sources, indexes useful attachments and reports missing coverage.
4. Requests two [native Codex schedules](skills/smart/references/scheduling.md) and checks their actual status. Approve app prompts as needed. If Codex needs a restart to see the new tools, reopen the same project and say `$smart complete setup`.

Running `Install.cmd` alone installs only the runtime and skill. A Codex session handles the import and schedules. The installer does not run mailbox jobs in the background.

## Daily routines

| Local time | Task | Work |
| --- | --- | --- |
| 07:30 | Morning Presweep | Catch up on incoming and sent mail, refresh project knowledge, check quality and review lessons. Summarize priorities, deadlines and open questions. |
| 16:00 | Evening Presweep | Process changes since the last successful run, update assignments, check duplicates and review verified draft edits. Summarize outstanding work. |

Both tasks follow [one procedure](skills/smart/references/presweep.md) and share a checkpoint. Only a complete report advances it. The next run includes missed time after an interruption or days offline. Each run stops at its starting minute. Later messages belong to the next run.

The installer migrates the previously managed `smart-memory` folder to `smart`. For upgrades, follow the [schedule migration instructions](skills/smart/references/scheduling.md) to avoid duplicate jobs. Updating this repository alone leaves existing Codex schedules unchanged.

Times are defaults for all seven days. Use Scheduled in the desktop app to adjust or pause them. The computer must be awake, the app running and the local project accessible. The MCP server responds to Codex calls. It does not poll mail on its own. If desktop scheduling is unavailable, the agent reports the pending steps instead of installing another scheduler.

## Data and controls

- The installed application lives under `%LOCALAPPDATA%\SmartMCP`. Local SQLite databases, the document corpus, extracted attachment files, audit logs, model cache and exports are separate from this repository. Protect the Windows account and storage accordingly.
- The server can read local mailbox contents and save drafts. It has no send tool. The scheduled prompts prohibit drafts and sending. Codex processes retrieved content, so only connect a mailbox and documents that you are authorized to use with it.
- Configuration uses `$CODEX_HOME/config.toml` or `~/.codex/config.toml` and `~/.agents/skills/smart`. The installer backs up an existing Codex configuration before adding its entry. It preserves conflicting settings and edited skill files. Review any proposed updates in the installed `updates` folder.
- Search combines local full-text retrieval with multilingual embeddings. If model download fails, keyword search remains available. Scanned documents require Tesseract and appropriate language data.
- To disable Smart MCP, remove the managed section between `<!-- smart-mcp:begin -->` and `<!-- smart-mcp:end -->` (including both markers) from the user-level instruction files, pause both tasks in Scheduled, disable its MCP entry and restart Codex. Back up your local knowledge before uninstalling. Removing a downloaded source folder does not erase the local database.

## Verification

Run `python -X utf8 -m unittest discover -s tests -v` in a Windows environment with [requirements.txt](requirements.txt). Tests use temporary storage. The [post-install checks](verify_install.py) in the installed folder test the configured runtime independently. Pass `--outlook` for the live folder probe and `--ocr` for OCR verification.

[Codex scheduled tasks](https://developers.openai.com/codex/app/automations/) · [Skills](https://developers.openai.com/codex/skills/) · [MCP configuration](https://developers.openai.com/codex/mcp/)
