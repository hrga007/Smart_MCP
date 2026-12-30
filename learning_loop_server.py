"""
learning-loop-mcp — Self-improving memory & skill evolution MCP server for Codex.

Replicates and improves upon the Hermes Agent learning loop:
  Hermes                          ->  This server (improvements)
  ------------------------------------------------------------------
  Flat markdown memory files      ->  Typed memories with provenance,
                                      confidence, status and supersession links
  No conflict handling            ->  Contradiction detection on every write;
                                      the model is forced to reconcile
  Plain FTS5 session search       ->  Hybrid recall: BM25 with bounded freshness,
                                      confidence and explicit outcome feedback
  Agent edits skills directly     ->  Versioned skill PROPOSALS with diff,
                                      changelog, human review gate, rollback
  Periodic nudge injection        ->  Pull-based briefing: get_briefing() is
                                      the mandatory first call; unfolded
                                      lessons resurface until resolved

Transport: stdio (FastMCP). Storage: single SQLite file with FTS5.
No admin rights required. Windows-friendly (pure stdlib + fastmcp).

Run:  python learning_loop_server.py
Env:  LEARNING_LOOP_DB     (default: ~/.learning-loop/loop.db)
      LEARNING_LOOP_SKILLS (default: ~/.agents/skills)
"""

from __future__ import annotations

import difflib
import hashlib
import json
import math
import os
import re
import sqlite3
import time
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
import learning_upgrade as upgrade
import memory_topics as topics
import topic_engine
import topic_similarity
import evidence_health
import outcome_tracking
import casework

try:
    from fastmcp import FastMCP
except ImportError:  # older/alternative package layout
    from mcp.server.fastmcp import FastMCP

# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------

DB_PATH = Path(os.environ.get("LEARNING_LOOP_DB", "~/.learning-loop/loop.db")).expanduser()
SKILLS_DIR = Path(os.environ.get("LEARNING_LOOP_SKILLS", "~/.agents/skills")).expanduser()

MEMORY_KINDS = {"fact", "rule", "legal_source", "open_question"}

# Retired kinds. They mixed two axes: WHAT the content is (fact, procedure) and
# WHERE it came from (correction). Provenance now lives in `origin`, and every
# behavioural record is a `rule` whose `scope` says WHEN it must be present.
RETIRED_KINDS = {
    "procedure":  "kind='rule' + scope='activity' (+ activity='<radnja>')",
    "preference": "kind='rule' + scope='always' (ako vrijedi na svakom zadatku)",
    "correction": "kind='rule' + origin='user_correction' (ili kind='fact' ako je "
                  "sadrzaj cinjenica, a ne uputa o ponasanju)",
}

# The third axis: WHEN a record must be present. Only rules may leave 'topic' —
# facts and legal sources are always fetched by topic, which is what FTS is for.
MEMORY_SCOPES = {"always", "activity", "topic"}
ACTIVITIES = {"mail_search", "drafting", "corpus_ingest", "sweep_coverage",
              "connector_troubleshooting"}
MEMORY_ORIGINS = {"user_correction", "observed", "document"}

# Hard cap on the always-loaded rule set. Without it the set regrows to the 59
# rules that made the old design fail: every rule added lowers the odds of all
# the others firing. The cap belongs in code, not in discipline.
ALWAYS_SCOPE_LIMIT = 10

HALF_LIFE_DAYS = 90.0          # recency half-life for recall scoring
CONFLICT_PROBE_LIMIT = 5       # how many similar memories to surface on write

mcp = FastMCP("learning-loop")

# ----------------------------------------------------------------------------
# Storage
# ----------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id            INTEGER PRIMARY KEY,
    kind          TEXT NOT NULL,
    project       TEXT DEFAULT '',            -- '' = cross-project (global)
    scope         TEXT DEFAULT 'topic',       -- always | activity | topic (rules only)
    activity      TEXT DEFAULT '',            -- csv of ACTIVITIES, only when scope='activity'
    origin        TEXT DEFAULT '',            -- user_correction | observed | document
    content       TEXT NOT NULL,
    context       TEXT DEFAULT '',
    citation      TEXT DEFAULT '',
    confidence    REAL DEFAULT 0.8,
    status        TEXT DEFAULT 'active',      -- active | superseded | deprecated
    superseded_by INTEGER REFERENCES memories(id),
    source_session INTEGER,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    access_count  INTEGER DEFAULT 0,
    last_accessed TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content, context, kind, content='memories', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, context, kind)
    VALUES (new.id, new.content, new.context, new.kind);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, context, kind)
    VALUES ('delete', old.id, old.content, old.context, old.kind);
    INSERT INTO memories_fts(rowid, content, context, kind)
    VALUES (new.id, new.content, new.context, new.kind);
END;

CREATE TABLE IF NOT EXISTS sessions (
    id         INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    ended_at   TEXT,
    summary    TEXT DEFAULT ''
);
CREATE VIRTUAL TABLE IF NOT EXISTS sessions_fts USING fts5(
    summary, content='sessions', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS sessions_au AFTER UPDATE ON sessions BEGIN
    INSERT INTO sessions_fts(sessions_fts, rowid, summary)
    VALUES ('delete', old.id, old.summary);
    INSERT INTO sessions_fts(rowid, summary) VALUES (new.id, new.summary);
END;
CREATE TRIGGER IF NOT EXISTS sessions_ai AFTER INSERT ON sessions BEGIN
    INSERT INTO sessions_fts(rowid, summary) VALUES (new.id, new.summary);
END;

CREATE TABLE IF NOT EXISTS lessons (
    id         INTEGER PRIMARY KEY,
    session_id INTEGER REFERENCES sessions(id),
    lesson     TEXT NOT NULL,
    target     TEXT DEFAULT '',               -- suggested destination (skill name / 'memory')
    status     TEXT DEFAULT 'new',            -- new | folded | dismissed
    resolution_note TEXT DEFAULT '',          -- how it was resolved (never mix into target)
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS lessons_fts USING fts5(
    lesson, content='lessons', content_rowid='id', tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS lessons_ai AFTER INSERT ON lessons BEGIN
    INSERT INTO lessons_fts(rowid, lesson) VALUES (new.id, new.lesson);
END;
CREATE TRIGGER IF NOT EXISTS lessons_au AFTER UPDATE ON lessons BEGIN
    INSERT INTO lessons_fts(lessons_fts, rowid, lesson)
    VALUES ('delete', old.id, old.lesson);
    INSERT INTO lessons_fts(rowid, lesson) VALUES (new.id, new.lesson);
END;
CREATE TRIGGER IF NOT EXISTS lessons_ad AFTER DELETE ON lessons BEGIN
    INSERT INTO lessons_fts(lessons_fts, rowid, lesson)
    VALUES ('delete', old.id, old.lesson);
END;

CREATE TABLE IF NOT EXISTS skill_proposals (
    id          INTEGER PRIMARY KEY,
    skill_name  TEXT NOT NULL,
    change_type TEXT NOT NULL,                -- create | patch | rewrite
    old_str     TEXT,
    new_str     TEXT,
    full_content TEXT,
    changelog   TEXT NOT NULL,
    diff        TEXT DEFAULT '',
    status      TEXT DEFAULT 'proposed',      -- proposed | applied | rejected
    session_id  INTEGER,
    created_at  TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS skill_versions (
    id          INTEGER PRIMARY KEY,
    skill_name  TEXT NOT NULL,
    version     INTEGER NOT NULL,
    content     TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    changelog   TEXT DEFAULT '',
    proposal_id INTEGER,
    created_at  TEXT NOT NULL
);
"""


_schema_lock = threading.RLock()
_skill_lock = threading.RLock()


def _split_resolution_notes(conn: sqlite3.Connection) -> None:
    """One-off: resolve_lesson used to APPEND the resolution note to 'target',
    so a closed lesson carried 'memory [long note...]' as its destination. That
    broke grouping by target and blew up listings. Move those notes into
    resolution_note and give target its meaning back. Idempotent: only rows
    still carrying the ' [...]' suffix are touched."""
    rows = conn.execute(
        "SELECT id, target FROM lessons WHERE target LIKE '% [%]'").fetchall()
    for r in rows:
        head, _, note = (r["target"] or "").partition(" [")
        conn.execute("UPDATE lessons SET target=?, resolution_note=? WHERE id=?",
                     (head, note[:-1], r["id"]))
    if rows:
        conn.commit()


def _backfill_lessons_fts(conn: sqlite3.Connection) -> None:
    """Build the lessons index for rows written before lessons_fts existed.
    The triggers only cover new writes, so an index created over an already
    populated table starts out empty. Runs once per process; 'rebuild' over a
    few hundred rows is instant. (A plain INSERT..SELECT cannot be used: on an
    external-content FTS table a non-MATCH query reads the content table, so
    "id NOT IN (SELECT rowid FROM lessons_fts)" is always empty.)"""
    try:
        indexed = conn.execute("SELECT count(*) FROM lessons_fts_docsize").fetchone()[0]
        if indexed >= conn.execute("SELECT count(*) FROM lessons").fetchone()[0]:
            return
    except sqlite3.OperationalError:
        pass  # shadow table missing -> rebuild unconditionally
    conn.execute("INSERT INTO lessons_fts(lessons_fts) VALUES ('rebuild')")
    conn.commit()


def db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        if not topics.ready(conn):
            with _schema_lock:
                if not topics.ready(conn):
                    _initialize_schema(conn)
        casework.ensure(conn)
        return conn
    except Exception:
        conn.close()
        raise


def _initialize_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    try:  # migration for databases created before project scoping
        conn.execute("ALTER TABLE memories ADD COLUMN project TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:  # migration for ledgers written before resolution notes were split out
        conn.execute("ALTER TABLE lessons ADD COLUMN resolution_note TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    # Migration for databases written before rules were split off from knowledge.
    # The defaults keep every existing row behaving exactly as it did: scope
    # 'topic' means "fetched by topic", which is what all of them did already.
    for _col, _default in (("scope", "'topic'"), ("activity", "''"), ("origin", "''")):
        try:
            conn.execute(f"ALTER TABLE memories ADD COLUMN {_col} TEXT DEFAULT {_default}")
        except sqlite3.OperationalError:
            pass
    _backfill_lessons_fts(conn)
    _split_resolution_notes(conn)
    upgrade.migrate(conn)
    topics.migrate(conn)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def days_since(ts: str) -> int:
    """Whole days between an ISO timestamp and now (0 if unparsable)."""
    try:
        return max((datetime.now(timezone.utc) - datetime.fromisoformat(ts)).days, 0)
    except (TypeError, ValueError):
        return 0


# Stop-rijeci: jedan popis za cijeli server. Kanonski zivi u docs.py (korpusna
# pretraga ga koristi od pocetka); ovdje se posudjuje da se dva popisa ne
# raziđu. Bez docs sloja pretraga radi kao i prije, samo bez filtriranja.
try:
    # Podaci se NE dupliciraju: stop-rijeci, akronimi i prag rijetkosti zive u
    # docs.py i posudjuju se. Logika pretrage je zasebna jer su i tablice
    # zasebne (docs.db/chunks_fts vs loop.db/memories_fts) — ista funkcija ne
    # bi mogla posluziti obje.
    from docs import (STOPWORDS as _STOPWORDS, AKRONIMI as _AKRONIMI,
                      _DF_PRAG as _DF_PRAG)
except Exception:  # docs je neobavezan sloj
    _STOPWORDS: frozenset[str] = frozenset()
    _AKRONIMI: frozenset[str] = frozenset()
    _DF_PRAG = 0.35

# Iz koje se tablice broji ukupan broj zapisa za svaki FTS indeks.
_FTS_IZVOR = {"memories_fts": "memories", "lessons_fts": "lessons",
              "sessions_fts": "sessions"}


def fts_terms(query: str) -> list[str]:
    """Sadrzajni pojmovi upita, kao FTS5 izrazi. Pojmovi dulji od 5 znakova
    traze se kao prefiks bez zadnja dva znaka — blago skracivanje koje hvata
    hrvatske padeze (projektna ~ projektnu).

    Funkcijske rijeci ispadaju prve. U OR-upitu stop-rijec nije samo beskorisna
    nego stetna: "u" se podudara s pola tablice, pa svaki redak postane kandidat
    i bm25 rangira po sumu. Odbacivanje prije ogranicenja broja pojmova sprjecava
    i da pojedu proracun — "Kako se u sustavu prijavljuje korisnik" trosio je
    3 od 12 mjesta na rijeci bez znacenja.

    Akronimi pisani VELIKIM slovima prezivljavaju filtriranje: "SE" je Svedska,
    "se" je povratna zamjenica; "IT" je informatika i Italija, "it" je engleska
    zamjenica; "CE" je oznaka sukladnosti, "ce" pomocni glagol."""
    izrazi: list[str] = []
    vidjeno: set[str] = set()
    for t in re.findall(r"[\w\u0100-\u017F]+", query, re.UNICODE):
        akronim = t.upper() == t and t in _AKRONIMI
        if not akronim and (len(t) < 2 or t.lower() in _STOPWORDS):
            continue
        izraz = f'"{t[:-2]}"*' if len(t) > 5 else f'"{t}"'
        if izraz in vidjeno:          # 'pretraga'/'pretragu' daju isti izraz
            continue
        vidjeno.add(izraz)
        izrazi.append(izraz)
        if len(izrazi) == 12:
            break
    return izrazi


def fts_escape(query: str) -> str:
    """OR nad svim sadrzajnim pojmovima, bez pristupa bazi. Za pozive koji
    nemaju vezu pri ruci; inace koristiti fts_query() koji jos i prorjeduje."""
    return " OR ".join(fts_terms(query)) or '""'


def fts_query(conn: sqlite3.Connection, query: str,
              fts_table: str = "memories_fts") -> str:
    """Kao fts_escape, ali odbaci pojmove koji se pojavljuju u previse zapisa.

    Isti postupak koji korpusna pretraga (search_docs) koristi od pocetka, samo
    nad tablicama memorije — prag je posudjen iz docs.py da se ne raziđe.
    Rijedak pojam nosi signal, cest je sum: "usluga" se u ovoj bazi nalazi
    posvuda i njegovo prisustvo ne govori nista o tome je li zapis relevantan.
    Ako su SVI pojmovi cesti (upit je opcenit), zadrzavaju se tri najrjedja —
    bolje uzak promasaj nego pretraga po cijeloj tablici."""
    izrazi = fts_terms(query)
    if not izrazi or fts_table not in _FTS_IZVOR:
        return " OR ".join(izrazi) or '""'
    ukupno = conn.execute(
        f"SELECT count(*) FROM {_FTS_IZVOR[fts_table]}").fetchone()[0] or 1
    prag = _DF_PRAG * ukupno
    rang: list[tuple[int, str]] = []
    for izraz in izrazi:
        try:
            df = conn.execute(
                f"SELECT count(*) FROM {fts_table} WHERE {fts_table} MATCH ?",
                (izraz,)).fetchone()[0]
        except sqlite3.OperationalError:
            df = 0
        rang.append((df, izraz))
    rang.sort()
    korisni = [x for df, x in rang if 0 < df <= prag]
    if not korisni:
        korisni = [x for df, x in rang if df][:3]
    return " OR ".join(korisni) or '""'


def current_session(conn: sqlite3.Connection, session_id: int | None = None,
                    task_id: str = "", client_id: str = "", create: bool = True) -> int | None:
    """Explicit task identity only; never adopt another task's global session."""
    return upgrade.session(conn, session_id, task_id, client_id, create)


DISCUSSION_FACT_LABELS = frozenset({
    "Ideja", "Prijedlog", "Stručno mišljenje", "Radni dogovor",
    "Formalna odluka", "Implementirano", "Napušteno ili zamijenjeno",
})


def _discussion_label(kind: str, content: str, citation: str) -> str:
    """Expose an explicit annotation only. It never grants validity or authority."""
    prefix, separator, claim = (content or "").partition("] ")
    if not separator or not prefix.startswith("[") or not claim.strip():
        return ""
    label = prefix[1:]
    if kind == "fact" and label in DISCUSSION_FACT_LABELS:
        return label
    if kind == "legal_source" and label == "Pravna obveza" and (citation or "").strip():
        return label
    return ""


def mem_dict(row: sqlite3.Row, score: float | None = None, source_health: dict | None = None) -> dict:
    d = {
        "id": row["id"], "kind": row["kind"], "project": row["project"],
        "content": row["content"],
        "context": row["context"], "citation": row["citation"],
        "confidence": row["confidence"], "status": row["status"],
        "created_at": row["created_at"], "access_count": row["access_count"],
    }
    label = _discussion_label(d["kind"], d["content"], d["citation"])
    if label:
        d["discussion_status"] = label
    else:
        match = re.match(r"^\[([^\]\n]{1,70})\] \S", d["content"].strip())
        if match:
            name = match[1]
            d["record_label"] = name
            if d["kind"]=="open_question" and name in DISCUSSION_FACT_LABELS:
                d["discussion_context"] = name
            if name in {"Implementirano u testu", "Implementirano u pilotu", "Implementirano u produkciji"}:
                d["reported_environment"] = {"testu":"test","pilotu":"pilot","produkciji":"production"}[name.split()[-1]]

    if "superseded_by" in row.keys() and row["superseded_by"] is not None:
        d["superseded_by"] = row["superseded_by"]
    if "matched_previous_id" in row.keys():
        d["matched_previous_id"] = row["matched_previous_id"]
    # Only carried when they say something: 'topic'/'' is the default for the
    # ~500 knowledge rows and would be noise in every payload.
    for col, default in (("scope", "topic"), ("activity", ""), ("origin", "")):
        val = row[col] if col in row.keys() else default
        if val and val != default:
            d[col] = val
    for col in ("verified_at", "valid_from", "valid_to", "validity_status", "work_status",
                "due_at", "due_source_ref", "review_at", "review_reason"):
        if col in row.keys() and row[col]:
            d[col] = row[col]
    d["effective_validity"] = upgrade.effective_validity(d,now())
    if score is not None:
        d["score"] = round(score, 10)
    return evidence_health.annotate(d, source_health) if source_health is not None else d


# ----------------------------------------------------------------------------
# Hybrid recall scoring: lexical relevance, bounded freshness and actual outcomes
# ----------------------------------------------------------------------------

def hybrid_score(bm25: float, created_at: str, access_count: int, confidence: float,
                 kind: str = "fact", verified_at: str = "", utility: float = 0.0) -> float:
    """FTS5 is negative: more negative means stronger relevance.

    Legacy access_count is retained for history but deliberately ignored. Age is
    a bounded freshness hint, never proof of legal validity. Explicit useful or
    corrected outcomes have a small bounded effect; exposure has none.
    """
    relevance = max(-float(bm25), 0.0)
    half_life = {"open_question": 45.0, "fact": 180.0}.get(kind)
    age = days_since(verified_at or created_at)
    freshness = 1.0 if half_life is None else 0.8 + 0.2 * math.pow(0.5, age / half_life)
    trust = 0.75 + 0.25 * max(0.0, min(float(confidence), 1.0))
    return relevance * freshness * trust * (1.0 + max(-0.2, min(utility, 0.15)))


def _source_health(conn, rows):
    path = Path(os.environ.get('LEARNING_LOOP_DOCS_DB', str(DB_PATH.parent / 'docs.db')))
    return evidence_health.inspect(conn, [r['id'] for r in rows], path)


def _pending_outcomes(conn, session_id):
    path = Path(os.environ.get('LEARNING_LOOP_DOCS_DB', str(DB_PATH.parent / 'docs.db')))
    return outcome_tracking.pending(conn, session_id, path)


def _memory_score(row: sqlite3.Row, source_health: dict, counts: dict) -> float:
    score = hybrid_score(row["rank"], row["created_at"], row["access_count"], row["confidence"],
                         row["kind"], row["verified_at"] or "", upgrade.utility_from_counts(counts))
    if source_health['needs_review'] or upgrade.effective_validity(dict(row),now()) in {"expired","needs_review","not_yet_valid","review_due"}:
        score *= 0.5
    elif row['origin'] == 'user_correction' and row['kind'] in {'fact', 'rule'}:
        # A tie-breaker, not an override of source validity or negative feedback.
        if not counts.get('corrected'):
            score *= 1.08
    return score


def _include_corrections(conn, rows, expression, project, kind='', *, briefing=False):
    """Resolve old vocabulary through explicit same-scope replacement links.

    Only the active correction can enter ranking, feedback and the response.
    No fuzzy join on topic or actor, and no FTS match on old contexts.
    """
    clauses = ["m.status='superseded'", "m.kind IN ('fact','rule')"]
    params = ['content : (' + expression + ')']
    if briefing:
        clauses.append("m.kind='fact'")
    if kind:
        clauses.append("m.kind=?")
        params.append(kind)
    if project:
        clauses.append("(m.project=? OR m.project='')")
        params.append(project)
    old = conn.execute(f"""SELECT m.id,m.superseded_by,m.kind,m.project,m.scope,m.activity,
                    bm25(memories_fts) AS rank FROM memories_fts
                    JOIN memories m ON m.id=memories_fts.rowid
                    WHERE memories_fts MATCH ? AND {' AND '.join(clauses)}
                    ORDER BY rank LIMIT 32""", params).fetchall()
    by_id = {r['id']: r for r in rows}
    for source in old:
        target = source['superseded_by']
        seen = {source['id']}
        while target and target not in seen and len(seen) <= 32:
            seen.add(target)
            row = conn.execute("SELECT *, ? AS rank FROM memories WHERE id=?",
                               (source['rank'] * 0.85, target)).fetchone()
            if not row or any(row[k] != source[k] for k in ('kind','project','scope','activity')):
                break
            if row['status'] == 'superseded':
                target = row['superseded_by']
                continue
            if (row['status'] == 'active' and row['origin'] == 'user_correction'
                    and upgrade.effective_validity(dict(row), now()) in {'current','unverified'}
                    and (target not in by_id or row['rank'] < by_id[target]['rank'])):
                by_id[target] = dict(row, matched_previous_id=source['id'])
            break
    return list(by_id.values())


def _rank_candidates(conn, rows, limit):
    health = _source_health(conn, rows)
    counts = upgrade.outcome_counts(conn, [r["id"] for r in rows])
    ranked = sorted(((_memory_score(r, health[r["id"]], counts[r["id"]]), r) for r in rows),
                    key=lambda pair: -pair[0])[:limit]
    return ranked, health, counts


# ============================================================================
# 1. BRIEFING — the pull-based nudge (mandatory first call of every session)
# ============================================================================

@mcp.tool()
def get_briefing(topic: str = "", project: str = "", session_id: int | None = None,
                 task_id: str = "", client_id: str = "") -> str:
    """MANDATORY FIRST CALL of every session. Returns the learning-loop state:
    Use exact topic Morning Presweep or Evening Presweep for a shared incremental window.
    Returns top relevant memories, unresolved lessons from past sessions, and pending
    skill proposals awaiting human review. If 'topic' is given, memories are
    filtered by relevance to it. If 'project' is given, returns that project's
    memories plus cross-project (global) ones, and that project's open
    questions. After reading the briefing, act on unresolved lessons when the
    current task touches them (fold into a skill proposal or memory, or dismiss)."""
    conn = db()
    try:
        sid = current_session(conn, session_id, task_id, client_id)
    except ValueError as exc:
        conn.close()
        return json.dumps({"error": str(exc)})
    proj = project.strip().lower()
    proj_filter = " AND (m.project = ? OR m.project = '')" if proj else ""

    # Rules and knowledge are separated by RETRIEVAL, not by table: the ranked
    # block below carries knowledge only (kind <> 'rule'), while rules arrive
    # through their own channels — always-scope here, activity-scope via
    # rules_for(). Letting rules into the ranked block re-creates the very
    # crowding this redesign removes, only with rules now squeezing out the
    # knowledge: fts_escape keeps 1-2 letter words as literal terms, so a
    # Croatian "u" in the topic matches half the table. Topic search was never a
    # safety net for rules anyway — a rule covering a blind spot has no topic by
    # definition, so it would only ever be caught by lexical accident. A rule
    # that covers a blind spot has no topic by definition — to fetch it by topic
    # you would already need to know the thing the rule exists to deliver.
    rules_always = [mem_dict(r) for r in conn.execute(
        """SELECT * FROM memories
           WHERE status = 'active' AND kind = 'rule' AND scope = 'always'
           ORDER BY id"""
    ).fetchall()]

    if topic.strip():
        expression = fts_query(conn, topic)
        rows = conn.execute(
            f"""SELECT m.*, bm25(memories_fts) AS rank FROM memories_fts
               JOIN memories m ON m.id = memories_fts.rowid
               WHERE memories_fts MATCH ? AND m.status = 'active'
                 AND m.kind <> 'rule'{proj_filter}
               ORDER BY rank LIMIT 30""",
            ((expression, proj) if proj else (expression,)),
        ).fetchall()
        rows = _include_corrections(conn, rows, expression, proj, briefing=True)
        scored, health, _ = _rank_candidates(conn, rows, 10)
        memories = [mem_dict(r, s, health[r['id']]) for s, r in scored]
    else:
        proj_filter2 = " AND (project = ? OR project = '')" if proj else ""
        rows = conn.execute(
            f"""SELECT * FROM memories WHERE status = 'active'
               AND kind <> 'rule'{proj_filter2}
               ORDER BY (SELECT COALESCE(SUM(CASE event WHEN 'helpful' THEN 1 WHEN 'corrected' THEN -2 ELSE 0 END),0)
                         FROM knowledge_feedback f WHERE f.memory_id=memories.id AND f.origin IN ('observed','user_correction')) DESC,
                        confidence DESC, created_at DESC LIMIT 10""",
            ((proj,) if proj else ()),
        ).fetchall()
        health = _source_health(conn, rows)
        memories = [mem_dict(r, source_health=health[r['id']]) for r in rows]

    open_total = conn.execute(
        "SELECT COUNT(*) FROM lessons WHERE status = 'new'").fetchone()[0]
    # Head AND tail: with a plain "ORDER BY id DESC LIMIT 10" the oldest lessons
    # can never surface, so the tail of the ledger is never worked off.
    relevant = []
    if topic.strip():
        relevant = conn.execute(
            """SELECT l.id,l.lesson,l.target,l.created_at,l.priority,l.project,
                      bm25(lessons_fts) AS rank
               FROM lessons_fts JOIN lessons l ON l.id=lessons_fts.rowid
               WHERE lessons_fts MATCH ? AND l.status='new'
                 AND (?='' OR l.project=? OR l.project='')
               ORDER BY l.priority,rank LIMIT 6""",
            (fts_query(conn,topic,"lessons_fts"),proj,proj)).fetchall()
    newest = conn.execute(
        "SELECT id, lesson, target, created_at, priority, project FROM lessons WHERE status = 'new' "
        "AND (?='' OR project=? OR project='') ORDER BY priority,id DESC LIMIT 4",(proj,proj)).fetchall()
    oldest = conn.execute(
        "SELECT id, lesson, target, created_at, priority, project FROM lessons WHERE status = 'new' "
        "AND (?='' OR project=? OR project='') ORDER BY id ASC LIMIT 2",(proj,proj)).fetchall()
    lessons, seen = [], set()
    for r in list(relevant) + list(oldest) + list(newest):
        if r["id"] not in seen:
            seen.add(r["id"])
            lessons.append(dict(r))
    lessons_oldest_days = days_since(oldest[0]["created_at"]) if oldest else 0
    pending_outcomes = _pending_outcomes(conn, sid)
    proposals = [dict(r) for r in conn.execute(
        """SELECT id, skill_name, change_type, changelog, created_at
           FROM skill_proposals WHERE status = 'proposed' ORDER BY id DESC LIMIT 10"""
    ).fetchall()]
    open_q = [mem_dict(r) for r in conn.execute(
        f"""SELECT * FROM memories WHERE status='active' AND kind='open_question'
           AND work_status NOT IN ('resolved','cancelled')
           {"AND (project = ? OR project = '')" if proj else ""}
           ORDER BY CASE WHEN review_at<>'' AND review_at<=? THEN 0 ELSE 1 END,
                    CASE WHEN due_at<>'' THEN 0 ELSE 1 END,due_at,created_at DESC LIMIT 8""",
        ((proj,now()) if proj else (now(),)),
    ).fetchall()]
    topics.annotate(conn, [*memories, *open_q])
    casework.annotate(conn, [*memories, *open_q])
    topic_review = sweep_state = None
    if "presweep" in topic.casefold() or "tjedni backfill" in topic.casefold():
        sweep_state = casework.sweep_state(conn)
        sweep_state["default_window"] = casework.schedule_context(conn, sid, topic, now())
        with conn:
            conn.execute("INSERT OR IGNORE INTO topic_sweeps VALUES(?)",(sid,))
        topic_review = topic_similarity.scheduled(conn,sid)
    conn.close()

    reminder = (
        f"Preserve task provenance: pass session_id={sid} to recall, remember, knowledge_feedback and log_session. "
        "Primijeni rules_always unutar njihova opsega. Za cjelovite preglede primijeni sweep_coverage. Prije nego zapocnes "
        "radnju (pretraga poste, pisanje nacrta, unos u korpus...) pozovi "
        "rules_for(<radnja>) i primijeni i ta pravila. "
        "During this session: (1) call remember() when you learn a durable fact or "
        "rule; for an explicit user correction replacing one known fact/rule, use remember "
        "with origin=user_correction, corrects_id and user evidence. Never infer a replacement "
        "from similarity or an edited draft. (2) if remember() returns conflicts, review them and ask if unresolved; "
        "(3) when you discover a better workflow or the user corrects your approach, "
        "call propose_skill_change(); (4) end the session with log_session() "
        "including lessons learned."
    )
    if open_total > 40:
        reminder += (
            f" The lesson ledger holds {open_total} open entries, the oldest one "
            f"{lessons_oldest_days} days old. Close only reviewed lessons with a documented "
            "outcome (resolve_lesson / resolve_lessons_bulk)."
        )

    return json.dumps({
        "session_id": sid,
        "task_id": task_id, "client_id": client_id,
        "session_protocol": "Pass this session_id to recall, remember, feedback and log_session. Unscoped calls never reuse another task's session.",
        "rules_always": rules_always,
        "memories": memories,
        "unresolved_lessons": lessons,
        "lessons_open_total": open_total,
        "lessons_oldest_days": lessons_oldest_days,
        "pending_skill_proposals": proposals,
        "pending_outcomes": pending_outcomes,
        "open_questions": open_q,
        "protocol_reminder": reminder,
        "topic_review": topic_review,
        **({"sweep":sweep_state} if sweep_state else {}),
    }, ensure_ascii=False, indent=2)


# ============================================================================
# 2. MEMORY — typed, provenance-tracked, conflict-checked
# ============================================================================

@mcp.tool()
def remember(kind: str, content: str, context: str = "",
             citation: str = "", confidence: float = 0.8, project: str = "",
             scope: str = "topic", activity: str = "", origin: str = "",
             evidence: list[dict] | None = None, verified_at: str = "",
             valid_from: str = "", valid_to: str = "", validity_status: str = "unverified",
             work_status: str = "", due_at: str = "", due_source_ref: str = "",
             review_at: str = "", review_reason: str = "",
             session_id: int | None = None, task_id: str = "", client_id: str = "",
             topic_id: int | None = None, related_memory_id: int | None = None,
             case_info: dict | None = None, discussion_status: str = "",
             corrects_id: int | None = None) -> str:
    """Persist a durable piece of knowledge or a rule of behaviour. For a confirmed
    continuation pass topic_id or related_memory_id from the same project and family.
    For uncertain subjects verify suggest_memory_topics and topic_history first. Call this
    whenever you learn something worth keeping across sessions: a fact, a legal
    source, an open question, or a rule (a user preference, a working procedure,
    or a correction the user made to your approach).

    kind: one of fact | rule | legal_source | open_question.
    corrects_id: ONLY for a direct, explicit user correction that fully replaces
      a known fact or rule now. Pass origin='user_correction', the same kind,
      project, scope and activity, and evidence with source_type='user' and
      source_ref. Saves the correction and retires the old statement atomically.
      For additions, uncertain scope, edits to drafts or suggestions omit it.
    discussion_status: optional explicit Croatian label for a fact or cited legal_source.
    case_info: optional fact/question object with source, action, owner,
      responsibility (self_explicit/team/inferred/other/unknown), environment,
      phase and dependency. Omit unknown values. Never infer assignments from a project.
      Use kind='rule' for anything that tells you HOW TO ACT. Use kind='fact'
      for anything that tells you HOW THE WORLD IS — even when you learned it
      from a correction (who someone is, which body is competent, a date).

    scope: WHEN this record must be present. Only kind='rule' may leave 'topic'.
      'always'   — applies to every task; loaded in every briefing without
                   search. HARD CAP of 10 records; reserve it for rules whose
                   absence would go unnoticed because you would not know to
                   look for them.
      'activity' — applies when a given activity starts; fetched by
                   rules_for(activity), not by topic.
      'topic'    — the default; fetched by topic through FTS (all knowledge).
    activity: comma-separated activity tags, REQUIRED when scope='activity'.
      One of: mail_search, drafting, corpus_ingest, sweep_coverage,
      connector_troubleshooting.
    origin: where this came from — user_correction | observed | document.
      Provenance is NOT a kind: "The user corrected me" says where it came from,
      not what it is.

    content: one self-contained statement (atomic — split compound knowledge).
    context: when/where this applies (domain, constraint).
    citation: REQUIRED for kind=legal_source (exact regulation/article reference).
    confidence: 0.0-1.0; use <0.6 for tentative knowledge.
    evidence: structured source references, e.g. [{'source_type':'document',
      'document_id':12,'chunk_id':34,'quote':'exact excerpt'}] or
      {'source_type':'mail','mail_entry_id':'...','mail_store_id':'...'}.
      user/observation sources require source_ref; url sources require uri.
      Document IDs and optional exact quotes are validated read-only. This
      checks reference integrity, not claim truth. verified_at/current status
      requires evidence; valid_from/valid_to express sourced temporal validity.
    work_status: open_question only (open/in_progress/blocked/resolved/cancelled).
      due_at requires due_source_ref; review_at requires review_reason. Never
      infer deadlines or resolution from age. Dates: ISO with timezone or date.
      Date-only valid_to/due_at include the entire UTC day; other date-only
      fields begin at UTC midnight. Supply timezone-qualified datetimes for
      local legal/deadline boundaries.
    topic_id: use the existing stream from recall/list_memory_topics when the
      subject is certain. Omit for automatic grouping. This never updates
      validity, resolves a conflict, or supersedes an earlier statement.
    session_id: pass get_briefing's id. Unscoped calls have NULL attribution.
    project: project slug this knowledge belongs to (e.g. 'project-alpha',
    'project-beta'). Leave EMPTY for cross-project knowledge (rules and
    corrections that apply everywhere).

    IMPORTANT: the response may contain 'potential_conflicts' — existing
    memories similar to the new one. You MUST review them: if the new memory
    contradicts or updates an old one, immediately call
    reconcile(new_id, old_id, action)."""
    kind = kind.strip().lower()
    if not content.strip():
        return json.dumps({"error": "content must not be empty"})
    if discussion_status:
        tag = discussion_status.strip()
        candidate = content.strip()
        if not candidate.startswith("["):
            candidate = f"[{tag}] {candidate}"
        if not tag or _discussion_label(kind, candidate, citation) != tag:
            return json.dumps({"error":"unsupported or conflicting discussion_status for this kind"})
        content = candidate
    if not math.isfinite(confidence):
        return json.dumps({"error": "confidence must be finite"})
    if kind in RETIRED_KINDS:
        return json.dumps({
            "error": f"kind='{kind}' vise ne postoji — koristi {RETIRED_KINDS[kind]}",
            "valid_kinds": sorted(MEMORY_KINDS),
        }, ensure_ascii=False)
    if kind not in MEMORY_KINDS:
        return json.dumps({"error": f"kind must be one of {sorted(MEMORY_KINDS)}"})
    if kind == "legal_source" and not citation.strip():
        return json.dumps({"error": "kind=legal_source requires a citation (regulation + article)."})

    scope = scope.strip().lower() or "topic"
    origin = origin.strip().lower()
    if scope not in MEMORY_SCOPES:
        return json.dumps({"error": f"scope must be one of {sorted(MEMORY_SCOPES)}"})
    if scope != "topic" and kind != "rule":
        return json.dumps({
            "error": f"scope='{scope}' dopusten je samo uz kind='rule'; "
                     f"kind='{kind}' se uvijek dohvaca po temi (scope='topic').",
        }, ensure_ascii=False)
    if origin and origin not in MEMORY_ORIGINS:
        return json.dumps({"error": f"origin must be empty or one of {sorted(MEMORY_ORIGINS)}"})

    acts = [a.strip().lower() for a in activity.split(",") if a.strip()]
    if scope == "activity" and not acts:
        return json.dumps({
            "error": "scope='activity' trazi neprazan 'activity'.",
            "allowed_activities": sorted(ACTIVITIES),
        }, ensure_ascii=False)
    if acts and scope != "activity":
        return json.dumps({
            "error": f"'activity' se upisuje samo uz scope='activity' (zadano: scope='{scope}').",
        }, ensure_ascii=False)
    if set(acts) - ACTIVITIES:
        return json.dumps({
            "error": f"nepoznate radnje: {sorted(set(acts) - ACTIVITIES)}",
            "allowed_activities": sorted(ACTIVITIES),
        }, ensure_ascii=False)
    activity = ",".join(dict.fromkeys(acts))   # normalised: no spaces, no repeats

    try:
        refs = upgrade.evidence_records(evidence, Path(os.environ.get("LEARNING_LOOP_DOCS_DB", str(DB_PATH.parent / "docs.db"))))
        review = upgrade.validate_review(kind, dict(verified_at=verified_at,valid_from=valid_from,
            valid_to=valid_to,validity_status=validity_status,work_status=work_status or ("open" if kind=="open_question" else ""),
            due_at=due_at,due_source_ref=due_source_ref,review_at=review_at,review_reason=review_reason),bool(refs))
    except (ValueError, TypeError, sqlite3.Error) as exc:
        return json.dumps({"error": str(exc)})
    conn = db()
    try:
        sid = current_session(conn,session_id,task_id,client_id,create=False)
    except ValueError as exc:
        conn.close()
        return json.dumps({"error": str(exc)})
    conn.execute("BEGIN IMMEDIATE")
    if corrects_id is not None:
        try:
            if (type(corrects_id) is not int or corrects_id <= 0 or origin != 'user_correction'
                    or kind not in {'fact', 'rule'} or not any(e['source_type']=='user' for e in refs)):
                raise ValueError("corrects_id requires explicit user evidence and origin=user_correction on a fact or rule")
            old = conn.execute("SELECT * FROM memories WHERE id=?", (corrects_id,)).fetchone()
            if (not old or old['kind'] != kind or old['project'] != project.strip().lower()
                    or old['scope'] != scope or set(old['activity'].split(',')) != set(activity.split(','))):
                raise ValueError("Correction must match the original kind, project, scope and activity")
            activity = old['activity']
            if old['status'] != 'active':
                previous = conn.execute("SELECT * FROM memories WHERE id=?", (old['superseded_by'],)).fetchone()
                if (old['status'] == 'superseded' and previous and previous['status']=='active'
                        and previous['origin']=='user_correction' and previous['content']==content.strip()
                        and all(previous[k]==old[k] for k in ('kind','project','scope','activity'))):
                    conn.rollback()
                    conn.close()
                    return json.dumps(dict(duplicate=True, existing_id=previous['id'], corrects_id=corrects_id))
                raise ValueError("Record is no longer active. Read memory_details before correcting it.")
            if upgrade.effective_validity(review, now()) not in {'current','unverified'}:
                raise ValueError("Correction must be effective now and not pending review")
            if related_memory_id is not None and related_memory_id != corrects_id:
                raise ValueError("Conflicting related_memory_id and corrects_id")
            related_memory_id = corrects_id
        except ValueError as exc:
            conn.rollback()
            conn.close()
            return json.dumps({"error":str(exc)})
    if related_memory_id is not None:
        try:
            previous=conn.execute("""SELECT a.topic_id,m.content FROM memory_topic_members a
                                  JOIN memories m ON m.id=a.memory_id WHERE a.memory_id=?""",
                                  (related_memory_id,)).fetchone()
            if not previous or (topic_id is not None and topics._resolve(conn,topic_id)["id"]!=previous[0]):
                raise ValueError("Unknown or conflicting previous record")
            topic_id=previous[0]
            dst=topics._resolve(conn,topic_id)
            if dst['project']!=project.lower().strip() or not topic_engine.same_kind(dst,kind):
                raise ValueError("Different project or kind of subject")
            if (topic_engine.incompatible(content,dst['title'])
                    or topic_engine.incompatible(content,previous[1])):
                raise ValueError("Incompatible environment or subject identifier")
        except ValueError as exc:
            conn.rollback()
            conn.close()
            return json.dumps({"error":str(exc)})
    duplicate = conn.execute("""SELECT id FROM memories WHERE status='active' AND kind=? AND project=? AND scope=?
                             AND substr(lower(trim(content)),1,64)=substr(lower(?),1,64)
                             AND lower(trim(content))=lower(?)""",
                             (kind,project.strip().lower(),scope,content.strip(),content.strip())).fetchone()
    if duplicate:
        existing_topic = topics.annotate(conn, [dict(duplicate)])[0]["topic_id"]
        conn.rollback()
        conn.close()
        return json.dumps({"duplicate":True,"existing_id":duplicate["id"],"topic_id":existing_topic,"note":"Existing knowledge retained. Use update_memory_review to add evidence or verification."})

    # The cap that makes the redesign hold: without it the always-set regrows to
    # the 59 rules that made the old design fail. Checked before the insert, so
    # a rejected write leaves nothing behind.
    if scope == "always" and corrects_id is None:
        existing = conn.execute(
            """SELECT id, content FROM memories
               WHERE status = 'active' AND kind = 'rule' AND scope = 'always'
               ORDER BY id"""
        ).fetchall()
        if len(existing) >= ALWAYS_SCOPE_LIMIT:
            conn.close()
            return json.dumps({
                "error": f"always-scope je pun ({len(existing)}/{ALWAYS_SCOPE_LIMIT}). "
                         "Prvo spoji ili ukini postojece pravilo, pa onda dodaj novo.",
                "existing": [{"id": r["id"], "content_prefix": r["content"][:120]}
                             for r in existing],
            }, ensure_ascii=False, indent=2)

    # Shared evidence may cross project boundaries; lexical matches need a shared topic.
    proj = project.strip().lower()
    candidates = conn.execute(
        """SELECT m.*, bm25(memories_fts) AS rank FROM memories_fts
           JOIN memories m ON m.id=memories_fts.rowid
           WHERE memories_fts MATCH ? AND m.status='active' AND (m.project=? OR m.project='')
           ORDER BY rank LIMIT ?""", (fts_query(conn, content), proj, CONFLICT_PROBE_LIMIT * 8)).fetchall()
    topic_terms = set(fts_terms(content))
    probe = {}
    for ref in refs:
        key = next((k for k in ("chunk_id", "document_id", "mail_entry_id", "uri", "source_ref") if ref.get(k)), None)
        if not key:
            continue
        conditions = ["e.source_type=?", f"e.{key}=?"]
        values = [ref["source_type"], ref[key]]
        if key == "mail_entry_id" and ref.get("mail_store_id"):
            conditions.append("(e.mail_store_id='' OR e.mail_store_id=?)")
            values.append(ref["mail_store_id"])
        if key == "mail_entry_id":
            conditions.append("e.mail_entry_id<>''")
        if key == "source_ref":
            # Free-text labels such as "user confirmation" are not global identities.
            conditions.append("m.project=?")
            values.append(proj)
        matches = conn.execute(f"""SELECT DISTINCT m.* FROM memory_evidence e JOIN memories m ON m.id=e.memory_id
            WHERE m.status='active' AND {' AND '.join(conditions)} ORDER BY m.id DESC LIMIT ?""",
            (*values, CONFLICT_PROBE_LIMIT)).fetchall()
        for match in matches:
            probe[match["id"]] = match
    for match in candidates:
        common = topic_terms.intersection(fts_terms(match["content"]))
        if len(common) >= min(3, max(1, len(topic_terms))) or content.strip() == match["content"]:
            probe.setdefault(match["id"], match)
    probe = list(probe.values())[:CONFLICT_PROBE_LIMIT]

    ts = now()
    cur = conn.execute(
        """INSERT INTO memories(kind, project, scope, activity, origin, content, context,
                                citation, confidence, source_session, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (kind, project.strip().lower(), scope, activity, origin,
         content.strip(), context.strip(), citation.strip(),
         max(0.0, min(confidence, 1.0)), sid, ts, ts),
    )
    new_id = cur.lastrowid
    try:
        conn.execute(f"UPDATE memories SET {','.join(k+'=?' for k in review)} WHERE id=?",tuple(review.values())+(new_id,))
        upgrade.insert_evidence(conn,new_id,refs)
        if case_info is not None:
            casework.put_case(conn,new_id,kind,case_info)
        if topic_id is not None and topic_id <= 0:
            raise ValueError("topic_id must be positive")
        if corrects_id is not None:
            _link_replacement(conn, corrects_id, new_id, ts, f"User correction #{new_id}")
        topics.sync(conn, {new_id: topic_id}, sid)
        stored = {"id":new_id,"kind":kind,"scope":scope,"activity":activity,"origin":origin,
                  "session_id":sid,"evidence_count":len(refs),"validity_status":validity_status}
        if corrects_id is not None:
            stored["corrects_id"] = corrects_id
        conflicts = [mem_dict(r) for r in probe if r["id"] not in (new_id, corrects_id)]
        topics.annotate(conn, [stored, *conflicts])
        casework.annotate(conn, [stored, *conflicts])
        conn.commit()
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        return json.dumps({"error":str(exc)})
    finally:
        conn.close()
    return json.dumps({
        "stored": stored,
        "potential_conflicts": conflicts,
        "action_required": bool(conflicts) and
            "Review potential_conflicts. If any contradicts or is replaced by the new "
            "memory, call reconcile(new_id, old_id, 'supersede'). If they merely "
            "coexist, record coexist. Dismiss unrelated candidates together with action=unrelated." or "",
    }, ensure_ascii=False, indent=2)


def _link_replacement(conn, old_id, new_id, ts, reason):
    """Caller holds BEGIN IMMEDIATE and validates both endpoints."""
    cursor = conn.execute(
        "UPDATE memories SET status='superseded',superseded_by=?,updated_at=? WHERE id=? AND status='active'",
        (new_id, ts, old_id))
    if cursor.rowcount != 1:
        raise ValueError("Original record is no longer active")
    conn.execute(
        "INSERT INTO memory_review_history(memory_id,old_values,new_values,reason,created_at) VALUES (?,?,?,?,?)",
        (old_id, json.dumps(dict(status='active', superseded_by=None)),
         json.dumps(dict(status='superseded', superseded_by=new_id)), reason, ts))


@mcp.tool()
def reconcile(new_id: int, old_id: int | list[int], action: str, note: str = "") -> str:
    """Resolve a contradiction between two memories.
    action='supersede': replace an active memory when the new one takes effect.
    Preserve the reason in note. For future changes keep both until effective.
    action='deprecate_new': the NEW memory was wrong — deprecate it, keep the old.
    action='coexist': explicitly record that both are valid (appends note to both contexts).
    action='unrelated' (ili 'nepovezano'): dismiss one or several independent
    claims as conflict candidates. This never changes the topic. Use
    set_memory_topic for a separate, reasoned correction to grouping."""
    conn = db()
    if action in {"unrelated", "nepovezano"}:
        ids = list(dict.fromkeys(old_id if isinstance(old_id, list) else [old_id]))
        try:
            if not ids or new_id in ids or any(type(i) is not int for i in ids):
                return json.dumps({"error": "Potrebni su različiti postojeći zapisi."})
            conn.execute("BEGIN IMMEDIATE")
            for ident in [new_id, *ids]:
                if not conn.execute("SELECT 1 FROM memories WHERE id=?", (ident,)).fetchone():
                    return json.dumps({"error": "Nepoznat zapis memorije."})
            topics.ensure_independent(conn, new_id, ids)
            conn.executemany("INSERT OR IGNORE INTO unrelated_memories VALUES (?,?,?,?)",
                             [(*sorted((new_id, other)), now(), note) for other in ids])
            conn.commit()
        except ValueError as exc:
            conn.rollback()
            return json.dumps({"error":str(exc)})
        finally:
            conn.close()
        return json.dumps({"ok": True, "action": "unrelated", "new_id": new_id, "old_ids": ids})
    if isinstance(old_id, list):
        conn.close()
        return json.dumps({"error": "Više zapisa podržava samo odluka unrelated."})
    if new_id == old_id or conn.execute("SELECT count(*) FROM memories WHERE id IN (?,?)",(new_id,old_id)).fetchone()[0] != 2:
        conn.close()
        return json.dumps({"error":"new_id and old_id must identify two existing memories"})
    if action == "supersede":
        try:
            conn.execute("BEGIN IMMEDIATE")
            ts = now()
            old = conn.execute("SELECT status,superseded_by FROM memories WHERE id=?", (old_id,)).fetchone()
            target = conn.execute("SELECT status,valid_from FROM memories WHERE id=?", (new_id,)).fetchone()
            if old["status"] == "superseded" and old["superseded_by"] == new_id:
                return json.dumps({"ok": True, "action": action, "new_id": new_id, "old_id": old_id})
            if old["status"] != "active" or target["status"] != "active":
                return json.dumps({"error": "both memories must be active to create a replacement link"})
            if upgrade.effective_validity(dict(target), ts) == "not_yet_valid":
                return json.dumps({"error": "replacement is not yet effective", "valid_from": target["valid_from"]})
            _link_replacement(conn, old_id, new_id, ts, note.strip() or f"Superseded by memory #{new_id}")
            topics.sync(conn)
            conn.commit()
            return json.dumps({"ok": True, "action": action, "new_id": new_id, "old_id": old_id})
        except ValueError as exc:
            conn.rollback()
            return json.dumps({"error":str(exc)})
        finally:
            conn.close()
    ts = now()
    if action == "deprecate_new":
        conn.execute(
            "UPDATE memories SET status='deprecated', updated_at=? WHERE id=?", (ts, new_id))
    elif action == "coexist":
        for mid, other in ((new_id, old_id), (old_id, new_id)):
            conn.execute(
                "UPDATE memories SET context = context || ?, updated_at=? WHERE id=?",
                (f" [coexists with memory #{other}{': ' + note if note else ''}]", ts, mid))
    else:
        conn.close()
        return json.dumps({"error": "action must be supersede | deprecate_new | coexist | unrelated"})
    conn.commit()
    conn.close()
    return json.dumps({"ok": True, "action": action, "new_id": new_id, "old_id": old_id})


@mcp.tool()
def recall(query: str = "", kind: str = "", limit: int = 8, project: str = "",
           session_id: int | None = None, task_id: str = "", client_id: str = "",
           telemetry_source: str = "user") -> str:
    """Search memory with BM25, bounded freshness, confidence and explicit utility.
    matched_previous_id means the query matched a former wording of a user
    correction. Only the current record is returned. Each hit includes topic_id.
    Use topic_history(topic_id=...) for its full
    chronology including superseded and withdrawn records.
    Returns retrieval_id for knowledge_feedback(used/helpful/corrected).
    Retrieval never reinforces utility or increments historic access_count.
    Evaluation/synthetic origins are excluded from utility. If 'project' is
    given, returns that project's memories PLUS cross-project (global) ones.

    LISTING MODE: leave 'query' empty and give 'kind' to get the COMPLETE list
    of active records of that kind (e.g. kind='rule' -> every rule), ordered by
    id, with no search and no limit. Use it to review or audit the set — a rule
    you cannot enumerate is a rule you cannot maintain. Listing emits no feedback.
    Pass session_id returned by get_briefing to preserve task provenance."""
    source = os.environ.get("MCP_EVALUATION_ORIGIN", "").strip() or telemetry_source
    if source not in {"user","observed","user_correction","evaluation","synthetic","automatic","maintenance"}:
        return json.dumps({"error":"invalid telemetry_source"})
    conn = db()
    try:
        sid = current_session(conn,session_id,task_id,client_id,create=False)
    except ValueError as exc:
        conn.close()
        return json.dumps({"error":str(exc)})

    if not query.strip():
        if not kind.strip():
            conn.close()
            return json.dumps({
                "error": "prazan 'query' trazi zadan 'kind' (nacin listanja), "
                         f"npr. recall(kind='rule'). Vrste: {sorted(MEMORY_KINDS)}",
            }, ensure_ascii=False)
        lsql = "SELECT * FROM memories WHERE status = 'active' AND kind = ?"
        lparams: list = [kind.strip().lower()]
        if project.strip():
            lsql += " AND (project = ? OR project = '')"
            lparams.append(project.strip().lower())
        rows = conn.execute(lsql + " ORDER BY id", lparams).fetchall()
        health = _source_health(conn, rows)
        result = [mem_dict(r, source_health=health[r['id']]) for r in rows]
        topics.annotate(conn, result)
        casework.annotate(conn, result)
        conn.close()
        return json.dumps({"listing": True, "kind": kind.strip().lower(),
                           "count": len(rows),
                           "results": result},
                          ensure_ascii=False, indent=2)

    sql = """SELECT m.*, bm25(memories_fts) AS rank FROM memories_fts
             JOIN memories m ON m.id = memories_fts.rowid
             WHERE memories_fts MATCH ? AND m.status = 'active'"""
    params: list = [fts_query(conn, query)]
    if kind.strip():
        sql += " AND m.kind = ?"
        params.append(kind.strip().lower())
    if project.strip():
        sql += " AND (m.project = ? OR m.project = '')"
        params.append(project.strip().lower())
    sql += " ORDER BY rank LIMIT 40"
    rows = conn.execute(sql, params).fetchall()

    rows = _include_corrections(conn, rows, params[0], project.strip().lower(), kind.strip().lower())
    scored, health, counts = _rank_candidates(conn, rows, max(1, min(limit, 25)))

    event = None
    if source not in {"automatic", "maintenance"}:
        event = upgrade.feedback(conn,[r["id"] for _,r in scored],"retrieved",query,"",sid,
                                 "observed" if source=="user" else source)
    conn.commit()
    result = [mem_dict(r, s, health[r['id']]) for s, r in scored]
    topics.annotate(conn, result)
    casework.annotate(conn, result)
    for entry in result:
        entry["outcomes"] = counts[entry["id"]]
    conn.close()
    return json.dumps({"results": result,"retrieval_id":event["retrieval_id"] if event else None,
                       "session_id":sid,"telemetry_source":source}, ensure_ascii=False, indent=2)


@mcp.tool()
def knowledge_feedback(memory_ids: list[int], event: str, query: str = "",
                       retrieval_id: str = "", session_id: int | None = None,
                       task_id: str = "", client_id: str = "", origin: str = "observed",
                       note: str = "", event_id: str = "", response_ref: str = "") -> str:
    """Record retrieved/used/helpful/corrected with traceable outcome evidence.

    Pass recall's retrieval_id and session_id. helpful/corrected requires note.
    For delayed outcomes after log_session, open a new session with the same
    explicit task_id/client_id and pass its session_id plus the original
    retrieval_id. Different tasks/clients and unscoped historical sessions
    cannot be substituted. Source and assessment sessions remain distinct.
    event_id makes feedback without recall idempotent. Evaluation/synthetic data
    stays labelled and never influences utility. A correction flags review; it
    does not rewrite the claim or automatically discard it.
    response_ref links actual use and later outcomes to a specific answer/draft.
    Reuse that reference for its assessment; never infer helpful from use alone.
    """
    conn = db()
    try:
        sid = current_session(conn,session_id,task_id,client_id,create=False)
        actual_origin = os.environ.get("MCP_EVALUATION_ORIGIN", "").strip() or origin
        result = upgrade.feedback(conn,memory_ids,event,query,retrieval_id,sid,actual_origin,note,event_id,response_ref)
        if event == "corrected" and result["utility_eligible"]:
            for mid in result["inserted_memory_ids"]:
                conn.execute("UPDATE memories SET validity_status='needs_review',review_reason=?,updated_at=? WHERE id=?",(note,now(),mid))
        conn.commit()
        return json.dumps(result,ensure_ascii=False)
    except (ValueError,TypeError,sqlite3.Error) as exc:
        conn.rollback()
        return json.dumps({"error":str(exc)})
    finally:
        conn.close()


@mcp.tool()
def review_memory_evidence(project: str = '', limit: int = 25, offset: int = 0) -> str:
    """Read-only queue of missing/stale evidence, with complete counts and pagination.

    Prioritize source failures and legal claims. A linked document only proves
    traceability; verify its passage before update_memory_review. Never certify
    old facts from age, retrieval counts or similarity alone.
    """
    limit, offset = max(1, min(int(limit), 100)), max(0, int(offset))
    conn = db()
    try:
        sql, params = "SELECT * FROM memories WHERE status='active'", []
        if project.strip():
            sql += " AND (project=? OR project='' OR project IS NULL)"
            params.append(project.strip())
        rows = conn.execute(sql + ' ORDER BY id', params).fetchall()
        health = _source_health(conn, rows)
        pending, counts = [], {}
        for row in rows:
            state = health[row['id']]
            counts[state['state']] = counts.get(state['state'], 0) + 1
            if (state['state'] in {'current', 'linked_unchecked'} and row['verified_at'] and row['validity_status'] == 'current'
                    and (not row['valid_to'] or row['valid_to'] >= now())
                    and (not row['review_at'] or row['review_at'] > now())):
                continue
            pending.append({'id': row['id'], 'kind': row['kind'], 'project': row['project'],
                            'content': row['content'], 'citation': row['citation'],
                            'verified_at': row['verified_at'], 'source_health': state})
        pending.sort(key=lambda r: (not r['source_health']['needs_review'],
                                   r['kind'] != 'legal_source', r['id']))
        page = pending[offset:offset + limit]
        return json.dumps({'active_count': len(rows), 'source_counts': counts,
                           'pending_count': len(pending), 'results': page,
                           'next_offset': offset + len(page) if offset + len(page) < len(pending) else None,
                           'hint': 'memory_details(id), inspect original evidence, then update_memory_review. Restart at offset=0 after updates; the queue is live.'},
                          ensure_ascii=False)
    finally:
        conn.close()


@mcp.tool()
def list_memory_topics(query: str = "", project: str = "", limit: int = 20,
                       offset: int = 0, singleton_only: bool = False) -> str:
    """Find subject streams by title or words in active and historical records.

    Optional project matches the stream's exact project. Use singleton_only to
    inspect records still on their own. Follow next_offset to the end. Use
    topic_history with the returned topic_id for the actual chronology.
    """
    conn = db()
    try:
        conn.execute("BEGIN")
        result = topics.list_topics(conn, query, project, limit, offset, singleton_only)
        return json.dumps(result, ensure_ascii=False)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    finally:
        conn.close()


@mcp.tool()
def topic_history(topic_id: int | list[int] = 0, memory_id: int = 0, limit: int = 15,
                  offset: int = 0, newest_first: bool = False) -> str:
    """Read a topic's complete, paged history by topic_id OR any member memory_id.

    For one timeline over several related subjects, pass a list of topic IDs.
    This view preserves separate project and topic identities.
    Includes active, superseded and deprecated entries, source health, reviews,
    evidence IDs and replacement links. Follow next_offset until null. Ordered
    by time of recording, not date of events. Grouping never proves validity.
    """
    conn = db()
    try:
        conn.execute("BEGIN")
        result = topics.history(conn, topic_id, memory_id, limit, offset, newest_first,
                                mem_dict, _source_health)
        casework.annotate(conn, result["entries"])
        return json.dumps(result, ensure_ascii=False)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    finally:
        conn.close()


@mcp.tool()
def set_memory_topic(memory_ids: list[int], reason: str, topic_id: int = 0,
                     new_title: str = "", session_id: int | None = None,
                     task_id: str = "", client_id: str = "", aliases: list[str] | None = None) -> str:
    """Correct a grouping without editing facts, sources, reviews or validity.

    Move each record WITH its replacement history. Provide an existing topic_id
    or a new_title to split a subject out. Independent claims may belong to
    one topic within a project. Requires a reason. Do not copy credentials.
    """
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        sid = current_session(conn, session_id, task_id, client_id, create=False)
        before=topic_engine.fingerprint(conn)
        result = topics.assign(conn, memory_ids, topic_id, new_title, reason, sid)
        topic_engine.learn(conn,{result['topic_id']},memory_ids,aliases)
        result['operation_id']=topic_engine.journal(conn,before,'assign',reason,sid)
        topics.validate(conn)
        conn.commit()
        return json.dumps(result, ensure_ascii=False)
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        return json.dumps({"error": str(exc)})
    finally:
        conn.close()


def _topic_call(work, *, write=False, session_id=None, scoped=False):
    conn=db()
    try:
        if write:
            conn.execute('BEGIN IMMEDIATE')
        sid=current_session(conn,session_id,create=False) if scoped else None
        result=work(conn,sid)
        if write:
            conn.commit()
        return json.dumps(result,ensure_ascii=False)
    except (ValueError,TypeError,KeyError,AttributeError,sqlite3.Error) as exc:
        conn.rollback()
        return json.dumps({'error':str(exc)},ensure_ascii=False)
    finally:
        conn.close()


@mcp.tool()
def suggest_memory_topics(query: str, project: str = "", kind: str = "fact", limit: int = 5) -> str:
    """Rank possible topic IDs within one exact project using local semantic vectors,
    subject aliases and wording. Check topic_history and environment before assigning.
    No remote inference. Scores are not probabilities. Empty project means global only."""
    return _topic_call(lambda c,s:topic_similarity.suggest(c,query,project,kind,limit))


@mcp.tool()
def review_memory_topics(limit: int = 20, offset: int = 0, change_offset: int = 0,
                         subject_offset: int = 0) -> str:
    """Review possible duplicate topics, latest quality measurements, change IDs and state_hash.
    If stale, run maintain_memory_topics before acting. Candidates are not merge approvals."""
    return _topic_call(lambda c,s:topic_similarity.review(c,limit,offset,change_offset,subject_offset))


@mcp.tool()
def maintain_memory_topics(session_id: int | None = None, force: bool = False,
                           dismiss_pair: list[int] | None = None, reason: str = "",
                           reviewed_pairs: list[dict] | None = None) -> str:
    """Incrementally refresh local vectors, duplicate candidates and trend measurements.
    Optionally dismiss_pair=[left_id,right_id] with a reason until subject contents change.
    Or reviewed_pairs=[{'pair':[left_id,right_id], 'reason':...}] for distinct cases.
    Never merges memories or changes facts. Also runs at daily presweep boundaries."""
    def run(c,sid):
        if dismiss_pair is not None and reviewed_pairs is not None:
            raise ValueError('Use one review form')
        if dismiss_pair is not None or reviewed_pairs is not None:
            topic_similarity.reject(c,reviewed_pairs if reviewed_pairs is not None else
                                    [dict(pair=dismiss_pair,reason=reason)],sid)
        return topic_similarity.check(c,sid,force)
    return _topic_call(run,scoped=True,session_id=session_id)


@mcp.tool()
def organize_memory_topics(changes: list[dict], reason: str, expected_hash: str,
                           session_id: int | None = None) -> str:
    """Apply a reviewed batch in one transaction. Each change includes the surviving
    topic_id, optional title, merge_ids (entire topics), memory_ids (complete chains)
    and aliases (distinctive phrases). Obtain expected_hash from review_memory_topics.state_hash.
    Omit merge_ids and memory_ids for a stable-ID rename. Verify the operation and chronology."""
    return _topic_call(lambda c,s:topic_engine.organize(c,changes,reason,s,expected_hash),
                       write=True,scoped=True,session_id=session_id)


@mcp.tool()
def undo_topic_change(operation_id: int, reason: str, session_id: int | None = None,
                      whole_batch: bool = False) -> str:
    """Reverse one assignment, merge or rename. Use whole_batch=True with the first ID
    to reverse the whole batch atomically. Aborts on subsequent edits to affected topics."""
    return _topic_call(lambda c,s:topic_engine.undo(c,operation_id,reason,s,whole_batch),
                       write=True,scoped=True,session_id=session_id)


@mcp.tool()
def memory_details(memory_id: int) -> str:
    """Inspect a claim, evidence references, source freshness and recorded outcomes.

    supersedes and superseded_by link direct predecessors and successors.
    dismissed_conflicts are independent claims, possibly in the same topic.
    discussion_status reflects an explicit label, separate from verification.
    Resolving an existing reference proves referential integrity, not the truth
    of the claim. Document sources are read from docs.db in read-only mode.
    """
    conn = db()
    try:
        row = conn.execute("SELECT * FROM memories WHERE id=?",(memory_id,)).fetchone()
        if not row:
            return json.dumps({"error":"memory not found"})
        refs = [dict(r) for r in conn.execute("SELECT * FROM memory_evidence WHERE memory_id=? ORDER BY id",(memory_id,))]
        path = Path(os.environ.get("LEARNING_LOOP_DOCS_DB", str(DB_PATH.parent / "docs.db")))
        for ref in refs:
            if ref["source_type"] != "document":
                continue
            if not path.is_file():
                ref["source_state"] = "database_unavailable"
                continue
            dc = sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)
            dc.row_factory=sqlite3.Row
            try:
                source=dc.execute("SELECT * FROM documents WHERE id=?",(ref["document_id"],)).fetchone()
                if not source:
                    ref["source_state"]="missing"
                else:
                    ref["source"]={key:source[key] for key in ("id","title","version","status","superseded_by","source_path","content_hash") if key in source.keys()}
                    digest=source["content_hash"] if "content_hash" in source.keys() else ""
                    ref["source_state"]="changed" if ref["document_hash"] and digest != ref["document_hash"] else str(source["status"] if "status" in source.keys() else "present")
                    if ref["chunk_id"]:
                        chunk=dc.execute("SELECT document_id,section_ref FROM doc_chunks WHERE id=?",(ref["chunk_id"],)).fetchone()
                        ref["chunk_state"]="present" if chunk and chunk["document_id"]==ref["document_id"] else "missing_or_changed"
                        if chunk:
                            ref["section_ref"]=chunk["section_ref"]
            except sqlite3.Error as exc:
                ref["source_state"]="unavailable"
                ref["source_error"]=str(exc)
            finally:
                dc.close()
        events=[dict(r) for r in conn.execute("SELECT event,origin,count(*) n FROM knowledge_feedback WHERE memory_id=? GROUP BY event,origin",(memory_id,))]
        history=[dict(r) for r in conn.execute("SELECT * FROM memory_review_history WHERE memory_id=? ORDER BY id DESC LIMIT 20",(memory_id,))]
        memory = mem_dict(row, source_health=_source_health(conn,[row])[row['id']])
        topics.annotate(conn, [memory])
        casework.annotate(conn,[memory])
        predecessors = [r["id"] for r in conn.execute(
            "SELECT id FROM memories WHERE superseded_by=? AND status='superseded' ORDER BY id", (memory_id,))]
        if predecessors:
            memory["supersedes"] = predecessors
        dismissed = [dict(r) for r in conn.execute("""
            SELECT second_id AS other_id,reviewed_at,note FROM unrelated_memories WHERE first_id=?
            UNION ALL
            SELECT first_id,reviewed_at,note FROM unrelated_memories WHERE second_id=?
            ORDER BY reviewed_at,other_id""", (memory_id, memory_id))]
        return json.dumps({"memory":memory,"evidence":refs,"feedback":events,"review_history":history,
                           "dismissed_conflicts":dismissed,
                           "utility_adjustment":upgrade.utility(conn,memory_id)},ensure_ascii=False,indent=2)
    finally:
        conn.close()


@mcp.tool()
def update_memory_review(memory_id: int, reason: str, evidence: list[dict] | None = None,
                         verified_at: str | None = None, valid_from: str | None = None,
                         valid_to: str | None = None, validity_status: str | None = None,
                         work_status: str | None = None, due_at: str | None = None,
                         due_source_ref: str | None = None, review_at: str | None = None,
                         review_reason: str | None = None, session_id: int | None = None,
                         task_id: str = "", client_id: str = "", case_info: dict | None = None) -> str:
    """Append evidence and audit an explicit verification/work-status decision.
    Supplied case_info replaces the whole assignment (see remember), {} clears it.

    None preserves a field; an empty string clears an optional field. Do not
    resolve open questions from age alone. due_at requires a sourced deadline.
    """
    if not reason.strip():
        return json.dumps({"error":"reason is required"})
    supplied=dict(verified_at=verified_at,valid_from=valid_from,valid_to=valid_to,
                  validity_status=validity_status,work_status=work_status,due_at=due_at,
                  due_source_ref=due_source_ref,review_at=review_at,review_reason=review_reason)
    conn=db()
    try:
        sid=current_session(conn,session_id,task_id,client_id,create=False)
        conn.execute("BEGIN IMMEDIATE")
        row=conn.execute("SELECT * FROM memories WHERE id=?",(memory_id,)).fetchone()
        if not row:
            raise ValueError("memory not found")
        refs=upgrade.evidence_records(evidence,Path(os.environ.get("LEARNING_LOOP_DOCS_DB",str(DB_PATH.parent / "docs.db"))))
        has_evidence=bool(refs) or bool(conn.execute("SELECT 1 FROM memory_evidence WHERE memory_id=?",(memory_id,)).fetchone())
        before={k:row[k] for k in supplied}
        values=upgrade.validate_review(row["kind"],{k:before[k] if v is None else v for k,v in supplied.items()},has_evidence)
        upgrade.insert_evidence(conn,memory_id,refs)
        conn.execute(f"UPDATE memories SET {','.join(k+'=?' for k in values)},updated_at=? WHERE id=?",tuple(values.values())+(now(),memory_id))
        if case_info is not None:
            before["case_info"],values["case_info"]=casework.put_case(conn,memory_id,row["kind"],case_info)
        conn.execute("INSERT INTO memory_review_history(memory_id,old_values,new_values,reason,session_id,created_at) VALUES (?,?,?,?,?,?)",
                     (memory_id,json.dumps(before),json.dumps(values),reason,sid,now()))
        conn.commit()
        return json.dumps({"updated":memory_id,"review":values,"evidence_added":len(refs)},ensure_ascii=False)
    except (ValueError,TypeError,sqlite3.Error) as exc:
        conn.rollback()
        return json.dumps({"error":str(exc)})
    finally:
        conn.close()


@mcp.tool()
def review_open_questions(project: str = "", due_before: str = "", limit: int = 50,
                          include_resolved: bool = False, offset: int = 0, compact: bool = False,
                          snapshot: str = "") -> str:
    """Page by review/deadline. Repeat with next_offset, snapshot and due_before=as_of
    until next_offset is null. A changed snapshot requires a restart. compact
    shortens text, keeps source IDs and case_info. No inferred closure."""
    try:
        cutoff=upgrade.timestamp(due_before,"due_before") if due_before else now()
    except ValueError as exc:
        return json.dumps({"error":str(exc)})
    conn=db()
    try:
        where="status='active' AND kind='open_question'"
        args=[]
        if not include_resolved:
            where+=" AND work_status NOT IN ('resolved','cancelled')"
        if project.strip():
            where+=" AND (project=? OR project='')"
            args.append(project.strip().lower())
        page=casework.questions(conn,where,args,cutoff,limit,offset,snapshot,compact,mem_dict,topics.annotate)
        return json.dumps(page,ensure_ascii=False)
    except ValueError as exc:
        return json.dumps({"error":str(exc)})
    finally:
        conn.close()


@mcp.tool()
def record_learning_evaluation(lesson_ids: list[int], observation: str, change_ref: str,
                               test_case: str, metric: str, before_score: float, after_score: float,
                               artifact_ref: str, sample_size: int, higher_is_better: bool = True,
                               origin: str = "evaluation", session_id: int | None = None,
                               task_id: str = "", client_id: str = "") -> str:
    """Link an observation and lessons to a reproducible before/after evaluation.

    artifact_ref identifies the saved test report; scores are reported evidence,
    not independently certified by this tool. Recording never applies changes,
    closes lessons or turns synthetic/evaluation examples into utility feedback.
    """
    if any(not str(v).strip() for v in (observation,change_ref,test_case,metric,artifact_ref)):
        return json.dumps({"error":"observation, change_ref, test_case, metric and artifact_ref are required"})
    if not all(math.isfinite(v) for v in (before_score,after_score)) or sample_size<1:
        return json.dumps({"error":"finite scores and positive sample_size are required"})
    if origin not in {"evaluation","synthetic","observed","user_correction"}:
        return json.dumps({"error":"invalid evaluation origin"})
    conn=db()
    try:
        sid=current_session(conn,session_id,task_id,client_id,create=False)
        ids=list(dict.fromkeys(int(i) for i in lesson_ids))
        for lid in ids:
            if not conn.execute("SELECT 1 FROM lessons WHERE id=?",(lid,)).fetchone():
                raise ValueError(f"lesson {lid} does not exist")
        eid=conn.execute("INSERT INTO learning_evaluations(observation,change_ref,test_case,metric,before_score,after_score,higher_is_better,sample_size,origin,artifact_ref,session_id,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                          (observation,change_ref,test_case,metric,before_score,after_score,int(higher_is_better),sample_size,origin,artifact_ref,sid,now())).lastrowid
        for lid in ids:
            conn.execute("INSERT INTO evaluation_lessons VALUES (?,?)",(eid,lid))
            conn.execute("INSERT OR IGNORE INTO lesson_links VALUES (?,?,?,?)",(lid,"evaluation",eid,now()))
        conn.commit()
        delta=after_score-before_score
        return json.dumps({"evaluation_id":eid,"lesson_ids":ids,"delta":delta,"improved":delta>0 if higher_is_better else delta<0,
                           "status":"recorded_for_review","utility_feedback_created":False})
    except (ValueError,TypeError,sqlite3.Error) as exc:
        conn.rollback()
        return json.dumps({"error":str(exc)})
    finally:
        conn.close()


@mcp.tool()
def learning_evaluations(lesson_id: int = 0, limit: int = 30) -> str:
    """Read traceable before/after evidence; improvement requires reviewing the report."""
    conn=db()
    try:
        query="SELECT e.* FROM learning_evaluations e"
        args=[]
        if lesson_id:
            query+=" JOIN evaluation_lessons l ON l.evaluation_id=e.id WHERE l.lesson_id=?"
            args.append(lesson_id)
        rows=conn.execute(query+" ORDER BY e.id DESC LIMIT ?",args+[max(1,min(limit,100))]).fetchall()
        return json.dumps({"evaluations":[dict(r) for r in rows]},ensure_ascii=False,indent=2)
    finally:
        conn.close()


@mcp.tool()
def rules_for(activity: str) -> str:
    """Return every rule attached to an activity that is ABOUT TO START
    (mail_search, drafting, corpus_ingest, sweep_coverage,
    connector_troubleshooting). Call this BEFORE you begin the activity, not by
    topic — a rule that covers a blind spot cannot be found by searching for
    what it is about, because you do not yet know what you are missing.

    No FTS, no ranking, no limit: the full set for that activity, ordered by id.
    Emits no feedback and never increments historical access_count. Record
    actual use or a verified outcome with knowledge_feedback."""
    act = activity.strip().lower()
    if act not in ACTIVITIES:
        return json.dumps({
            "error": f"nepoznata radnja '{act}'",
            "allowed_activities": sorted(ACTIVITIES),
        }, ensure_ascii=False)
    conn = db()
    rows = conn.execute(
        """SELECT * FROM memories
           WHERE status = 'active' AND kind = 'rule' AND scope = 'activity'
             AND (',' || activity || ',') LIKE ('%,' || ? || ',%')
           ORDER BY id""",
        (act,),
    ).fetchall()
    sweep = casework.sweep_state(conn) if act=="sweep_coverage" else None
    conn.close()
    return json.dumps({
        "activity": act,
        **({"sweep":sweep} if sweep else {}),
        "count": len(rows),
        "rules": [mem_dict(r) for r in rows],
        "reminder": f"Ova pravila vrijede za radnju '{act}' — primijeni ih prije "
                    "nego je zapocnes, kao popis za izvrsavanje.",
    }, ensure_ascii=False, indent=2)


@mcp.tool()
def forget(memory_id: int, reason: str) -> str:
    """Soft-delete a memory (status -> deprecated, history preserved).
    Use when knowledge is confirmed obsolete or wrong and has no successor."""
    conn = db()
    conn.execute(
        "UPDATE memories SET status='deprecated', context = context || ?, updated_at=? WHERE id=?",
        (f" [deprecated: {reason}]", now(), memory_id))
    conn.commit()
    conn.close()
    return json.dumps({"ok": True, "id": memory_id})


# ============================================================================
# 3. SESSION JOURNAL + LESSONS LEDGER
# ============================================================================

@mcp.tool()
def log_session(summary: str, lessons: list[str] | None = None,
                lesson_targets: list[str] | None = None, session_id: int | None = None,
                task_id: str = "", client_id: str = "", project: str = "",
                lesson_metadata: list[dict] | None = None, sweep_report: dict | None = None) -> str:
    """Close the current session. Call at the natural end of a work episode.
    For scheduled sweeps copy token, start and end from default_window (inclusive ISO timestamps with offsets),
    folders {inbox,sent}, threads, attachments, index (complete/partial/unknown),
    resume if partial, blockers [{code,reason,retry_when}], resolved [{code,proof}].
    summary: 3-6 sentences — what was done, key decisions, outcomes.
    lessons: durable insights NOT yet persisted elsewhere ('approach X failed
    because Y', 'user prefers Z'). Each lesson enters the ledger and will
    resurface in every future briefing until folded into a skill proposal or
    memory, or dismissed — this is what closes the learning loop.
    lesson_targets: optional parallel list — suggested destination for each
    lesson (a skill name, or 'memory').

    IMPORTANT: the response may contain 'potential_duplicates' — open lessons
    similar to the ones just recorded. You MUST review them: if a new lesson
    only repeats an old one, close the old one with resolve_lesson(old_id,
    'folded', ...) instead of letting the ledger grow twice for one insight."""
    if not summary.strip():
        return json.dumps({"error":"summary must not be empty"})
    try:
        for meta in lesson_metadata or []:
            int(meta.get("priority",2))
    except (ValueError,TypeError,AttributeError):
        return json.dumps({"error":"lesson_metadata must contain objects with integer priority"})
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        sid = current_session(conn,session_id,task_id,client_id,create=True)
    except ValueError as exc:
        conn.close()
        return json.dumps({"error":str(exc)})
    ts = now()
    try:
        sweep = casework.save_sweep(conn,sid,summary,sweep_report) if sweep_report is not None else None
    except (ValueError,TypeError,sqlite3.Error,KeyError) as exc:
        conn.rollback()
        conn.close()
        return json.dumps({"error":str(exc)})
    conn.execute("UPDATE sessions SET ended_at=?, summary=? WHERE id=?", (ts, summary.strip(), sid))
    stored = []
    duplicates: dict[str, list] = {}
    for i, lesson in enumerate(lessons or []):
        text = lesson.strip()
        if not text:
            continue
        target = (lesson_targets[i] if lesson_targets and i < len(lesson_targets) else "")
        # Duplicate probe BEFORE the insert, so a lesson cannot match itself.
        probe = conn.execute(
            """SELECT l.id, l.lesson, l.target, l.created_at, bm25(lessons_fts) AS rank
               FROM lessons_fts JOIN lessons l ON l.id = lessons_fts.rowid
               WHERE lessons_fts MATCH ? AND l.status = 'new'
               ORDER BY rank LIMIT ?""",
            (fts_query(conn, text, "lessons_fts"), CONFLICT_PROBE_LIMIT),
        ).fetchall()
        cur = conn.execute(
            "INSERT INTO lessons(session_id, lesson, target, created_at) VALUES (?,?,?,?)",
            (sid, text, target.strip(), ts))
        meta=(lesson_metadata[i] if lesson_metadata and i<len(lesson_metadata) else {})
        priority=max(0,min(int(meta.get("priority",2)),3))
        conn.execute("UPDATE lessons SET project=?,observation_ref=?,priority=? WHERE id=?",
                     (str(meta.get("project",project)).strip().lower(),str(meta.get("observation_ref", "")),priority,cur.lastrowid))
        stored.append(cur.lastrowid)
        if probe:
            duplicates[str(cur.lastrowid)] = [
                {"id": r["id"], "lesson": r["lesson"], "target": r["target"],
                 "created_at": r["created_at"]}
                for r in probe
            ]
    conn.commit()
    open_total = conn.execute(
        "SELECT COUNT(*) FROM lessons WHERE status = 'new'").fetchone()[0]
    pending_outcomes = _pending_outcomes(conn, sid)
    final_topics=None
    if conn.execute("SELECT 1 FROM topic_sweeps WHERE session_id=?",(sid,)).fetchone():
        final_topics=topic_similarity.scheduled(conn,sid)
    conn.close()
    return json.dumps({
        "session_closed": sid,
        **({"sweep_report":sweep} if sweep else {}),
        "topic_review": final_topics,
        "pending_outcomes": pending_outcomes,
        "lessons_recorded": stored,
        "lessons_open_total": open_total,
        "potential_duplicates": duplicates,
        "action_required": bool(duplicates) and
            "Review potential_duplicates for every new lesson. If a new lesson "
            "repeats an existing one, call resolve_lesson(old_id, 'folded', "
            "detail='confirmed in session N') and consider dropping the new one. "
            "Never auto-merge on similarity alone — judge each pair." or "",
    }, ensure_ascii=False, indent=2)


@mcp.tool()
def resolve_lesson(lesson_id: int, resolution: str, detail: str = "", memory_id: int = 0,
                   proposal_id: int = 0, evaluation_id: int = 0) -> str:
    """Mark a ledger lesson as handled.
    resolution='folded': it has been incorporated into a memory or skill
    proposal (state where, in detail). resolution='dismissed': not worth keeping.
    detail is stored in resolution_note; target keeps its destination slug."""
    if resolution not in ("folded", "dismissed"):
        return json.dumps({"error": "resolution must be folded | dismissed"})
    conn = db()
    if not conn.execute("SELECT 1 FROM lessons WHERE id=?",(lesson_id,)).fetchone():
        conn.close()
        return json.dumps({"error":"lesson not found"})
    for target_type,target_id,table in (("memory",memory_id,"memories"),("proposal",proposal_id,"skill_proposals"),("evaluation",evaluation_id,"learning_evaluations")):
        if target_id:
            if not conn.execute(f"SELECT 1 FROM {table} WHERE id=?",(target_id,)).fetchone():
                conn.rollback()
                conn.close()
                return json.dumps({"error":f"{target_type} not found"})
            conn.execute("INSERT OR IGNORE INTO lesson_links VALUES (?,?,?,?)",(lesson_id,target_type,target_id,now()))
    conn.execute(
        "UPDATE lessons SET status=?, resolved_at=?, "
        "resolution_note = COALESCE(NULLIF(?, ''), resolution_note) WHERE id=?",
        (resolution, now(), detail.strip(), lesson_id))
    conn.commit()
    conn.close()
    return json.dumps({"ok": True, "lesson_id": lesson_id, "resolution": resolution,
                       "linked_evidence":bool(memory_id or proposal_id or evaluation_id),
                       "improvement_proven":False})


@mcp.tool()
def resolve_lessons_bulk(lesson_ids: list[int], resolution: str, detail: str = "") -> str:
    """Close several ledger lessons in one call — the bulk form of
    resolve_lesson, for working off a backlog. resolution='folded' (they went
    into a memory or skill proposal) | 'dismissed' (not worth keeping).
    detail is stored as the resolution_note of every one of them — use it when
    they share a home (e.g. 'merged into #660')."""
    if resolution not in ("folded", "dismissed"):
        return json.dumps({"error": "resolution must be folded | dismissed"})
    ids, seen = [], set()
    for raw in lesson_ids or []:
        i = int(raw)
        if i not in seen:
            seen.add(i)
            ids.append(i)
    if not ids:
        return json.dumps({"error": "lesson_ids must not be empty"})

    conn = db()
    found = {r["id"] for r in conn.execute(
        f"SELECT id FROM lessons WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()}
    resolved = [i for i in ids if i in found]
    conn.executemany(
        "UPDATE lessons SET status=?, resolved_at=?, "
        "resolution_note = COALESCE(NULLIF(?, ''), resolution_note) WHERE id=?",
        [(resolution, now(), detail.strip(), i) for i in resolved])
    conn.commit()
    open_total = conn.execute(
        "SELECT COUNT(*) FROM lessons WHERE status = 'new'").fetchone()[0]
    conn.close()
    return json.dumps({
        "ok": True,
        "resolved": resolved,
        "not_found": [i for i in ids if i not in found],
        "lessons_open_total": open_total,
    }, ensure_ascii=False)


@mcp.tool()
def list_lessons(status: str = "new", target: str = "",
                 limit: int = 200, oldest_first: bool = True) -> str:
    """Compact listing of the lesson ledger — for working off a backlog.
    Returns one short row per lesson (id, date, target, truncated text),
    NOT full text: use this to triage, then resolve_lessons_bulk to close.
    status: 'new' (default) | 'folded' | 'dismissed' | '' for all.
    target: optional filter (e.g. 'memory', 'ai-drafting', a skill name);
    matches as prefix. oldest_first: process the tail first (default)."""
    where, params = [], []
    if status.strip():
        where.append("status = ?")
        params.append(status.strip())
    if target.strip():
        where.append("target LIKE ? || '%'")
        params.append(target.strip())
    clause = (" WHERE " + " AND ".join(where)) if where else ""

    conn = db()
    total = conn.execute(f"SELECT COUNT(*) FROM lessons{clause}", params).fetchone()[0]
    counts: dict[str, int] = {}
    for r in conn.execute(f"""SELECT target, COUNT(*) AS n FROM lessons{clause}
                              GROUP BY target""", params).fetchall():
        # split(): ledgers not yet migrated still carry the note inside target
        key = (r["target"] or "").split(" [")[0]
        counts[key] = counts.get(key, 0) + r["n"]
    by_target = dict(sorted(counts.items(), key=lambda kv: -kv[1]))
    rows = conn.execute(
        f"""SELECT id, created_at, target, resolution_note, lesson FROM lessons{clause}
            ORDER BY id {"ASC" if oldest_first else "DESC"} LIMIT ?""",
        (*params, max(1, min(limit, 500)))).fetchall()
    conn.close()

    listing = []
    for r in rows:
        text = " ".join((r["lesson"] or "").split())   # lessons contain newlines
        row = {
            "id": r["id"], "date": (r["created_at"] or "")[:10],
            "target": (r["target"] or "").split(" [")[0],
            "preview": text[:120] + "…" if len(text) > 120 else text,
        }
        if r["resolution_note"]:
            row["note"] = r["resolution_note"]
        listing.append(row)
    return json.dumps({
        "total_matching": total,        # before limit — shows if the list is cut
        "returned": len(listing),
        "by_target": by_target,
        "lessons": listing,
    }, ensure_ascii=False, indent=2)


@mcp.tool()
def search_sessions(query: str, limit: int = 5, recent: bool = False) -> str:
    """Exact presweep token in closed summaries, newest first.
    recent=True or 'dnevni presweep'/'tjedni backfill' matches all literal terms,
    otherwise use FTS by relevance."""
    conn = db()
    if recent or casework.LOOKUP_TOKEN.fullmatch(query.strip()) or query.strip().casefold() in casework.SWEEP_QUERIES:
        try:
            return json.dumps(casework.find_sessions(conn,query,max(1,min(limit,100))),ensure_ascii=False)
        except ValueError as exc:
            return json.dumps({"error":str(exc)})
        finally:
            conn.close()
    rows = conn.execute(
        """SELECT s.id, s.started_at, s.ended_at, s.summary, bm25(sessions_fts) AS rank
           FROM sessions_fts JOIN sessions s ON s.id = sessions_fts.rowid
           WHERE sessions_fts MATCH ? ORDER BY rank LIMIT ?""",
        (fts_query(conn, query, "sessions_fts"), max(1, min(limit, 20)))).fetchall()
    conn.close()
    return json.dumps({"results": [dict(r) for r in rows]}, ensure_ascii=False, indent=2)


# ============================================================================
# 4. SKILL EVOLUTION — versioned proposals with human review gate
# ============================================================================

def skill_path(name: str) -> Path:
    """'ime-skilla'                     -> SKILLS_DIR/ime-skilla/SKILL.md
    'ime-skilla/references/x.md'        -> SKILLS_DIR/ime-skilla/references/x.md
    Time proposal mehanizam (diff/review/rollback) pokriva i reference module,
    Iznimka je samo kratki opis sučelja, bez promjena politike."""
    raw = name.strip().lower().replace("\\", "/")
    parts = [p for p in raw.split("/") if p and p != "."]
    if not parts or ".." in parts:
        raise ValueError("invalid skill name")
    safe_root = re.sub(r"[^a-z0-9_-]", "", parts[0].replace(" ", "-"))
    if safe_root != "smart-memory":
        raise ValueError("invalid skill name")
    if len(parts) == 1:
        path = SKILLS_DIR / safe_root / "SKILL.md"
        if not path.resolve().is_relative_to(SKILLS_DIR.resolve() / "smart-memory"):
            raise ValueError("skill target escapes configured skills root")
        return path
    sub = [re.sub(r"[^a-z0-9._-]", "", p.replace(" ", "-")) for p in parts[1:]]
    interface = raw == "smart-memory/agents/openai.yaml"
    if not interface and (not all(sub) or not sub[-1].endswith(".md")):
        raise ValueError("only .md files inside the skill folder can be targeted")
    path = SKILLS_DIR / safe_root / Path(*sub)
    if not path.resolve().is_relative_to(SKILLS_DIR.resolve() / "smart-memory"):
        raise ValueError("skill target escapes configured skills root")
    if interface and (path.is_symlink() or path.resolve()!=SKILLS_DIR.resolve().joinpath(*parts)):
        raise ValueError("unexpected interface target")
    return path


def _check_description(path, old, new):
    if path.suffix.lower() != ".yaml":
        return
    if not old or not new:
        raise ValueError("existing interface required")
    pattern = r'(?m)^  short_description: "[\w .,—–/-]{1,100}"$'
    if (len(re.findall(pattern,old)) != 1 or len(re.findall(pattern,new)) != 1
            or re.sub(pattern,"",old) != re.sub(pattern,"",new)):
        raise ValueError("only a plain short_description change is supported")


def snapshot(conn: sqlite3.Connection, name: str, content: str,
             changelog: str, proposal_id: int | None) -> int:
    last = conn.execute(
        "SELECT MAX(version) AS v FROM skill_versions WHERE skill_name=?", (name,)
    ).fetchone()["v"] or 0
    conn.execute(
        """INSERT INTO skill_versions(skill_name, version, content, content_hash,
                                      changelog, proposal_id, created_at)
           VALUES (?,?,?,?,?,?,?)""",
        (name, last + 1, content, hashlib.sha256(content.encode()).hexdigest()[:16],
         changelog, proposal_id, now()))
    return last + 1


@mcp.tool()
def propose_skill_change(skill_name: str, changelog: str, change_type: str = "patch",
                         old_str: str = "", new_str: str = "",
                         full_content: str = "", lesson_ids: list[int] | None = None,
                         evaluation_ids: list[int] | None = None, session_id: int | None = None,
                         task_id: str = "", client_id: str = "") -> str:
    """Propose a change to a skill (the agent's procedural memory). Does NOT
    modify any file — changes enter a review queue and are applied only after
    human approval via apply_proposal(). Call this when: you discovered a
    better workflow, hit an error and found the working path, the user
    corrected your approach, or a skill's instructions proved wrong/outdated.

    change_type='patch': targeted fix — provide old_str (must appear exactly
    once in the skill) and new_str. PREFERRED: token-efficient and reviewable.
    change_type='rewrite': full SKILL.md replacement via full_content.
    change_type='create': new skill — full_content must be a complete SKILL.md
    with YAML frontmatter (name, description; description must state both what
    the skill does AND when to trigger it).
    changelog: REQUIRED — one or two sentences: what changed and WHY."""
    if not changelog.strip():
        return json.dumps({"error":"changelog is required"})
    conn = db()
    try:
        sid = current_session(conn,session_id,task_id,client_id,create=False)
        path = skill_path(skill_name)
        lids=list(dict.fromkeys(int(i) for i in (lesson_ids or [])))
        eids=list(dict.fromkeys(int(i) for i in (evaluation_ids or [])))
        for ids,table in ((lids,"lessons"),(eids,"learning_evaluations")):
            for value in ids:
                if not conn.execute(f"SELECT 1 FROM {table} WHERE id=?",(value,)).fetchone():
                    raise ValueError(f"{table} id {value} does not exist")
    except (ValueError,TypeError) as exc:
        conn.close()
        return json.dumps({"error":str(exc)})
    existing = path.read_text(encoding="utf-8") if path.exists() else None
    diff_text = ""

    if change_type == "patch":
        if existing is None:
            conn.close()
            return json.dumps({"error": f"skill '{skill_name}' not found; use change_type='create'"})
        if not old_str or old_str not in existing:
            conn.close()
            return json.dumps({"error": "old_str not found in skill content"})
        if existing.count(old_str) > 1:
            conn.close()
            return json.dumps({"error": "old_str is not unique; provide more surrounding context"})
        candidate = existing.replace(old_str, new_str, 1)
    elif change_type == "rewrite":
        if existing is None:
            conn.close()
            return json.dumps({"error": f"skill '{skill_name}' not found; use change_type='create'"})
        candidate = full_content
    elif change_type == "create":
        if existing is not None:
            conn.close()
            return json.dumps({"error": f"skill '{skill_name}' already exists; use patch/rewrite"})
        if path.name == "SKILL.md" and not full_content.lstrip().startswith("---"):
            conn.close()
            return json.dumps({"error": "full_content must start with YAML frontmatter (---)"})
        candidate = full_content
    else:
        conn.close()
        return json.dumps({"error": "change_type must be patch | rewrite | create"})

    try:
        _check_description(path, existing, candidate)
    except ValueError as exc:
        conn.close()
        return json.dumps({"error":str(exc)})
    if not candidate.strip() or candidate == existing:
        conn.close()
        return json.dumps({"error":"proposed content must be nonempty and different"})

    if existing is not None:
        diff_text = "".join(difflib.unified_diff(
            existing.splitlines(keepends=True), candidate.splitlines(keepends=True),
            fromfile=f"{skill_name}/SKILL.md (current)",
            tofile=f"{skill_name}/SKILL.md (proposed)"))

    cur = conn.execute(
        """INSERT INTO skill_proposals(skill_name, change_type, old_str, new_str,
               full_content, changelog, diff, session_id, created_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (skill_name, change_type, old_str, new_str, full_content,
         changelog.strip(), diff_text, sid, now()))
    pid = cur.lastrowid
    base_hash=upgrade.content_hash(existing)
    conn.execute("UPDATE skill_proposals SET base_hash=?,lesson_ids=?,evaluation_ids=? WHERE id=?",
                 (base_hash,json.dumps(lids),json.dumps(eids),pid))
    for lid in lids:
        conn.execute("INSERT OR IGNORE INTO lesson_links VALUES (?,?,?,?)",(lid,"proposal",pid,now()))
    conn.commit()
    conn.close()
    return json.dumps({
        "proposal_id": pid, "status": "proposed",
        "base_hash":base_hash, "lesson_ids":lids, "evaluation_ids":eids,
        "note": "Queued for human review. Inform the user a skill change awaits "
                "approval (review_queue / apply_proposal).",
        "diff_preview": diff_text[:2000],
    }, ensure_ascii=False, indent=2)


@mcp.tool()
def review_queue() -> str:
    """List all pending skill proposals with their diffs, for human review."""
    conn = db()
    rows = conn.execute(
        """SELECT id, skill_name, change_type, changelog, diff, created_at,base_hash,lesson_ids,evaluation_ids
           FROM skill_proposals WHERE status='proposed' ORDER BY id""").fetchall()
    conn.close()
    return json.dumps({"pending": [dict(r) for r in rows]}, ensure_ascii=False, indent=2)


def _commit_skill_write(conn: sqlite3.Connection, name: str, path: Path, new_content: str,
                       expected_hash: str, changelog: str, proposal_id: int | None,
                       resolving_operation_id: str = "") -> dict:
    """Write under the OS lock with a durable compensation journal.

    Caller holds the file lock. A prepared journal survives a process crash;
    recovery restores old content unless an external editor changed the file.
    """
    current=path.read_text(encoding="utf-8") if path.exists() else None
    _check_description(path, current, new_content)
    if upgrade.content_hash(current) != expected_hash:
        raise ValueError("skill changed since reviewed version; reject and re-propose")
    if conn.execute("SELECT 1 FROM skill_write_journal WHERE target_path=? AND state='conflict' AND id<>?",(str(path.resolve()),resolving_operation_id)).fetchone():
        raise ValueError("unresolved skill recovery conflict; inspect skill_write_status before applying")
    operation_id=uuid.uuid4().hex
    # Preserve the initial/current preimage even for a first-ever change or an
    # external edit since the last recorded version.
    latest=conn.execute("SELECT content FROM skill_versions WHERE skill_name=? ORDER BY version DESC LIMIT 1",(name,)).fetchone()
    if current is not None and (not latest or latest["content"] != current):
        snapshot(conn,name,current,"baseline before approved change",None)
    conn.execute("INSERT INTO skill_write_journal(id,skill_name,target_path,old_content,new_content,old_hash,new_hash,state,created_at) VALUES (?,?,?,?,?,?,?,'prepared',?)",
                 (operation_id,name,str(path.resolve()),current,new_content,expected_hash,upgrade.content_hash(new_content),now()))
    conn.commit()
    try:
        conn.execute("BEGIN IMMEDIATE")
        check=path.read_text(encoding="utf-8") if path.exists() else None
        if upgrade.content_hash(check) != expected_hash:
            raise ValueError("skill changed immediately before write")
        upgrade.atomic_text(path,new_content)
        version=snapshot(conn,name,new_content,changelog,proposal_id)
        if proposal_id is not None:
            updated=conn.execute("UPDATE skill_proposals SET status='applied',resolved_at=? WHERE id=? AND status='proposed'",(now(),proposal_id)).rowcount
            if updated != 1:
                raise ValueError("proposal was concurrently resolved")
        conn.execute("UPDATE skill_write_journal SET state='committed',resolved_at=? WHERE id=?",(now(),operation_id))
        if resolving_operation_id:
            conn.execute("UPDATE skill_write_journal SET state='resolved',detail=?,resolved_at=? WHERE id=?",(changelog,now(),resolving_operation_id))
        conn.commit()
        return {"version":version,"operation_id":operation_id,"path":str(path)}
    except Exception:
        conn.rollback()
        # This also handles replace succeeded but the SQLite commit failed.
        # If compensation itself fails, prepared stays durable for next boot.
        upgrade.recover_writes(conn,SKILLS_DIR)
        raise


def recover_skill_writes() -> list[dict]:
    """Startup recovery hook; safe only through the same cross-process lock."""
    with _skill_lock, upgrade.skill_file_lock(DB_PATH.parent / ".skill-write.lock"):
        conn=db()
        try:
            return upgrade.recover_writes(conn,SKILLS_DIR)
        finally:
            conn.close()


@mcp.tool()
def skill_write_status() -> str:
    """Inspect durable skill-write journal, including recovery conflicts."""
    conn=db()
    try:
        rows=conn.execute("SELECT id,skill_name,target_path,old_hash,new_hash,state,detail,created_at,resolved_at FROM skill_write_journal ORDER BY created_at DESC LIMIT 30").fetchall()
        operations=[]
        for r in rows:
            item=dict(r)
            path=Path(r['target_path']).resolve()
            if path.is_relative_to(SKILLS_DIR.resolve() / "smart-memory"):
                item['current_hash']=upgrade.content_hash(path.read_text(encoding='utf-8') if path.exists() else None)
            operations.append(item)
        return json.dumps({"operations":operations},ensure_ascii=False,indent=2)
    finally:
        conn.close()


@mcp.tool()
def resolve_skill_recovery(operation_id: str, action: str, expected_hash: str, reason: str) -> str:
    """Human-approved resolution of a crash-recovery conflict.

    Inspect skill_write_status first. accept_current preserves external edits;
    restore_previous restores the saved preimage. Both require the reviewed
    current_hash and a reason. This never applies a pending proposal.
    """
    if action not in {'accept_current','restore_previous'} or not expected_hash or not reason.strip():
        return json.dumps({'error':'action accept_current | restore_previous, expected_hash and reason required'})
    with _skill_lock,upgrade.skill_file_lock(DB_PATH.parent/'.skill-write.lock'):
        conn=db()
        try:
            row=conn.execute("SELECT * FROM skill_write_journal WHERE id=? AND state='conflict'",(operation_id,)).fetchone()
            if not row:
                raise ValueError('recovery conflict not found')
            path=Path(row['target_path']).resolve()
            if not path.is_relative_to(SKILLS_DIR.resolve() / "smart-memory"):
                raise ValueError('recovery target escapes configured skills root')
            current=path.read_text(encoding='utf-8') if path.exists() else None
            if upgrade.content_hash(current)!=expected_hash:
                raise ValueError('current file differs from the reviewed hash')
            if action=='restore_previous' and row['old_content'] is None:
                raise ValueError('previous version did not exist; preserve current file with accept_current, then review removal manually')
            if action=='restore_previous':
                _commit_skill_write(conn,row['skill_name'],path,row['old_content'],expected_hash,'approved recovery: '+reason,None,resolving_operation_id=operation_id)
            else:
                if current is not None:
                    snapshot(conn,row['skill_name'],current,'accepted external edit after recovery: '+reason,None)
                conn.execute("UPDATE skill_write_journal SET state='resolved',detail=?,resolved_at=? WHERE id=?",(action+': '+reason,now(),operation_id))
                conn.commit()
            return json.dumps({'resolved':operation_id,'action':action})
        except (ValueError,OSError,sqlite3.Error) as exc:
            conn.rollback()
            return json.dumps({'error':str(exc)})
        finally:
            conn.close()


@mcp.tool()
def apply_proposal(proposal_id: int, expected_hash: str = "") -> str:
    """Apply an approved skill proposal: writes SKILL.md to disk and snapshots
    a new version (rollback always possible). ONLY call this after the human
    has explicitly approved the proposal in conversation."""
    with _skill_lock, upgrade.skill_file_lock(DB_PATH.parent / ".skill-write.lock"):
        conn=db()
        try:
            upgrade.recover_writes(conn,SKILLS_DIR)
            p=conn.execute("SELECT * FROM skill_proposals WHERE id=?",(proposal_id,)).fetchone()
            if not p or p["status"]!="proposed":
                raise ValueError("proposal not found or already resolved")
            if not p["base_hash"]:
                raise ValueError("legacy proposal has no reviewed base hash; reject and re-propose")
            if expected_hash and expected_hash!=p["base_hash"]:
                raise ValueError("expected_hash differs from the reviewed proposal")
            path=skill_path(p["skill_name"])
            existing=path.read_text(encoding="utf-8") if path.exists() else None
            if p["change_type"]=="patch":
                if existing is None or existing.count(p["old_str"])!=1:
                    raise ValueError("patch preimage must occur exactly once")
                candidate=existing.replace(p["old_str"],p["new_str"],1)
            else:
                candidate=p["full_content"]
            result=_commit_skill_write(conn,p["skill_name"],path,candidate,p["base_hash"],p["changelog"],proposal_id)
            return json.dumps(dict(result,applied=proposal_id,skill=p["skill_name"],evaluation_ids=json.loads(p["evaluation_ids"]),
                                   reminder="Changed skill is loaded in a new task/session."),ensure_ascii=False,indent=2)
        except (ValueError,OSError,sqlite3.Error) as exc:
            conn.rollback()
            return json.dumps({"error":str(exc),"proposal_id":proposal_id})
        finally:
            conn.close()


@mcp.tool()
def reject_proposal(proposal_id: int, reason: str = "") -> str:
    """Reject a pending skill proposal (human decision)."""
    conn = db()
    conn.execute(
        "UPDATE skill_proposals SET status='rejected', changelog = changelog || ?, resolved_at=? WHERE id=? AND status='proposed'",
        (f" [rejected: {reason}]" if reason else " [rejected]", now(), proposal_id))
    conn.commit()
    conn.close()
    return json.dumps({"rejected": proposal_id})


@mcp.tool()
def skill_history(skill_name: str) -> str:
    """List the version history of a skill (version, changelog, hash, date)."""
    conn = db()
    rows = conn.execute(
        """SELECT version, content_hash, changelog, created_at
           FROM skill_versions WHERE skill_name=? ORDER BY version DESC""",
        (skill_name,)).fetchall()
    conn.close()
    return json.dumps({"skill": skill_name, "versions": [dict(r) for r in rows]},
                      ensure_ascii=False, indent=2)


@mcp.tool()
def rollback_skill(skill_name: str, version: int, expected_hash: str = "") -> str:
    """Restore a skill to a previous snapshot version (writes the file and
    records the rollback as a new version). Human-initiated only."""
    with _skill_lock, upgrade.skill_file_lock(DB_PATH.parent / ".skill-write.lock"):
        conn=db()
        try:
            upgrade.recover_writes(conn,SKILLS_DIR)
            row=conn.execute("SELECT content FROM skill_versions WHERE skill_name=? AND version=?",(skill_name,version)).fetchone()
            if not row:
                raise ValueError("version not found")
            path=skill_path(skill_name)
            current=path.read_text(encoding="utf-8") if path.exists() else None
            digest=expected_hash or upgrade.content_hash(current)
            result=_commit_skill_write(conn,skill_name,path,row["content"],digest,f"rollback to v{version}",None)
            return json.dumps(dict(result,rolled_back_to=version,recorded_as_version=result["version"]))
        except (ValueError,OSError,sqlite3.Error) as exc:
            conn.rollback()
            return json.dumps({"error":str(exc)})
        finally:
            conn.close()


@mcp.tool()
def export_project_knowledge(project: str, output_dir: str = "") -> str:
    """Generate a 'Baza Znanja' markdown snapshot for one project from the
    memory database (the single source of truth). The file is a portable Codex
    knowledge snapshot for review, archival use or another trusted workspace.
    Includes the project's active memories plus cross-project (global) ones,
    grouped by kind, with citations, confidence, provenance and open
    questions. Call this when the user asks to refresh/export the knowledge
    base, or suggest it after a session that added several project memories.
    output_dir: target directory below LEARNING_LOOP_EXPORT_ROOT (the root
    itself is used by default). Paths outside that root are rejected."""
    proj = project.strip().lower()
    if not proj:
        return json.dumps({"error": "project is required"})
    conn = db()
    rows = conn.execute(
        """SELECT * FROM memories WHERE status='active'
           AND (project = ? OR project = '')
           ORDER BY kind, created_at""", (proj,)).fetchall()
    conn.close()
    if not rows:
        return json.dumps({"error": f"no active memories for project '{proj}'"})

    # Mora pokrivati SVE vrste iz MEMORY_KINDS: zapis cija vrsta ovdje ne stoji
    # tiho ispada iz izvoza, a i dalje se broji u 'memories_included'.
    kind_titles = {
        "fact": "Činjenice", "legal_source": "Pravni izvori",
        "rule": "Pravila", "open_question": "Otvorena pitanja",
    }
    order = ["fact", "legal_source", "rule", "open_question"]
    assert set(order) == MEMORY_KINDS == set(kind_titles),         "kind_titles/order ne pokrivaju MEMORY_KINDS"
    scope_titles = {"always": "vrijedi uvijek", "activity": "uz radnju",
                    "topic": "po temi"}
    lines = [
        f"# Baza Znanja — {project}",
        "",
        f"> Generirano iz learning-loop baze: {now()}. Ovo je IZVEDENI snapshot —",
        "> izvor istine je learning-loop SQLite baza. Ne uređivati ručno;",
        "> izmjene raditi kroz remember()/reconcile() pa ponovno izvesti.",
        "",
    ]
    for kind in order:
        group = [r for r in rows if r["kind"] == kind]
        if not group:
            continue
        lines.append(f"## {kind_titles[kind]}")
        lines.append("")
        for r in group:
            oznaka = "" if r["project"] else " *(globalno)*"
            entry = f"- **[#{r['id']}]** {r['content']}{oznaka}"
            if r["kind"] == "rule":
                ladica = scope_titles.get(r["scope"], r["scope"])
                if r["activity"]:
                    ladica += f": {r['activity']}"
                entry += f"\n  - Ladica: {ladica}"
            if r["citation"]:
                entry += f"\n  - Izvor: {r['citation']}"
            if r["context"]:
                entry += f"\n  - Kontekst: {r['context']}"
            if r["confidence"] < 0.7:
                entry += f"\n  - ⚠ Pouzdanost: {r['confidence']:.0%} — provjeriti"
            entry += f"\n  - Zapisano: {r['created_at'][:10]}"
            lines.append(entry)
        lines.append("")

    export_root_raw = os.environ.get("LEARNING_LOOP_EXPORT_ROOT", "").strip()
    if not export_root_raw:
        return json.dumps({"error": "LEARNING_LOOP_EXPORT_ROOT nije postavljen"},
                          ensure_ascii=False)
    export_root = Path(export_root_raw).expanduser().resolve()
    requested = Path(output_dir).expanduser() if output_dir.strip() else export_root
    if not requested.is_absolute():
        requested = export_root / requested
    out_dir = requested.resolve()
    try:
        out_dir.relative_to(export_root)
    except ValueError:
        return json.dumps({
            "error": f"output_dir je izvan dopustenog izvoznog korijena {export_root}: {out_dir}"
        }, ensure_ascii=False)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"Baza_Znanja_{proj}.md"
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return json.dumps({
        "exported": str(out_path), "memories_included": len(rows),
        "reminder": "Snapshot je spremljen u lokalni Codex izvozni direktorij; "
                    "izvor istine ostaje loop.db.",
    }, ensure_ascii=False, indent=2)


@mcp.tool()
def loop_stats() -> str:
    """Storage/process health plus explicit outcome and evidence coverage metrics.
    Legacy access counts measure exposure; lesson closure alone proves no gain.
    """
    conn = db()
    by_kind = {r["kind"]: r["n"] for r in conn.execute(
        "SELECT kind, COUNT(*) n FROM memories WHERE status='active' GROUP BY kind")}
    by_status = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) n FROM memories GROUP BY status")}
    lessons = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) n FROM lessons GROUP BY status")}
    proposals = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) n FROM skill_proposals GROUP BY status")}
    top = [mem_dict(r) for r in conn.execute(
        """SELECT * FROM memories WHERE status='active'
           ORDER BY access_count DESC LIMIT 5""").fetchall()]
    sessions_n = conn.execute("SELECT COUNT(*) n FROM sessions").fetchone()["n"]
    feedback_counts=[dict(r) for r in conn.execute("SELECT event,origin,count(*) n FROM knowledge_feedback GROUP BY event,origin")]
    utility_counts={r["event"]:r["n"] for r in conn.execute("SELECT event,count(*) n FROM knowledge_feedback WHERE origin IN ('observed','user_correction') AND event IN ('helpful','corrected') GROUP BY event")}
    evidence_gaps=conn.execute("SELECT count(*) FROM memories m WHERE status='active' AND NOT EXISTS(SELECT 1 FROM memory_evidence e WHERE e.memory_id=m.id)").fetchone()[0]
    overdue=conn.execute("SELECT count(*) FROM memories WHERE status='active' AND review_at<>'' AND review_at<=?",(now(),)).fetchone()[0]
    evaluation_counts=conn.execute("SELECT count(*) n,COALESCE(sum(CASE WHEN (higher_is_better=1 AND after_score>before_score) OR (higher_is_better=0 AND after_score<before_score) THEN 1 ELSE 0 END),0) improved FROM learning_evaluations").fetchone()
    unlinked_folded=conn.execute("SELECT count(*) FROM lessons l WHERE status='folded' AND NOT EXISTS(SELECT 1 FROM lesson_links x WHERE x.lesson_id=l.id)").fetchone()[0]
    topic_stats = topics.stats(conn)
    last_review=conn.execute('SELECT created_at,metrics FROM topic_checks ORDER BY id DESC LIMIT 1').fetchone()
    topic_quality=dict(checked_at=last_review[0],stale=topic_similarity.stale(conn),
                       **json.loads(last_review[1])) if last_review else None
    helpful_top=[dict(r) for r in conn.execute("SELECT m.id,m.kind,m.content,sum(CASE f.event WHEN 'helpful' THEN 1 WHEN 'corrected' THEN -2 ELSE 0 END) outcome_balance FROM memories m JOIN knowledge_feedback f ON f.memory_id=m.id WHERE m.status='active' AND f.origin IN ('observed','user_correction') AND f.event IN ('helpful','corrected') GROUP BY m.id ORDER BY outcome_balance DESC LIMIT 5")]
    conn.close()
    return json.dumps({
        "memories_by_kind": by_kind, "memories_by_status": by_status,
        "memory_topics": topic_stats,
        "topic_quality": topic_quality,
        "lessons": lessons, "skill_proposals": proposals,
        "sessions": sessions_n, "most_reinforced_memories": top,
        "legacy_access_counts_note":"Historical exposure only; no longer used for ranking or increased by recall.",
        "feedback_events":feedback_counts,"utility_outcomes":utility_counts,"top_outcome_memories":helpful_top,
        "active_without_structured_evidence":evidence_gaps,"review_overdue":overdue,
        "evaluations":dict(evaluation_counts),"folded_without_structured_links":unlinked_folded,
        "measurement_note":"Lesson closure and proposal application measure processing, not proven answer improvement. Evaluation scores require report review.",
    }, ensure_ascii=False, indent=2)


# ----------------------------------------------------------------------------
# Tool groups by risk level. THE single source of truth: server_combined.py
# iterates these instead of repeating the list by hand, so a new tool cannot
# silently miss the remote connector (as resolve_lessons_bulk did). Every
# @mcp.tool() above belongs in exactly one group; check_tool_groups() enforces
# that at startup.
# ----------------------------------------------------------------------------

READONLY_TOOLS = (rules_for, list_lessons, search_sessions, review_queue,
                  skill_history, loop_stats, memory_details, review_open_questions,
                  list_memory_topics, topic_history, suggest_memory_topics, review_memory_topics,
                  learning_evaluations, skill_write_status, review_memory_evidence)
WRITE_TOOLS = (get_briefing, recall, remember, reconcile, log_session, resolve_lesson,
               resolve_lessons_bulk, propose_skill_change, reject_proposal,
               knowledge_feedback, update_memory_review, record_learning_evaluation, set_memory_topic,
               maintain_memory_topics, organize_memory_topics,
               )
DESTRUCTIVE_TOOLS = (forget, apply_proposal, rollback_skill, resolve_skill_recovery, undo_topic_change,
                     export_project_knowledge)


def check_tool_groups(extra: tuple = ()) -> None:
    """Fail loudly if a registered tool carries no risk level, or a group names
    a tool that was never registered. 'extra' lists tools of other modules on
    the same server (e.g. docs.py) so they are not reported as unclassified."""
    own = [f.__name__ for f in (*READONLY_TOOLS, *WRITE_TOOLS, *DESTRUCTIVE_TOOLS)]
    grouped = set(own) | {f.__name__ for f in extra}
    try:
        registered = {t.name for t in mcp._tool_manager.list_tools()}
    except AttributeError:  # FastMCP internals changed — never break boot over it
        return
    problems = []
    if registered - grouped:
        problems.append(f"registrirani bez razine rizika: {sorted(registered - grouped)}")
    if set(own) - registered:
        problems.append(f"u skupini, a nisu registrirani: {sorted(set(own) - registered)}")
    if len(own) != len(set(own)):
        problems.append(f"u dvije skupine: {sorted({n for n in own if own.count(n) > 1})}")
    if problems:
        raise RuntimeError("Razvrstavanje alata nije potpuno: " + "; ".join(problems))


# ----------------------------------------------------------------------------
# Dokumentacijski sloj (docs.db) — alati iz docs.py (opcionalan modul)
# ----------------------------------------------------------------------------
try:
    from docs import register_docs_tools
    register_docs_tools(mcp)
except Exception as _docs_err:  # server radi i bez docs sloja
    import sys as _sys
    print(f"[learning-loop] docs sloj nije ucitan: {_docs_err}", file=_sys.stderr)
