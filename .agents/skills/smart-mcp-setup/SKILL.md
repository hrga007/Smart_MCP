---
name: smart-mcp-setup
description: Install and verify Smart MCP on Windows for Codex, bootstrap knowledge from approved Outlook Classic mail and configure four daily local Codex tasks when requested.
---

Use the user's language. Work from the extracted Smart_MCP project in Codex desktop. Follow the user's requested scope. Do not send mail, change existing automations or use real mailbox writes as tests.

1. Check for Windows, WinGet, desktop Codex and a configured Outlook Classic profile. Use the current Windows user. Explain that Codex processes retrieved content, and selected knowledge and evidence remain in local storage. Do not request passwords. Preserve organization policies and existing Codex settings.
2. Run `./Install.cmd --quiet` and check its exit code. This sets up Python 3.12 if needed, a virtual environment, requirements, SQLite stores, the search model, global smart-memory skill and the smart_mcp configuration. If WinGet is unavailable, use an existing Python 3.12 or the official per-user Python installer. If script execution is blocked, report the policy rather than changing it.
3. In PowerShell set `$app = Join-Path $env:LOCALAPPDATA 'SmartMCP'` and `$py = Join-Path $app '.venv/Scripts/python.exe'`. Run each command below separately. Inspect every exit code.
   - `& $py -m pip check`
   - `& $py -X utf8 -m unittest discover -s tests -v` from the extracted project. Require all tests, including the 65-tool offline exercise, to pass. It uses synthetic data, simulated Outlook and rejection tests for writes.
   - `& $py -X utf8 "$app/verify_install.py"` for installed dependencies, model, STDIO and skill coverage. If the model was unavailable, check network access and repeat setup. Report keyword-only mode until the embedding probe passes.
   - `& $py -X utf8 "$app/verify_install.py" --ocr`. If missing, use `winget search Tesseract --source winget`, verify the package and publisher, install the Tesseract OCR engine with English data and the user's available language via WinGet, and retest. Use normal approval prompts. Flag OCR limitations separately if unavailable. Never claim scanned attachments were indexed when OCR failed.
   - `& $py -X utf8 "$app/verify_install.py" --outlook` to validate the local default Inbox and Sent Items via MAPI, without reading message contents. On failure check Classic Outlook and the signed-in profile in the same Windows session, then retry. Stop before import or scheduling if unavailable.
4. If smart_mcp tools are not yet visible to Codex, ask for a desktop restart and resume with `$smart-memory complete setup` in the same local project. No reinstall is needed. When available, follow [first run](../../../skills/smart-memory/references/first-run.md), then [daily schedules](../../../skills/smart-memory/references/scheduling.md). Never substitute a different connector.
5. Report runtime, 65-tool test, model, OCR, live Outlook connection, import coverage and each verified task separately. Mention only the necessary remediation for failures.
