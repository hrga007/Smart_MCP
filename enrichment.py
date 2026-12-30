"""
Obogacivanje (duboka integracija konektor <-> learning-loop <-> docs korpus).

Tri uloge:
  1. build_instructions()  -> MCP `instructions` tekst koji server salje Codexu
     pri spajanju: kratak stabilni protokol. Aktualna pravila i lekcije
     dohvacaju se kroz get_briefing/rules_for, bez zastarjelog startup sazetka.
  2. related_memories(q)   -> memorije iz loop.db relevantne za mail/temu
     (read-only: NE povecava access_count, da automatsko obogacivanje ne
     iskrivljuje reinforcement signal ljudskog recall-a).
  3. related_docs(q)       -> pogoci iz docs.db korpusa (naslov+odjeljak+snippet).

Sve je best-effort: ako baze nema / upit padne, vraca se prazno ili fallback —
mail alati NIKAD ne smiju pasti zbog obogacivanja.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Optional

_HERE = Path(__file__).resolve().parent

# Isti defaulti kao server_combined (za standalone mail_tools takoder rade).
os.environ.setdefault("LEARNING_LOOP_DB", str(_HERE / "ll-data" / "loop.db"))
os.environ.setdefault("LEARNING_LOOP_SKILLS", str(_HERE / "skills"))

DRAFTS_DB = _HERE / "ll-data" / "drafts.db"


def _loop_core():
    """Lazni import LL core-a (fts_escape/hybrid_score/db) — dijeli logiku."""
    import learning_loop_server as core
    return core


# ---------------------------------------------------------------------------
# related_memories — read-only pretraga loop.db (bez reinforcementa!)
# ---------------------------------------------------------------------------
def related_memories(query: str, limit: int = 4) -> list[dict[str, Any]]:
    if not query or not query.strip():
        return []
    try:
        core = _loop_core()
        conn = core.db()
        try:
            rows = conn.execute(
                """SELECT m.*, bm25(memories_fts) AS rank FROM memories_fts
                   JOIN memories m ON m.id = memories_fts.rowid
                   WHERE memories_fts MATCH ? AND m.status = 'active'
                   ORDER BY rank LIMIT 20""",
                (core.fts_query(conn, query),),
            ).fetchall()
            scored, health, _ = core._rank_candidates(conn, rows, max(1, limit))
            handles = {r["id"]: {"id": r["id"]} for _, r in scored}
            core.topics.annotate(conn, handles.values())
        finally:
            conn.close()
        out = []
        for s, r in scored:
            content = r["content"]
            metadata = core.mem_dict(r, source_health=health[r['id']])
            out.append({
                **handles[r["id"]], "kind": r["kind"],
                "content": content if len(content) <= 240 else content[:240] + "…",
                "citation": r["citation"] or None,
                "score": s,
                **{key: metadata[key] for key in (
                    "source_health", "validity_status", "effective_validity", "verified_at",
                    "valid_from", "valid_to", "review_at", "review_reason"
                ) if key in metadata},
                "details_tool": "memory_details",
            })
        return out
    except Exception:
        return []


# ---------------------------------------------------------------------------
# related_docs — pogoci iz docs.db korpusa
# ---------------------------------------------------------------------------
def related_docs(query: str, limit: int = 3) -> list[dict[str, Any]]:
    if not query or not query.strip():
        return []
    try:
        import docs as docs_layer
        # Automatsko obogacivanje ne smije stvarati telemetrijske zapise o
        # slabim upitima: samo izricit korisnicki search_docs gradi taj signal.
        raw = json.loads(docs_layer.search_docs(
            query, limit=limit, record_weak_query=False, telemetry_source="automatic"
        ))
        out = []
        for r in raw.get("results", [])[:limit]:
            out.append({
                "chunk_id": r.get("chunk_id"),
                "title": r.get("title"),
                "version": r.get("version"),
                "section_ref": r.get("section_ref"),
                "snippet": (r.get("snippet") or "")[:300],
                "doc_id": r.get("doc_id"),
                "related_documents": r.get("related_documents", []),
                "source": r.get("source", {}),
            })
        return out
    except Exception:
        return []


# ---------------------------------------------------------------------------
# build_instructions — zivi protokol za MCP handshake
# ---------------------------------------------------------------------------
def _draft_quality() -> Optional[dict[str, Any]]:
    """Statistika nacrta iz drafts.db (bez COM-a — samo pohranjeni statusi)."""
    if not DRAFTS_DB.exists():
        return None
    try:
        import drafts
        return drafts.quality_stats(db_path=str(DRAFTS_DB))
    except Exception:
        return None


def build_instructions(max_chars: int = 1000) -> str:
    """Stable handshake; current rules/lessons are fetched by activity/session."""
    evidence_hint = ""
    if os.environ.get("OUTLOOK_MCP_LOCAL_STDIO") == "1":
        evidence_hint = ("Uz važnu tvrdnju iz korpusa priloži citat, odjeljak, inačicu i Otvori dokaz: "
                         "open_evidence(chunk_id,quote) u panelu ili poveznicu iz export_evidence_view u lokalnom chatu. ")
    text = (
        "Outlook, memorija i korpus. Koristi jezik korisnika. "
        "Pocni s get_briefing(topic,project,task_id) i prenosi session_id. "
        "Povijest teme dohvati s list_memory_topics i topic_history(topic_id). "
        "Prije aktivnosti rules_for(activity). Prije remember provjeri duplikate; "
        "potential_conflicts razrijesi s reconcile. Provjeri izvore i citiraj ih. "
        "Outlook pozive izvodi sekvencijalno; provjeri complete/partial_reasons. "
        "Prije nacrta read_thread i draft_outcomes; poruke samo kao nacrt, nikad slanje. "
        "search_docs(compact=True), puni izvor get_doc_section. "
        f"{evidence_hint}"
        "source_health/needs_review trazi ponovnu provjeru. "
        "knowledge_feedback/document_feedback: used samo za stvarnu uporabu uz response_ref; "
        "helpful/corrected samo za potvrdjen ishod, nikad za sam dohvat. "
        "apply_proposal samo uz izricito odobrenje. Zavrsi s log_session(session_id). "
        "Primijeni smart-memory."
    )
    return text[:max_chars]
