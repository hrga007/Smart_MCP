"""Additive state for document ingestion, provenance and outcome telemetry.

This module never opens a database or a source file at import time. All writes
use the connection supplied by docs.py; it does not access loop.db.
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from datetime import datetime, timezone


MIGRATION = "2026-09-05-document-learning-v1"
REVIEW_MIGRATION = "2026-09-06-document-review-history-v1"
RUNTIME_MIGRATION = "2026-09-25-feedback-response-v1"
REFRESH_MIGRATION = "2026-11-19-semantic-refresh-v1"
EXTRACTOR_VERSION = "2-page-coverage"
SCHEMA = """
CREATE TABLE IF NOT EXISTS semantic_refresh (
    id INTEGER PRIMARY KEY CHECK(id=1), requested INTEGER NOT NULL, completed INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS docs_schema_migrations (
    version TEXT PRIMARY KEY, applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS document_sources (
    id INTEGER PRIMARY KEY, document_id INTEGER NOT NULL REFERENCES documents(id),
    source_path TEXT NOT NULL, path_key TEXT NOT NULL, content_hash TEXT NOT NULL,
    src_size INTEGER NOT NULL DEFAULT 0, src_mtime TEXT DEFAULT '',
    family TEXT DEFAULT '', title TEXT DEFAULT '', project TEXT DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'legacy', first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL, UNIQUE(document_id, path_key)
);
CREATE INDEX IF NOT EXISTS idx_document_sources_path ON document_sources(path_key);
CREATE TABLE IF NOT EXISTS ingestion_attempts (
    id INTEGER PRIMARY KEY, source_path TEXT NOT NULL, path_key TEXT NOT NULL,
    content_hash TEXT DEFAULT '', recipe_hash TEXT DEFAULT '',
    document_id INTEGER REFERENCES documents(id), state TEXT NOT NULL,
    review_status TEXT NOT NULL DEFAULT 'open', reason TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}', origin TEXT DEFAULT 'user',
    created_at TEXT NOT NULL, reviewed_at TEXT DEFAULT '', review_note TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_ingestion_review ON ingestion_attempts(review_status, id);
CREATE INDEX IF NOT EXISTS idx_ingestion_retry ON ingestion_attempts(path_key,content_hash,recipe_hash);
CREATE TABLE IF NOT EXISTS ingestion_reviews (
    id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL REFERENCES ingestion_attempts(id),
    document_id INTEGER REFERENCES documents(id), action TEXT NOT NULL,
    reason TEXT NOT NULL, evidence TEXT NOT NULL DEFAULT '',
    previous_state_json TEXT NOT NULL, next_state_json TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ingestion_reviews_attempt ON ingestion_reviews(attempt_id,id);
CREATE TRIGGER IF NOT EXISTS ingestion_reviews_no_update BEFORE UPDATE ON ingestion_reviews BEGIN
    SELECT RAISE(ABORT,'document review history is append-only');
END;
CREATE TRIGGER IF NOT EXISTS ingestion_reviews_no_delete BEFORE DELETE ON ingestion_reviews BEGIN
    SELECT RAISE(ABORT,'document review history is append-only');
END;
CREATE TABLE IF NOT EXISTS docs_search_events (
    id TEXT PRIMARY KEY, query TEXT NOT NULL, project TEXT DEFAULT '',
    family TEXT DEFAULT '', source TEXT NOT NULL, session_id TEXT DEFAULT '',
    task_id TEXT DEFAULT '', results_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS docs_search_feedback (
    id INTEGER PRIMARY KEY, search_id TEXT NOT NULL REFERENCES docs_search_events(id),
    document_id INTEGER NOT NULL REFERENCES documents(id),
    chunk_id INTEGER DEFAULT 0, outcome TEXT NOT NULL, note TEXT DEFAULT '',
    memory_id INTEGER DEFAULT 0, citation TEXT DEFAULT '',
    session_id TEXT DEFAULT '', task_id TEXT DEFAULT '', created_at TEXT NOT NULL,
    UNIQUE(search_id,document_id,chunk_id,outcome,memory_id)
);
CREATE INDEX IF NOT EXISTS idx_docs_feedback_outcome ON docs_search_feedback(outcome, created_at);
CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON doc_chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts,rowid,content,section_ref)
        VALUES ('delete',old.id,old.content,old.section_ref);
    INSERT INTO chunks_fts(rowid,content,section_ref)
        VALUES (new.id,new.content,new.section_ref);
END;
"""
DOCUMENT_COLUMNS = {
    "source_sha256": "TEXT NOT NULL DEFAULT ''",
    "extraction_recipe_hash": "TEXT NOT NULL DEFAULT 'legacy-unknown'",
    "extraction_recipe_json": "TEXT NOT NULL DEFAULT '{}'",
    "extraction_quality": "TEXT NOT NULL DEFAULT 'legacy_unverified'",
    "page_coverage_json": "TEXT NOT NULL DEFAULT '{}'",
    "date_provenance": "TEXT NOT NULL DEFAULT 'legacy_unverified'",
    "date_verified": "INTEGER NOT NULL DEFAULT 0",
    "version_provenance": "TEXT NOT NULL DEFAULT 'legacy_unverified'",
    "version_verified": "INTEGER NOT NULL DEFAULT 0",
    "activation_reason": "TEXT NOT NULL DEFAULT 'legacy_state_preserved'",
    "extraction_parent_id": "INTEGER REFERENCES documents(id)",
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ready(conn: sqlite3.Connection) -> bool:
    """Read-only check on this connection, also safe after database replacement."""
    try:
        versions = {r[0] for r in conn.execute("SELECT version FROM docs_schema_migrations")}
        return {MIGRATION, REVIEW_MIGRATION, RUNTIME_MIGRATION, REFRESH_MIGRATION} <= versions
    except sqlite3.OperationalError:
        return False


def migrate(conn: sqlite3.Connection) -> None:
    """Preserve document/chunk IDs and statuses; backfill provenance only once."""
    conn.executescript(SCHEMA)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if 'response_ref' not in {r[1] for r in conn.execute('PRAGMA table_info(docs_search_feedback)')}:
            conn.execute("ALTER TABLE docs_search_feedback ADD COLUMN response_ref TEXT NOT NULL DEFAULT ''")
        conn.execute("INSERT OR IGNORE INTO docs_schema_migrations VALUES (?,?)", (RUNTIME_MIGRATION, now()))
        conn.execute("INSERT OR IGNORE INTO docs_schema_migrations VALUES (?,?)", (REFRESH_MIGRATION, now()))
        if conn.execute("SELECT 1 FROM docs_schema_migrations WHERE version=?", (MIGRATION,)).fetchone():
            _migrate_review_history(conn)
            conn.commit()
            return
        present = {r[1] for r in conn.execute("PRAGMA table_info(documents)")}
        for col, definition in DOCUMENT_COLUMNS.items():
            if col not in present:
                conn.execute(f"ALTER TABLE documents ADD COLUMN {col} {definition}")
        ts = now()
        conn.execute("""INSERT OR IGNORE INTO document_sources
            (document_id,source_path,path_key,content_hash,src_size,src_mtime,
             family,title,project,origin,first_seen,last_seen)
            SELECT id,source_path,lower(source_path),content_hash,src_size,src_mtime,
                   family,title,project,'legacy',ingested_at,? FROM documents""", (ts,))
        # Existing dates may have come from mtime. Do not retroactively certify
        # them or reinterpret historical current/superseded decisions.
        for row in conn.execute("SELECT id,source_path,content_hash,note,pages FROM documents WHERE note!=''").fetchall():
            match = re.search(r"(\d+)/(\d+) str\. bez teksta", row["note"] or "")
            if match:
                missing, total = map(int, match.groups())
                coverage = {"total_pages": total, "covered_pages": total - missing,
                            "missing_count": missing, "provenance": "legacy_note",
                            "missing_pages": None}
                conn.execute("UPDATE documents SET extraction_quality='partial',page_coverage_json=? WHERE id=?",
                             (json.dumps(coverage), row["id"]))
                attempt(conn, row["source_path"], row["content_hash"], "legacy-unknown",
                        row["id"], "partial", "legacy_partial_extraction", coverage, "legacy")
        conn.execute("INSERT INTO docs_schema_migrations(version,applied_at) VALUES (?,?)", (MIGRATION, ts))
        _migrate_review_history(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def source_alias(conn, doc_id, path, content_hash, stat, family, title, project, origin):
    ts = now()
    conn.execute("""INSERT INTO document_sources
        (document_id,source_path,path_key,content_hash,src_size,src_mtime,
         family,title,project,origin,first_seen,last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(document_id,path_key) DO UPDATE SET
        source_path=excluded.source_path,content_hash=excluded.content_hash,
        src_size=excluded.src_size,src_mtime=excluded.src_mtime,
        family=CASE WHEN excluded.family!='' THEN excluded.family ELSE document_sources.family END,
        title=CASE WHEN excluded.title!='' THEN excluded.title ELSE document_sources.title END,
        project=CASE WHEN excluded.project!='' THEN excluded.project ELSE document_sources.project END,
        last_seen=excluded.last_seen""",
        (doc_id, path, path.lower(), content_hash, stat.st_size, str(stat.st_mtime_ns),
         family, title, project, origin, ts, ts))


def attempt(conn, path, content_hash, recipe_hash, doc_id, state, reason, details=None,
            origin="user", review_status=None):
    review_status = review_status or ("resolved" if state in {"stored", "archived", "unchanged"} else "open")
    cur = conn.execute("""INSERT INTO ingestion_attempts
        (source_path,path_key,content_hash,recipe_hash,document_id,state,review_status,
         reason,details_json,origin,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (path, path.lower(), content_hash, recipe_hash, doc_id, state, review_status,
         reason, json.dumps(details or {}, ensure_ascii=False), origin, now()))
    return cur.lastrowid


def review_state(conn, attempt_id: int, document_ids=None) -> dict:
    row = conn.execute("SELECT id,document_id,state,review_status,reviewed_at,review_note FROM ingestion_attempts WHERE id=?",
                       (attempt_id,)).fetchone()
    if not row:
        return {}
    ids = set(document_ids or [])
    if row["document_id"]:
        ids.add(row["document_id"])
        document = conn.execute("SELECT family,superseded_by FROM documents WHERE id=?", (row["document_id"],)).fetchone()
        if document:
            if document["superseded_by"]:
                ids.add(document["superseded_by"])
            ids.update(r[0] for r in conn.execute("SELECT id FROM documents WHERE family=? AND status='current'", (document["family"],)))
    documents = {}
    for ident in ids:
        doc = conn.execute("""SELECT id,family,version,doc_date,date_verified,date_provenance,
            version_verified,version_provenance,status,superseded_by,activation_reason,
            content_hash,source_sha256 FROM documents WHERE id=?""", (ident,)).fetchone()
        if doc:
            documents[str(ident)] = dict(doc)
    return {"attempt": dict(row), "documents": documents}


def record_review(conn, attempt_id, action, reason, evidence, before, after, details=None):
    document_id = after.get("attempt", {}).get("document_id")
    cur = conn.execute("""INSERT INTO ingestion_reviews
        (attempt_id,document_id,action,reason,evidence,previous_state_json,next_state_json,details_json,created_at)
        VALUES (?,?,?,?,?,?,?,?,?)""", (attempt_id, document_id, action, reason, evidence,
            json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False),
            json.dumps(details or {}, ensure_ascii=False), now()))
    return cur.lastrowid


def _migrate_review_history(conn):
    if conn.execute("SELECT 1 FROM docs_schema_migrations WHERE version=?", (REVIEW_MIGRATION,)).fetchone():
        return
    for row in conn.execute("SELECT id,review_note FROM ingestion_attempts WHERE review_note!=''").fetchall():
        try:
            detail = json.loads(row["review_note"])
        except (TypeError, ValueError):
            detail = {}
        evidence = detail.get("evidence", "") if isinstance(detail, dict) else ""
        record_review(conn, row["id"], "legacy_review_snapshot", "preserved pre-history review state",
                      evidence, {}, review_state(conn, row["id"]), {"legacy_review_note": row["review_note"]})
    conn.execute("INSERT INTO docs_schema_migrations(version,applied_at) VALUES (?,?)", (REVIEW_MIGRATION, now()))


def review_history(conn, attempt_id: int) -> list[dict]:
    records = []
    for row in conn.execute("SELECT * FROM ingestion_reviews WHERE attempt_id=? ORDER BY id", (attempt_id,)):
        item = dict(row)
        for key in ("previous_state", "next_state", "details"):
            item[key] = json.loads(item.pop(key + "_json"))
        records.append(item)
    return records


def parse_version(value: str):
    match = re.fullmatch(r"(?:v(?:er)?\.?\s*)?(\d+(?:[._]\d+)*)([a-z]?)", value.strip(), re.I)
    if not match:
        return None
    nums = tuple(int(x) for x in re.split(r"[._]", match[1]))
    while len(nums) > 1 and nums[-1] == 0:
        nums = nums[:-1]
    return nums, match[2].lower()


def normalize_date(value: str) -> str | None:
    """Canonical ISO dates make legacy/supplied padding harmless to chronology."""
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date().isoformat()
    except (ValueError, TypeError, AttributeError):
        return None


def chronology(candidate: dict, previous) -> tuple[str, str]:
    """Only verified comparable evidence may authorize replacing an edition."""
    signs = []
    if candidate.get("date_verified") and previous["date_verified"]:
        a, b = normalize_date(candidate["doc_date"]), normalize_date(previous["doc_date"])
        if not a or not b:
            return "uncertain", "invalid_verified_date"
        signs.append((a > b) - (a < b))
    if candidate.get("version_verified") and previous["version_verified"]:
        a, b = parse_version(candidate["version"]), parse_version(previous["version"])
        if a is not None and b is not None:
            signs.append((a > b) - (a < b))
    nonzero = {s for s in signs if s}
    if len(nonzero) > 1:
        return "uncertain", "verified_date_version_conflict"
    if nonzero == {1}:
        return "newer", "verified_chronology_newer"
    if nonzero == {-1}:
        return "older", "verified_chronology_older"
    return "uncertain", "equal_or_unverified_chronology"


def related(conn, doc_id: int, limit: int = 12) -> list[dict]:
    # Relations refer to immutable document editions. Re-extraction creates a
    # new document ID for the SAME bytes; inherit its relation context virtually
    # without moving or duplicating those historical relation records. A new
    # edition (different bytes) must not inherit comments about the old text.
    lineage, seen = [], set()
    current_id, source_hash = doc_id, None
    while current_id and current_id not in seen and len(lineage) < 64:
        node = conn.execute("SELECT id,content_hash,extraction_parent_id FROM documents WHERE id=?",
                            (current_id,)).fetchone()
        if not node or (source_hash is not None and node["content_hash"] != source_hash):
            break
        source_hash = node["content_hash"]
        seen.add(current_id)
        lineage.append(current_id)
        current_id = node["extraction_parent_id"]
    if not lineage:
        return []
    values = ",".join("(?)" for _ in lineage)
    rows = conn.execute(f"""WITH lineage(id) AS (VALUES {values}), matches AS (
        SELECT r.*,
            CASE WHEN r.src IN (SELECT id FROM lineage) THEN r.src ELSE r.dst END AS source_document_id,
            CASE WHEN r.src IN (SELECT id FROM lineage) THEN r.dst ELSE r.src END AS other_document_id,
            CASE WHEN r.src IN (SELECT id FROM lineage) THEN 'outgoing' ELSE 'incoming' END AS direction
        FROM doc_relations r WHERE r.src IN (SELECT id FROM lineage) OR r.dst IN (SELECT id FROM lineage)
        ) SELECT r.id AS relation_id,r.tip,r.izvor,r.napomena,r.created_at,
        r.src AS original_src_document_id,r.dst AS original_dst_document_id,
        r.source_document_id,r.direction,
        d.id AS doc_id,d.family,d.title,d.version,d.status,d.source_path
        FROM matches r JOIN documents d ON d.id=r.other_document_id ORDER BY
        CASE r.tip WHEN 'contradicts' THEN 0 WHEN 'supersedes' THEN 1
        WHEN 'comments_on' THEN 2 ELSE 3 END,r.id LIMIT ?""", lineage + [limit]).fetchall()
    result = [dict(r) for r in rows]
    for relation in result:
        relation["inherited_from_document_id"] = (relation["source_document_id"]
            if relation["source_document_id"] != doc_id else None)
    doc = conn.execute("SELECT superseded_by FROM documents WHERE id=?", (doc_id,)).fetchone()
    replacement = doc[0] if doc else None
    if replacement and not any(r["doc_id"] == replacement and r["tip"] == "supersedes" for r in result):
        row = conn.execute("SELECT id AS doc_id,family,title,version,status,source_path FROM documents WHERE id=?",
                           (replacement,)).fetchone()
        if row:
            result.insert(0, {**dict(row), "relation_id": None, "tip": "supersedes",
                              "direction": "incoming", "izvor": "document_version_chain", "napomena": "",
                              "source_document_id": doc_id, "inherited_from_document_id": None})
    return result[:limit]


def provenance(conn, doc_id: int) -> dict:
    row = conn.execute("""SELECT source_path,content_hash,source_sha256,doc_date,date_provenance,
        date_verified,version_provenance,version_verified,extraction_quality,
        extraction_recipe_hash,page_coverage_json,activation_reason FROM documents WHERE id=?""", (doc_id,)).fetchone()
    if not row:
        return {}
    data = dict(row)
    data["page_coverage"] = json.loads(data.pop("page_coverage_json") or "{}")
    data["source_aliases"] = [dict(r) for r in conn.execute(
        "SELECT source_path,project,family,origin FROM document_sources WHERE document_id=? ORDER BY id LIMIT 20", (doc_id,))]
    return data


# A single allowlist protects weak-query learning and outcome telemetry alike.
USER_SOURCES = {"user", "observed", "production"}


def telemetry_allowed(enabled: bool, source: str) -> bool:
    return bool(enabled) and source.strip().lower() in USER_SOURCES


def search_event(conn, query, project, family, source, results, session_id="", task_id="") -> str:
    ident = str(uuid.uuid4())
    record = [{"doc_id": r["doc_id"], "chunk_id": r["chunk_id"], "rank": r["rank"],
               "score": r.get("score"), "status": r.get("status"),
               "source_path": r.get("source", {}).get("source_path", ""),
               "content_hash": r.get("source", {}).get("content_hash", "")} for r in results]
    ts = now()
    conn.execute("""INSERT INTO docs_search_events
        (id,query,project,family,source,session_id,task_id,results_json,created_at)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        (ident, query[:4000], project, family, source, session_id, task_id, json.dumps(record), ts))
    conn.executemany("""INSERT INTO docs_search_feedback
        (search_id,document_id,chunk_id,outcome,session_id,task_id,created_at)
        VALUES (?,?,?,'retrieved',?,?,?)""",
        [(ident, r["doc_id"], r["chunk_id"], session_id, task_id, ts) for r in results])
    return ident
