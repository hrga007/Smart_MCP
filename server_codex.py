"""Smart MCP local stdio entry point."""
from __future__ import annotations

import os
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent

os.environ["OUTLOOK_MCP_CONFIG"] = str(ROOT / "config.codex.toml")
os.environ["LEARNING_LOOP_DB"] = str(ROOT / "ll-data" / "loop.db")
os.environ["LEARNING_LOOP_DOCS_DB"] = str(ROOT / "ll-data" / "docs.db")
os.environ["LEARNING_LOOP_SKILLS"] = str(Path.home() / ".agents" / "skills" if (ROOT / ".installed").exists() else ROOT / "skills")
os.environ["LEARNING_LOOP_DOCS_ROOT"] = str(ROOT / "knowledge" / "corpus")
os.environ["LEARNING_LOOP_EXPORT_ROOT"] = str(ROOT / "exports")

for folder in ("ll-data", "knowledge/corpus/attachments", "exports", "output", "logs"):
    (ROOT / folder).mkdir(parents=True, exist_ok=True)

import server_combined as combined  # noqa: E402  (environment must be set first)


if __name__ == "__main__":
    # On Windows, importing NumPy's native extension for the first time in an
    # MCP worker can hang. Load it on the main thread before serving requests.
    # Keep the dependency optional for installations without semantic search.
    if sys.platform == "win32" and ((ROOT / "ll-data" / "semantic.db").is_file()
                                    or (ROOT / "ll-data" / "models").is_dir()):
        try:
            import numpy  # noqa: F401
        except Exception as exc:
            print(
                f"[smart_mcp] Optional semantic dependency unavailable: {type(exc).__name__}",
                file=sys.stderr,
            )
    print(
        "[smart_mcp] Local Codex STDIO: Outlook + local memory/docs/skills",
        file=sys.stderr,
    )
    if (ROOT / "ll-data" / "semantic.db").is_file():
        import semantic_search
        semantic_search.schedule_refresh(ROOT / "ll-data" / "docs.db")
    combined.mcp.run(transport="stdio")
