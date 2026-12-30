"""Per-user installation. Scheduling belongs exclusively to the Codex app."""
from pathlib import Path
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib

SOURCE = Path(__file__).resolve().parent
FILES = """attachments.py
audit.py
casework.py
docs_state.py
docs.py
draft_files.py
drafts.py
enrichment.py
evidence_app.py
evidence_health.py
evidence_view.py
learning_loop_server.py
learning_upgrade.py
mail_identity.py
memory_topics.py
outcome_tracking.py
outlook_client.py
paging.py
security.py
semantic_search.py
server_codex.py
server_combined.py
mail_tools.py
threads.py
tool_runtime.py
topic_engine.py
topic_rules.py
topic_similarity.py
ui/evidence.html
word_review.py
verify_install.py
config.codex.toml
requirements.txt""".splitlines()
SKILL = Path("skills/smart-memory")
GUIDES = ["SKILL.md", "references/first-run.md", "references/presweep.md", "references/scheduling.md"]


# Managed files as shipped in the original release. Preserve local edits.
PREVIOUS_GUIDES = {
    "SKILL.md": "f3dbaccb70330c52d1f375d1143e7fee5499794f0182bbff5eddc05f58c7a508",
    "references/first-run.md": "53a6003dce70871e864868376c62886f0d63aa0198bfa7980fa38fed523ea4cd",
    "references/presweep.md": "af1374715bd88e33dd7fa61e2bb1402720c1b0d648a55fbdcf262ef71559c9ae",
    "references/scheduling.md": "2671233306e6a058b061379d157419a3a19849176e77e87b80276c518baa8b30",
}


def config_text(existing, home):
    executable = home / ".venv/Scripts/python.exe"
    server = home / "server_codex.py"
    parsed = tomllib.loads(existing)
    entry = parsed.get("mcp_servers", {}).get("smart_mcp")
    if entry is not None:
        if (entry.get("command") != str(executable) or entry.get("args") != [str(server)]
                or entry.get("enabled") is False):
            raise ValueError("Existing smart_mcp configuration differs or is disabled. Left unchanged.")
        return existing
    result = (existing.rstrip() + "\n\n[mcp_servers.smart_mcp]\n"
              + "command = " + json.dumps(str(executable), ensure_ascii=False) + "\n"
              + "args = " + json.dumps([str(server)], ensure_ascii=False) + "\n"
              + "startup_timeout_sec = 60\ntool_timeout_sec = 180\n")
    tomllib.loads(result)
    return result


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        handle.write(data)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def install(home, profile, codex, prepare):
    config = codex / "config.toml"
    original = config.read_bytes() if config.exists() else b""
    text = original.decode("utf-8-sig")
    updated = config_text(text, home)
    skill = profile / ".agents" / SKILL
    if skill.resolve() != (profile / ".agents/skills").resolve() / "smart-memory":
        raise ValueError("Unexpected smart-memory directory link")
    if skill.exists() and not (skill / ".smart-mcp").is_file():
        raise ValueError("Another smart-memory skill exists. Left unchanged.")
    for name in FILES:
        target = home / name
        if name == "config.codex.toml" and target.exists():
            continue
        atomic_write(target, (SOURCE / name).read_bytes())
    # Never overwrite a user's approved changes to their skill.
    atomic_write(skill / ".smart-mcp", b"1")
    for name in GUIDES:
        target = skill / name
        data = (SOURCE / SKILL / name).read_bytes()
        existing = target.read_bytes() if target.exists() else None
        if existing is None or hashlib.sha256(existing).hexdigest() == PREVIOUS_GUIDES.get(name):
            atomic_write(target, data)
        elif existing != data:
            atomic_write(home / "updates" / name, data)
            print("Local skill retained. Review update in", home / "updates" / name)
    atomic_write(home / ".installed", b"1")
    prepare(home)
    if updated != text:
        if (config.read_bytes() if config.exists() else b"") != original:
            raise RuntimeError("Codex configuration changed during setup. Retry.")
        if original:
            with tempfile.NamedTemporaryFile(dir=codex, prefix="before-smart-mcp-", suffix=".bak",
                                             delete=False) as backup:
                backup.write(original)
        atomic_write(config, updated.encode("utf-8"))


def initialize(home):
    # Separate process so imports come from the installed copy.
    code = """
import asyncio
import server_codex, docs, semantic_search
tools = asyncio.run(server_codex.combined.mcp.list_tools())
if len({t.name for t in tools}) != 65:
    raise RuntimeError("Expected 65 Smart MCP tools")
docs._db().close()
print("Smart MCP: 65 tools. Preparing local search model...")
try:
    semantic_search.build(docs._docs_db_path(), download=True)
except Exception as exc:
    print("WARNING: keyword search only. Retry installation for semantic search.", type(exc).__name__)
else:
    print("Semantic search ready.")
"""
    subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=home, check=True)


if __name__ == "__main__":
    profile = Path.home()
    home = Path(os.environ["LOCALAPPDATA"]) / "SmartMCP"
    codex = Path(os.environ.get("CODEX_HOME") or profile / ".codex")
    install(home, profile, codex, initialize)
    print("Runtime:", home)
    print("Restart Codex to reload MCP and skills. In Codex, run $smart-memory complete setup")
    print("if the setup skill has not already verified both tasks.")
