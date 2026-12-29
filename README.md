# Smart MCP

A private Windows development build for keeping local project knowledge with its sources and correction history. This repository starts from a clean implementation with synthetic tests. It contains no customer database, employer documents or mailbox configuration.

## What runs today

| Tool | Purpose | After license expiry |
| --- | --- | --- |
| `list_projects` | List project names | Available |
| `recall` | Find current statements by literal substring | Available |
| `export_project` | Read paginated JSON with all revisions | Available |
| `remember` | Store a sourced statement or replace a specific one | Read-only response |

The starter [skill](skills/smart-memory/SKILL.md) describes the four tools. A project name organizes records within one Windows user account. It is not a security boundary between users.

## Run locally

Use Windows, Python 3.11 or later and a dedicated environment. From the repository root run these commands in PowerShell.

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\smart-mcp.exe
```

The last command starts the stdio server. Configure an MCP client with the absolute path to the executable. No network listener is opened. An unconfigured build allows reads and export. Local records are stored in SQLite under `%LOCALAPPDATA%\SmartMCP\Sandbox`. The database is not encrypted by the app. Use synthetic data for testing. Content returned to a connected AI client is subject to that client's processing.

## Subscription prototype

Only the [Polar sandbox](https://polar.sh/docs/features/benefits/validate-license-keys) is wired. It never uses an organization token. Test with a subscription product that grants a license key with device activations enabled. Set `SMART_POLAR_SANDBOX_ORG` and `SMART_POLAR_SANDBOX_BENEFIT` to the corresponding sandbox IDs in the environment shared by the client and CLI. Use the same benefit for monthly and annual variants with identical access.

Run `smart-license activate` and enter a test key at the hidden prompt. Use `smart-license check` to force a refresh or `smart-license deactivate` to release this device. The encrypted activation record uses Windows DPAPI for the current user. A local validation cache lasts 24 hours. A temporary outage permits writes for at most 72 hours from the last successful validation. A confirmed rejection clears that allowance. Read and export require no license request.

Automated tests simulate provider responses. They do not prove hosted checkout, payouts or real revocation. Test those end to end before offering a paid download. The client-side policy is a convenience control and is not tamper-proof.

## Distribution plan

Keep source and build credentials private. Publish only a signed installer and the end-user terms through a customer portal. A checkout grants both a download and an activation key. Issue updates through the same portal. Never insert secrets, subscription offers or payment links in the skill.

The next development stages cover a generic topic and evidence model, local semantic search, classic Outlook, optional daily and weekly routines, and a signed installer. Other integrations are supplied by the AI host subject to its permissions. A separate administration interface is outside the current scope.

No live checkout, production product IDs, customer terms or public distribution are enabled. Verify distribution rights and third-party notices before release.
