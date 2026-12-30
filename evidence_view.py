"""Read a cited passage and its explicitly linked predecessor from one corpus snapshot."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3

import docs


ROOT = Path(__file__).resolve().parent


def _verified_source(paths, corpus: Path, sha256: str, legacy_hash: str) -> str:
    # Older entries retain the first 32 hex characters of SHA-256.
    expected = sha256 or legacy_hash
    if not expected or len(expected) not in (32, 64):
        return ""
    for raw in dict.fromkeys(paths):
        if not raw:
            continue
        path = Path(raw)
        if not path.is_absolute() or not path.is_relative_to(corpus) or ".." in path.parts:
            continue
        try:
            path = path.resolve(strict=True)
            if path.is_relative_to(corpus) and path.is_file():
                if docs._source_sha256(path)[:len(expected)] == expected:
                    return str(path)
        except (OSError, RuntimeError, ValueError):
            continue
    return ""


def _comparison(conn: sqlite3.Connection, document: sqlite3.Row) -> dict:
    result = {
        "available": False, "reason": "", "previous_document_id": None,
        "previous_chunk_id": None, "previous_version": "", "previous_section_ref": "",
        "previous_content": "",
    }
    current = document
    seen = {current["document_id"]}
    while True:
        # This is the recorded replacement edge, including explicit cross-family
        # replacements. Several rows pointing to the same successor are a branch.
        prior = conn.execute("""
            SELECT id AS document_id, version, version_verified, content_hash,
                   extraction_parent_id, superseded_by
            FROM documents WHERE superseded_by=? AND status='superseded' LIMIT 2
        """, (current["document_id"],)).fetchall()
        if not prior:
            result["reason"] = "Korpus nema zabilježenu prethodnu inačicu ovog dokumenta."
            return result
        if len(prior) != 1:
            result["reason"] = "Postoji više povezanih prethodnika. Izravna prethodna inačica nije jednoznačna."
            return result
        previous = prior[0]
        previous_id = previous["document_id"]
        if previous_id in seen or previous_id == document["superseded_by"]:
            result["reason"] = "Veze među inačicama čine ciklus."
            return result
        if previous["content_hash"] != current["content_hash"]:
            break
        if previous_id != current["extraction_parent_id"]:
            result["reason"] = "Povezani zapis sadrži istu izvornu datoteku. Druga inačica nije potvrđena."
            return result
        # New extraction of the same source. Follow it back to the real edition.
        seen.add(previous_id)
        current = previous

    section_ref = document["section_ref"] or ""
    result.update(previous_document_id=previous_id, previous_version=previous["version"] or "")
    if section_ref:
        count = conn.execute(
            "SELECT count(*) FROM doc_chunks WHERE document_id=? AND section_ref=?",
            (document["document_id"], section_ref),
        ).fetchone()[0]
        matches = conn.execute("""
            SELECT id, section_ref, content FROM doc_chunks
            WHERE document_id=? AND section_ref=? LIMIT 2
        """, (previous_id, section_ref)).fetchall()
    else:
        # With unlabelled text we can only compare two complete, single-chunk documents.
        count = conn.execute("SELECT count(*) FROM doc_chunks WHERE document_id=?",
                             (document["document_id"],)).fetchone()[0]
        matches = conn.execute("SELECT id, section_ref, content FROM doc_chunks WHERE document_id=? LIMIT 2",
                               (previous_id,)).fetchall()
        if matches and matches[0]["section_ref"]:
            matches = []
    if count != 1 or len(matches) != 1:
        result["reason"] = "U prethodnoj i odabranoj inačici nije pronađen jednoznačan par istih oznaka odlomka."
        return result
    match = matches[0]
    reason = ("Odlomci imaju istu jedinstvenu oznaku u povezanim inačicama." if section_ref
              else "Obje povezane inačice sadrže po jedan odlomak bez oznake.")
    if section_ref.casefold().startswith(("str. ", "page ")):
        reason = "Usporedba prati broj stranice. Raspored sadržaja može se razlikovati među inačicama."
    if previous["version"] and not previous["version_verified"]:
        reason += " Oznaka prethodne inačice nije provjerena u izvoru."
    result.update(available=True, reason=reason, previous_chunk_id=match["id"],
                  previous_section_ref=match["section_ref"] or "", previous_content=match["content"])
    return result


def evidence_for_chunk(chunk_id: int) -> dict:
    """Return a literal current or historical chunk without changing either database."""
    if type(chunk_id) is not int or not 0 < chunk_id <= 2**63 - 1:
        raise ValueError("ID odlomka mora biti pozitivan cijeli broj u rasponu korpusa.")
    database = Path(os.environ.get("LEARNING_LOOP_DOCS_DB") or ROOT / "ll-data/docs.db").resolve()
    corpus = Path(docs._default_root() or ROOT / "knowledge/corpus").resolve()
    if not database.is_relative_to(ROOT) or not corpus.is_relative_to(ROOT):
        raise ValueError("Baza dokumenata i aktivni korpus moraju biti unutar projekta.")
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            row = conn.execute("""
                SELECT d.id AS document_id, c.id AS chunk_id, d.title, d.version, d.status,
                       c.section_ref, c.content, d.source_path, d.doc_date, d.date_verified,
                       d.version_verified, d.source_sha256, d.content_hash,
                       d.extraction_parent_id, d.superseded_by
                FROM doc_chunks c JOIN documents d ON d.id=c.document_id WHERE c.id=?
            """, (chunk_id,)).fetchone()
            if row is None:
                raise ValueError(f"Odlomak {chunk_id} nije pronađen u korpusu.")
            aliases = conn.execute(
                "SELECT source_path FROM document_sources WHERE document_id=? ORDER BY id",
                (row["document_id"],),
            ).fetchall()
            comparison = _comparison(conn, row)
    except sqlite3.Error as exc:
        raise ValueError("Baza dokumenata nije dostupna za čitanje ili nema potrebnu shemu.") from exc

    source = _verified_source([row["source_path"], *(a[0] for a in aliases)], corpus,
                              row["source_sha256"], row["content_hash"])
    return {
        "document_id": row["document_id"], "chunk_id": chunk_id, "title": row["title"],
        "version": row["version"] or "", "status": row["status"], "section_ref": row["section_ref"] or "",
        "content": row["content"], "source_path": source, "doc_date": row["doc_date"] or "",
        "date_verified": bool(row["date_verified"]), "version_verified": bool(row["version_verified"]),
        "comparison": comparison,
    }
