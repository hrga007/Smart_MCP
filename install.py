"""Per-user installation. Scheduling belongs exclusively to the Codex app."""
from pathlib import Path
import hashlib
import json
import os
from smart_guidance import codex_home, instruction_files, with_guidance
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
smart_guidance.py
config.codex.toml
requirements.txt""".splitlines()
SKILL = Path("skills/smart")
GUIDES = ["SKILL.md", "references/organization.md", "agents/openai.yaml", "references/first-run.md", "references/presweep.md", "references/scheduling.md"]


# Managed files as shipped in the original release. Preserve local edits.
PREVIOUS_GUIDES = {
    "SKILL.md": "f3dbaccb70330c52d1f375d1143e7fee5499794f0182bbff5eddc05f58c7a508",
    "references/first-run.md": "53a6003dce70871e864868376c62886f0d63aa0198bfa7980fa38fed523ea4cd",
    "references/presweep.md": "af1374715bd88e33dd7fa61e2bb1402720c1b0d648a55fbdcf262ef71559c9ae",
    "references/scheduling.md": "2671233306e6a058b061379d157419a3a19849176e77e87b80276c518baa8b30",
}


LEGACY_GUIDES = {
    "SKILL.md": "745d26ae231cda9eb0cf4c4d34c3c45d754ba9c52b839f7e8c1c4f22a51f2ca3",
    "references/first-run.md": "f55f4b6d22cd624789f70cc4ea292911807428979cf222ed6c3fc27e86db8837",
    "references/presweep.md": "fc9a4418c2a0e80390220418cd574904310cfc2fdfdd49193a3dec34a66ba9a5",
    "references/scheduling.md": "a9001ea0068aca1e1e1afc15bf5039cf3fda490e3bf809147ad7b26932079b96",
}


SMART_GUIDES = {
    "SKILL.md": "20707ead57199480c5b12cea6b6ae545b6f9efa4e6159e65f7589891ed441d4d",
    "references/first-run.md": "f55f4b6d22cd624789f70cc4ea292911807428979cf222ed6c3fc27e86db8837",
    "references/presweep.md": "fc9a4418c2a0e80390220418cd574904310cfc2fdfdd49193a3dec34a66ba9a5",
    "references/scheduling.md": "d33627ae10e29a677e0413e891b53e32873715d202352ae4002da75bfdc17512",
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


def update_checked(path, before, after):
    if (path.read_bytes() if path.exists() else None) != before:
        raise RuntimeError(f"{path.name} changed during setup. Retry.")
    if before == after:
        return
    if before:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f"before-smart-mcp-{path.name}-",
                                         suffix=".bak", delete=False) as backup:
            backup.write(before)
    atomic_write(path, after)


def skill_plan(profile):
    directory = (profile / ".agents/skills").resolve()
    skill, legacy = directory / "smart", directory / "smart-memory"
    for folder in (skill, legacy):
        if folder.is_symlink() or folder.resolve() != folder:
            raise ValueError(f"Unexpected linked skill directory: {folder.name}")
    migrate = (legacy / ".smart-mcp").is_file()
    if skill.exists() and (migrate or not (skill / ".smart-mcp").is_file()):
        raise ValueError("Existing smart skill conflict. Left unchanged.")
    current = legacy if migrate else skill
    for name in [".smart-mcp", *GUIDES]:
        target = current / name
        if target.is_symlink() or target.resolve() != target:
            raise ValueError(f"Unexpected linked skill file: {name}")
    return skill, legacy if migrate else None


def install(home, profile, codex, prepare):
    config = codex / "config.toml"
    original = config.read_bytes() if config.exists() else None
    text = (original or b"").decode("utf-8-sig")
    updated = config_text(text, home)
    skill, legacy = skill_plan(profile)
    guidance = []
    for path in instruction_files(codex):
        before = path.read_bytes() if path.exists() else None
        guidance.append((path, before, with_guidance(before or b"")))
    for name in FILES:
        target = home / name
        if name == "config.codex.toml" and target.exists():
            continue
        atomic_write(target, (SOURCE / name).read_bytes())
    if legacy:
        # Both directories were checked under the same per-user skills root.
        legacy.rename(skill)
    atomic_write(skill / ".smart-mcp", b"1")
    for name in GUIDES:
        target = skill / name
        data = (SOURCE / SKILL / name).read_bytes()
        existing = target.read_bytes() if target.exists() else None
        shipped = {PREVIOUS_GUIDES.get(name), LEGACY_GUIDES.get(name), SMART_GUIDES.get(name)}
        if existing is None or hashlib.sha256(existing.replace(b"\r\n", b"\n")).hexdigest() in shipped:
            atomic_write(target, data)
        elif existing != data:
            if legacy:
                migrated = existing.replace(b"smart-memory", b"smart").replace(b"# Smart memory", b"# SMaRT")
                migrated = migrated.replace(b"Respond in the user's language.",
                                            b"Respond in Croatian unless the user requests another language.")
                update_checked(target, existing, migrated)
            atomic_write(home / "updates" / name, data)
            print("Local skill retained. Review update in", home / "updates" / name)
    atomic_write(home / ".installed", b"1")
    prepare(home)
    if updated != text:
        update_checked(config, original, updated.encode("utf-8"))
    for path, before, after in guidance:
        update_checked(path, before, after)
    print("SMaRT: global Codex guidance configured. Default language: Croatian.")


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
    codex = codex_home()
    install(home, profile, codex, initialize)
    print("Runtime:", home)
    print("Restart Codex to reload MCP and skills. In Codex, run $smart complete setup")
    print("if the setup skill has not already verified both tasks.")
