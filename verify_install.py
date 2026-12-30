"""Post-install checks for the installed copy. Outlook access is explicitly selected."""
import argparse
import asyncio
import importlib
from pathlib import Path
import sys

from smart_guidance import check_guidance, codex_home

ROOT = Path(__file__).resolve().parent


def check_dependencies():
    for package in ("mcp", "pythoncom", "win32com.client", "lxml.etree", "pypdf", "docx",
                    "openpyxl", "pptx", "PIL.Image", "fitz", "pytesseract", "tzdata",
                    "fastembed", "tokenizers", "numpy"):
        importlib.import_module(package)
    import sqlite3
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE VIRTUAL TABLE sample USING fts5(text)")
    print("OK dependencies + FTS5")


async def check_stdio():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server_codex.py")])
    async with stdio_client(params) as io, ClientSession(*io) as session:
        await session.initialize()
        tools = (await session.list_tools()).tools
        names = {t.name for t in tools}
        if len(tools) != 65 or len(names) != 65 or any(t.inputSchema.get("type") != "object" for t in tools):
            raise ValueError("Unexpected server tool catalog")
        folder = Path.home() / ".agents/skills/smart"
        skill = (folder / "SKILL.md").read_text("utf8")
        metadata = (folder / "agents/openai.yaml").read_text("utf8")
        if "name: smart" not in skill.split("---", 2)[1].splitlines() or 'display_name: "SMaRT"' not in metadata:
            raise ValueError("Unexpected SMaRT identity")
        if "references/organization.md" not in skill or not (folder / "references/organization.md").is_file():
            raise ValueError("Missing SMaRT organization instructions. Review retained local skill edits.")
        check_guidance(codex_home())
        if any(f"`{name}`" not in skill for name in names):
            raise ValueError("Installed skill does not cover the tool catalog")
        result = await session.call_tool("loop_stats", {})
        if result.isError:
            raise RuntimeError("Memory check failed")
    print("OK installed STDIO, 65 tools, installed skill and local memory")


def check_search():
    import semantic_search
    import numpy as np
    model = semantic_search.encoder(ROOT / "ll-data/models", download=False)
    sample = next(iter(model.embed(["sample project budget"])))
    if not np.isfinite(sample).all() or not np.linalg.norm(sample):
        raise RuntimeError("Invalid local vector")
    if not (ROOT / "ll-data/semantic.db").is_file():
        raise FileNotFoundError("Semantic index is missing")
    print("OK local embedding and semantic index file")


def check_ocr():
    import attachments, pytesseract
    if not attachments._ocr_setup():
        raise RuntimeError("Tesseract missing")
    pytesseract.get_tesseract_version()
    languages = pytesseract.get_languages(config="")
    if "eng" not in languages:
        raise RuntimeError("English OCR data missing")
    print("OK OCR languages", ", ".join(languages))


def check_folders(ns):
    # Access only folder identifiers inside Outlook's COM thread, no messages.
    import outlook_client
    for alias in ("inbox", "sent"):
        folder = outlook_client._resolve_folder(ns, alias, "default")
        if not folder.EntryID or not folder.StoreID:
            raise RuntimeError("Default folder not accessible")
    return True


def check_outlook():
    import outlook_client
    outlook_client._get_worker().call(check_folders)
    print("OK Outlook Classic MAPI, default Inbox and Sent Items")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--outlook", action="store_true", help="Check Outlook default folders only")
    parser.add_argument("--ocr", action="store_true", help="Test Tesseract installation")
    args = parser.parse_args()
    if not (ROOT / ".installed").is_file():
        raise SystemExit("Run the installed copy under LOCALAPPDATA/SmartMCP.")
    checks = []
    if args.outlook:
        checks.append(check_outlook)
    if args.ocr:
        checks.append(check_ocr)
    if not checks:
        checks = [check_dependencies, lambda: asyncio.run(asyncio.wait_for(check_stdio(), 90)), check_search]
    failed = []
    for check in checks:
        try:
            check()
        except Exception as exc:
            failed.append(check.__name__)
            print("FAILED", check.__name__, type(exc).__name__, getattr(exc, "name", "") or "")
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
