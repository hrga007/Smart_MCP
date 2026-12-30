"""MCP Apps panel and portable, local HTML view of a cited corpus section."""

from __future__ import annotations

import json
from pathlib import Path

from mcp.types import CallToolResult, TextContent

from evidence_view import evidence_for_chunk
from learning_upgrade import atomic_text, content_hash


ROOT = Path(__file__).resolve().parent
TEMPLATE = ROOT / "ui" / "evidence.html"
RESOURCE_URI = "ui://smart-mcp/evidence-v1.html"
MIME_TYPE = "text/html;profile=mcp-app"
TOOL_META = {
    "ui": {"resourceUri": RESOURCE_URI, "visibility": ["model", "app"]},
    "openai/ui": {"entrypoints": [{"type": "thread"}]},
    "openai/outputTemplate": RESOURCE_URI,
}
RESOURCE_META = {
    "ui": {"csp": {"connectDomains": [], "resourceDomains": []}},
    "openai/ui": {"availableDisplayModes": ["inline", "fullscreen"], "preferredDisplayMode": "inline"},
}
DATA_SLOT = '<script type="application/json" id="evidence-data"></script>'


def panel_template() -> str:
    return TEMPLATE.read_text(encoding="utf-8")


def _cited_section(chunk_id: int, quote: str) -> dict:
    section = evidence_for_chunk(chunk_id)
    if quote and quote not in section["content"]:
        raise ValueError("Citat nije pronađen doslovno u tom odlomku. Provjerite citat i broj odlomka.")
    section["quote"] = quote
    return section


def open_evidence(chunk_id: int | None = None, quote: str = "") -> CallToolResult:
    """Otvori dokaz za chunk_id iz search_docs. Uz tvrdnju navedi kratak doslovni quote.
    Prikazuje izvorni odlomak, stanje inačice i usporedbu s prethodnikom kada je utvrđen.
    Bez argumenata otvara odabir odlomka u bočnoj ploči.
    """
    if chunk_id is None:
        if quote:
            raise ValueError("Za provjeru citata potreban je broj odlomka.")
        return CallToolResult(content=[TextContent(type="text", text="Odaberite broj odlomka iz rezultata pretrage.")],
                              structuredContent={"awaiting_selection": True})

    section = _cited_section(chunk_id, quote)
    date = section["doc_date"] or "nepoznat"
    verification = "potvrđen" if section["date_verified"] else "nepotvrđen"
    version = section["version"] or "bez oznake"
    version_check = "potvrđena" if section["version_verified"] else "nepotvrđena"
    excerpt = quote or section["content"][:240] + ("…" if len(section["content"]) > 240 else "")
    summary = (f'{section["title"]} — {section["section_ref"]}\n'
               f'Inačica {version} ({version_check}), status u korpusu {section["status"]}, '
               f'datum dokumenta {date} ({verification}). Odlomak #{chunk_id}.\n{excerpt}')
    return CallToolResult(content=[TextContent(type="text", text=summary)], structuredContent=section)


def export_evidence_view(chunk_id: int, quote: str = "") -> CallToolResult:
    """Spremi lokalni HTML za poveznicu „Otvori dokaz” uz tvrdnju u klijentu bez panela.
    Upotrijebi chunk_id iz search_docs i po potrebi doslovni quote. Vraća lokalnu putanju.
    """
    section = _cited_section(chunk_id, quote)
    payload = json.dumps(section, ensure_ascii=False).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    template = panel_template()
    if template.count(DATA_SLOT) != 1:
        raise RuntimeError("Predložak prikaza dokaza nema očekivano mjesto za podatke.")
    page = template.replace(DATA_SLOT, DATA_SLOT.replace("</script>", payload + "</script>"))
    directory = ROOT / "exports" / "dokazi"
    if directory.resolve() != directory:
        raise ValueError("Mapa izvoza dokaza mora biti unutar projekta, bez preusmjeravanja.")
    path = directory / f'dokaz-{chunk_id}-{content_hash(page)[:16]}.html'
    atomic_text(path, page)
    link = f"[Otvori dokaz](<{path.as_posix()}>)"
    return CallToolResult(content=[TextContent(type="text", text=link)],
                          structuredContent={"document_id": section["document_id"], "chunk_id": chunk_id,
                                             "title": section["title"], "section_ref": section["section_ref"],
                                             "path": str(path), "link": link})
