"""Derived, project-scoped memory streams. The ledger remains the source of truth.

The unit of assignment is a replacement chain, including converging branches.
Insertion, replacement and relabelling run in the writer's transaction.
Independent claims can share a subject. Conflict decisions do not route entries.
Triggers also queue changes made by an older, still-running connector.
"""
from __future__ import annotations

import json
import re
import sqlite3

import topic_rules
import topic_engine as engine
from learning_upgrade import utcnow


SCHEMA = """
-- Merge accumulated FTS segments once. Freed pages can be reused by the
-- new indexes. Ordinary writes continue to use FTS5's own incremental merge.
INSERT INTO memories_fts(memories_fts) VALUES('optimize');
INSERT INTO lessons_fts(lessons_fts) VALUES('optimize');
INSERT INTO sessions_fts(sessions_fts) VALUES('optimize');

CREATE TABLE IF NOT EXISTS memory_topics (
    id INTEGER PRIMARY KEY,
    project TEXT NOT NULL, title TEXT NOT NULL, route TEXT NOT NULL,
    redirect INTEGER REFERENCES memory_topics(id)
);
CREATE INDEX IF NOT EXISTS topic_route ON memory_topics(project,route) WHERE redirect IS NULL;
CREATE TABLE IF NOT EXISTS memory_topic_members (
    memory_id INTEGER PRIMARY KEY REFERENCES memories(id),
    topic_id INTEGER NOT NULL REFERENCES memory_topics(id),
    method TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS topic_members ON memory_topic_members(topic_id);
CREATE TABLE IF NOT EXISTS memory_topic_changes (
    id INTEGER PRIMARY KEY, memory_id INTEGER NOT NULL REFERENCES memories(id),
    old_topic INTEGER NOT NULL REFERENCES memory_topics(id),
    new_topic INTEGER NOT NULL REFERENCES memory_topics(id),
    reason TEXT NOT NULL, created_at TEXT NOT NULL,
    session_id INTEGER REFERENCES sessions(id)
);
CREATE INDEX IF NOT EXISTS topic_changes_by_memory ON memory_topic_changes(memory_id);
CREATE TABLE IF NOT EXISTS memory_topic_pending (memory_id INTEGER PRIMARY KEY);
CREATE TRIGGER IF NOT EXISTS topic_insert AFTER INSERT ON memories BEGIN
    INSERT OR IGNORE INTO memory_topic_pending VALUES (new.id);
END;
CREATE TRIGGER IF NOT EXISTS topic_replacement AFTER UPDATE OF superseded_by ON memories
WHEN old.superseded_by IS NOT new.superseded_by BEGIN
    INSERT OR IGNORE INTO memory_topic_pending VALUES (new.id);
END;
-- The prefix keeps the duplicate index small. Always recheck the full text.
CREATE INDEX IF NOT EXISTS active_memory_key
    ON memories(kind,project,scope,substr(lower(trim(content)),1,64)) WHERE status='active';
CREATE INDEX IF NOT EXISTS memory_successor ON memories(superseded_by) WHERE superseded_by IS NOT NULL;
CREATE INDEX IF NOT EXISTS memory_reviews ON memory_review_history(memory_id);
CREATE INDEX IF NOT EXISTS unrelated_second ON unrelated_memories(second_id,first_id);
CREATE INDEX IF NOT EXISTS feedback_used_session ON knowledge_feedback(session_id)
    WHERE event='used' AND origin IN ('observed','user_correction');
CREATE INDEX IF NOT EXISTS feedback_actual ON knowledge_feedback(memory_id,event)
    WHERE origin IN ('observed','user_correction') AND event IN ('used','helpful','corrected');
CREATE INDEX IF NOT EXISTS evidence_by_chunk ON memory_evidence(chunk_id) WHERE chunk_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS evidence_by_document ON memory_evidence(document_id) WHERE document_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS evidence_by_mail ON memory_evidence(mail_entry_id) WHERE mail_entry_id<>'';

-- A status, date, verification or usage update does not change searchable text.
DROP TRIGGER IF EXISTS memories_au;
CREATE TRIGGER memories_au AFTER UPDATE OF content, context, kind ON memories
WHEN old.content IS NOT new.content OR old.context IS NOT new.context OR old.kind IS NOT new.kind
BEGIN
    INSERT INTO memories_fts(memories_fts,rowid,content,context,kind)
        VALUES ('delete',old.id,old.content,old.context,old.kind);
    INSERT INTO memories_fts(rowid,content,context,kind)
        VALUES (new.id,new.content,new.context,new.kind);
END;
INSERT OR IGNORE INTO memory_topic_pending
    SELECT id FROM memories WHERE NOT EXISTS (
        SELECT 1 FROM memory_topic_members WHERE memory_id=memories.id);
"""


SCHEMA += engine.SCHEMA


def _upgrade_subjects(conn):
    """Unify v1 fragments without reclassifying the ledger or losing an old ID.

    Only generated, named routes have a single meaning per project. 'other'
    is shared by unrelated standalones. Manual subjects remain user-owned.
    The partial unique index also marks completion for older installations.
    """
    conn.execute("DROP TRIGGER IF EXISTS topic_separate")
    named = """redirect IS NULL AND route NOT IN ('knowledge/other','rules/other')
               AND route NOT GLOB '*/manual/*'"""
    fragments = conn.execute(f"""
        WITH active AS (SELECT id, min(id) OVER (PARTITION BY project,route) target
                        FROM memory_topics WHERE {named})
        SELECT id,target FROM active WHERE id<>target ORDER BY id""").fetchall()
    stamp = utcnow()
    for old, target in fragments:
        conn.execute("""INSERT INTO memory_topic_changes(memory_id,old_topic,new_topic,reason,created_at)
                        SELECT memory_id,topic_id,?,?,? FROM memory_topic_members WHERE topic_id=?""",
                     (target, "Objedinjavanje iste teme unutar projekta uz očuvane odluke o tvrdnjama",
                      stamp, old))
        conn.execute("UPDATE memory_topic_members SET topic_id=? WHERE topic_id=?", (target, old))
        conn.execute("UPDATE memory_topics SET redirect=? WHERE id=?", (target, old))
    conn.execute(f"""CREATE UNIQUE INDEX IF NOT EXISTS one_stream_per_subject
                    ON memory_topics(project,route) WHERE {named}""")


def migrate(conn):
    """Called after the base schema. SQLite DDL, queue and backfill commit together."""
    with conn:
        conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        _upgrade_subjects(conn)
        sync(conn)
        validate(conn)
        conn.execute("PRAGMA optimize")


def validate(conn):
    """Abort the whole backfill on a gap, a severed replacement or an orphan."""
    broken = conn.execute("""
        SELECT 1 FROM memories m
        LEFT JOIN memory_topic_members a ON a.memory_id=m.id
        LEFT JOIN memory_topics t ON t.id=a.topic_id
        LEFT JOIN memory_topic_members b ON b.memory_id=m.superseded_by
        WHERE t.id IS NULL OR t.redirect IS NOT NULL OR
            (m.superseded_by IS NOT NULL AND a.topic_id IS NOT b.topic_id)
        UNION ALL
        SELECT 1 FROM memory_topic_members a LEFT JOIN memories m ON m.id=a.memory_id
        WHERE m.id IS NULL LIMIT 1
    """).fetchone()
    if broken:
        raise ValueError("Invalid memory stream backfill")


def ready(conn):
    """Fast path per database, including a database restored into the same path."""
    try:
        pending, installed, organized = conn.execute("""
            SELECT EXISTS(SELECT 1 FROM memory_topic_pending),
                   EXISTS(SELECT 1 FROM sqlite_schema WHERE type='index'
                          AND name='one_stream_per_subject'),
                   EXISTS(SELECT 1 FROM sqlite_schema WHERE name='topic_generation')""").fetchone()
    except sqlite3.OperationalError as exc:
        if 'no such table: memory_topic_pending' in str(exc):
            return False
        raise
    if not organized:
        with conn:
            conn.executescript("BEGIN IMMEDIATE;\n" + engine.SCHEMA)
    if pending or not installed:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if not installed:
                _upgrade_subjects(conn)
            sync(conn)
            if not installed:
                validate(conn)
                conn.execute("PRAGMA optimize")
    return True


def _marks(values):
    return ",".join("?" for _ in values)


def _chain(conn, mid):
    # UNION, not UNION ALL: even corrupt legacy cycles terminate.
    chain = conn.execute("""
        WITH RECURSIVE successors(id) AS (
            VALUES(?) UNION
            SELECT m.superseded_by FROM memories m JOIN successors s ON s.id=m.id
              WHERE m.superseded_by IS NOT NULL
        ), tree(id) AS (
            SELECT id FROM successors UNION
            SELECT m.id FROM memories m JOIN tree t ON t.id=m.superseded_by
        )
        SELECT m.id,m.project,m.kind,m.content,m.superseded_by,a.topic_id,a.method
        FROM tree t JOIN memories m ON m.id=t.id
        LEFT JOIN memory_topic_members a ON a.memory_id=m.id
        ORDER BY m.superseded_by IS NULL DESC,m.id DESC""", (mid,)).fetchall()
    if not chain or chain[0]["superseded_by"] is not None:
        raise ValueError("Missing memory or invalid replacement chain")
    return chain


def ensure_independent(conn, mid, others):
    """A claim cannot dismiss another version of itself as independent."""
    if set(others).intersection(r["id"] for r in _chain(conn, mid)):
        raise ValueError("Cannot dismiss a member of the same replacement chain")


def _check_replacements(conn, ids):
    # This constraint concerns a chain of replacements, never its entire topic.
    if len(ids) < 2:
        return
    marks = _marks(ids)
    if conn.execute(f"""SELECT 1 FROM unrelated_memories WHERE first_id IN ({marks})
                        AND second_id IN ({marks}) LIMIT 1""", (*ids,*ids)).fetchone():
        raise ValueError("Unrelated memories cannot be part of the same replacement chain")


def _resolve(conn, topic_id):
    topic = conn.execute("""
        WITH RECURSIVE paths(id) AS (
            VALUES(?) UNION SELECT t.redirect FROM memory_topics t JOIN paths p ON t.id=p.id
             WHERE t.redirect IS NOT NULL
        )
        SELECT t.* FROM paths p JOIN memory_topics t ON t.id=p.id WHERE t.redirect IS NULL
        """, (topic_id,)).fetchone()
    if not topic:
        raise ValueError("Unknown topic_id")
    return topic


def _create(conn, project, title, route):
    return conn.execute("INSERT INTO memory_topics(project,title,route) VALUES(?,?,?)",
                        (project, title, route)).lastrowid


def _attach(conn, chain, target, method, reason="", session_id=None):
    emptied = set()
    for r in chain:
        old = r["topic_id"]
        if old == target:
            continue
        if old:
            conn.execute("""INSERT INTO memory_topic_changes
                (memory_id,old_topic,new_topic,reason,created_at,session_id) VALUES(?,?,?,?,?,?)""",
                (r["id"], old, target, reason or method, utcnow(), session_id))
            emptied.add(old)
        conn.execute("""INSERT INTO memory_topic_members(memory_id,topic_id,method)
                        VALUES (?,?,?) ON CONFLICT(memory_id) DO UPDATE SET
                        topic_id=excluded.topic_id,method=excluded.method""",
                     (r["id"], target, method if not r["superseded_by"] else "replacement"))
    for old in emptied:
        # Keep previous references usable when the last member is moved.
        conn.execute("""UPDATE memory_topics SET redirect=? WHERE id=? AND NOT EXISTS
                       (SELECT 1 FROM memory_topic_members WHERE topic_id=?)""", (target, old, old))


def _family(kind):
    return engine.family(kind)


def _phrases(text):
    # Do not let dates, reconciliation boilerplate or an isolated acronym
    # create a match. Only use substantive tokens from the claim itself.
    return re.findall(r"[a-z]{5,}", topic_rules.fold(text))[:48]


def _similar(conn, head):
    """Conservative fallback for new subjects outside the local vocabulary.

    FTS narrows the search. Require both a repeated phrase and high overlap;
    ambiguous matches in different streams stay unassigned to either one.
    """
    words = _phrases(head["content"])
    terms = set(words)
    if len(terms) < 5:
        return None
    phrases = set(zip(words, words[1:], words[2:]))
    # Search original terms for FTS unicode61, which does not transliterate đ.
    tokens = list(dict.fromkeys(re.findall(r"[^\W\d_]{5,}", head["content"].lower())))[:8]
    if not tokens:
        return None
    query = "content : (" + " OR ".join('"' + t + '"' for t in tokens) + ")"
    candidates = conn.execute("""
        SELECT m.content, t.id, t.route FROM memories_fts f
        JOIN memories m ON m.id=f.rowid JOIN memory_topic_members a ON a.memory_id=m.id
        JOIN memory_topics t ON t.id=a.topic_id
        WHERE memories_fts MATCH ? AND m.project=? AND m.superseded_by IS NULL
          AND t.project=? AND t.route=? AND m.id<>?
        ORDER BY bm25(memories_fts),m.id LIMIT 8""",
        (query, head["project"], head["project"], _family(head["kind"]) + "other", head["id"]))
    matches = set()
    for r in candidates:
        if engine.incompatible(head["content"],r["content"]):
            continue
        other = _phrases(r["content"])
        shared = terms.intersection(other)
        if (len(shared) >= 5 and len(shared) >= 0.6 * len(terms.union(other))
                and phrases.intersection(zip(other, other[1:], other[2:]))):
            matches.add(r["id"])
    return next(iter(matches)) if len(matches) == 1 else None


def _automatic(conn, chain):
    head = chain[0]
    project = head["project"] or ""
    family = _family(head["kind"])
    matched,method = engine.match(conn,head)
    if matched:
        return matched,method
    if method=="ambiguous":
        return _create(conn,project,engine.short_title(head),family+"other"),"review"
    # A specific, manually named subject may be reused on an exact phrase.
    # Never choose between competing names, or route a rule to a fact stream.
    opening = " " + " ".join(re.findall(r"\w+", topic_rules.fold(head["content"][:240]))) + " "
    named = []
    for tid, title in conn.execute("""SELECT id,title FROM memory_topics WHERE project=?
            AND redirect IS NULL AND route GLOB ?""", (project, family + "manual/*")):
        words = re.findall(r"\w+", topic_rules.fold(title))
        if (len(words) >= 2 and (len("".join(words)) >= 9 or engine.anchors(title))
                and " " + " ".join(words) + " " in opening and not engine.incompatible(head["content"],title)):
            named.append(tid)
    if len(named) == 1:
        return named[0], "title"
    if len(named)>1:
        return _create(conn,project,engine.short_title(head),family+"other"),"review"
    if engine.anchors(head["content"]):
        return _create(conn, project, engine.short_title(head), family + "other"), "standalone"
    match = _similar(conn, head)
    if match:
        return match, "phrase"
    # Keep only a filtered short description on a provisional subject.
    return _create(conn, project, engine.short_title(head), family + "other"), "standalone"


def sync(conn, preferred=None, session_id=None):
    """Drain only dirty chains. Never infer an update to a fact, its status or sources."""
    if not conn.in_transaction:
        raise RuntimeError("Topic updates require the caller's write transaction")
    queued = {r[0] for r in conn.execute("SELECT memory_id FROM memory_topic_pending")}
    for mid in sorted(queued):
        if mid not in queued:
            continue
        chain = _chain(conn, mid)
        ids = [r["id"] for r in chain]
        queued.difference_update(ids)
        _check_replacements(conn, ids)
        existing = [r["topic_id"] for r in chain if r["topic_id"]]
        requested = (preferred or {}).get(mid)
        if requested:
            topic = _resolve(conn, requested)
            if topic["project"] != chain[0]["project"] or not engine.same_kind(topic,chain[0]["kind"]):
                raise ValueError("Topic belongs to another project or family")
            target, method = topic["id"], "explicit"
        elif existing:
            # When a new record supersedes one from an established stream, keep
            # that stream's ID unless the replacement was explicitly assigned.
            selected = next((r for r in chain if r["method"] == "explicit" and r["topic_id"] in existing), None)
            target = selected["topic_id"] if selected else existing[-1]
            if (len(existing) > 1 and chain[0]["topic_id"] in existing
                    and any(r["project"] != chain[0]["project"] for r in chain)):
                target = chain[0]["topic_id"]
            method = "replacement"
        else:
            target, method = _automatic(conn, chain)
        _attach(conn, chain, target, method, session_id=session_id)
        for r in chain:
            if r["topic_id"] is None:
                engine.record_decision(conn,r["id"],target,method)
        if not existing and not requested and method=="standalone":
            keys=engine.anchors(chain[0]['content'])
            if len(keys)==1:
                engine.add_aliases(conn,target,keys)
    conn.execute("DELETE FROM memory_topic_pending")


def assign(conn, memory_ids, topic_id, title, reason, session_id):
    """Move whole histories only. Validate every member before writing anything."""
    ids = list(dict.fromkeys(memory_ids))
    title = " ".join(title.split())
    if not ids or len(ids) > 100 or not reason.strip() or bool(topic_id) == bool(title) or len(title) > 120:
        raise ValueError("Provide 1..100 memory_ids, a reason and either topic_id or new_title (max 120)")
    found = {}
    projects = set()
    for mid in ids:
        if mid not in found:
            chain = _chain(conn, mid)
            projects.add(chain[0]["project"])
            found.update((r["id"], r) for r in chain)
    if len(projects) != 1:
        raise ValueError("Multiple projects cannot be grouped manually")
    project = projects.pop()
    families={_family(r["kind"]) for r in found.values() if not r["superseded_by"]}
    if len(families)!=1:
        raise ValueError("Rules cannot be grouped with facts")
    if topic_id:
        topic = _resolve(conn, topic_id)
        if topic["project"] != project or not topic["route"].startswith(next(iter(families))):
            raise ValueError("Topic belongs to another project or family")
        target = topic["id"]
    else:
        title=engine.checked_label(title)
        route = _family(next(r for r in found.values() if not r["superseded_by"])["kind"]) + "manual/" + topic_rules.fold(title)
        same = next((r for r in conn.execute("""SELECT id,title FROM memory_topics WHERE project=?
                     AND redirect IS NULL""", (project,)) if topic_rules.fold(r[1]) == topic_rules.fold(title)), None)
        if same:
            raise ValueError(f"Existing topic, use topic_id={same[0]}")
        target = _create(conn, project, title, route)
    _attach(conn, list(found.values()), target, "explicit", reason.strip(), session_id)
    return {"topic_id": target, "memory_ids": sorted(found),
            "moved": sum(r["topic_id"] != target for r in found.values())}


def annotate(conn, records):
    """Attach the durable navigation handle to recall/briefing results in batches."""
    by_id = {}
    for r in records:
        by_id.setdefault(r["id"], []).append(r)
    ids = list(by_id)
    for start in range(0, len(ids), 400):
        batch = ids[start:start + 400]
        rows = conn.execute(f"""SELECT a.memory_id,t.id,t.title,a.method,t.route FROM memory_topic_members a
                             JOIN memory_topics t ON t.id=a.topic_id WHERE a.memory_id IN ({_marks(batch)})""", batch)
        for mid, tid, title, method, route in rows:
            for r in by_id[mid]:
                r.update(topic_id=tid, topic_title=title, topic_method=method)
                # A standalone topic's generated title can repeat a withdrawn
                # assertion. Display a current label without rewriting history
                # or touching subject labels and manually named streams.
                if (r.get("origin") == "user_correction" and r.get("status") == "active"
                        and method == "replacement" and route == engine.family(r["kind"]) + "other"):
                    r.update(topic_title=engine.short_title(r), topic_title_from_correction=True)
    return records


def stats(conn):
    return dict(conn.execute("""SELECT count(*) topics,coalesce(sum(n),0) assigned,
                   count(*) FILTER(WHERE n>1) multi_record_topics,
                   coalesce(sum(n) FILTER(WHERE n>1),0) in_multi_record_topics,
                   count(*) FILTER(WHERE n=1) single_record_topics
                   FROM (SELECT count(*) n FROM memory_topic_members GROUP BY topic_id)""").fetchone())


_SUMMARY = """
    SELECT a.topic_id, t.title, t.project, count(*) total,
           sum(m.status='active') active,
           sum(m.status='superseded') superseded, sum(m.status='deprecated') deprecated,
           sum(m.status='active' AND m.kind='open_question'
               AND coalesce(m.work_status,'') NOT IN ('resolved','cancelled')) open_questions,
           min(m.created_at) first_at, max(m.created_at) last_at
    FROM memory_topic_members a JOIN memory_topics t ON t.id=a.topic_id
    JOIN memories m ON m.id=a.memory_id
"""


def list_topics(conn, query, project, limit, offset, singleton_only):
    conditions, args = [], []
    title_order, prefix = "", ""
    if project.strip():
        conditions.append("t.project=?")
        args.append(project.strip().lower())
    if query.strip():
        # Literal words only. A retired match finds the full topic, not just
        # records matching the query. No ranking or feedback side effects.
        tokens = list(dict.fromkeys(re.findall(r"\w+", query.lower())))[:12]
        if not tokens:
            raise ValueError("Provide at least one search term")
        fts = "content : (" + " AND ".join('"' + t + '"*' for t in tokens) + ")"
        terms = tuple(topic_rules.fold(t) for t in tokens)

        def matches_title(title):
            words = re.findall(r"\w+", topic_rules.fold(title))
            return int(all(any(w.startswith(t) for w in words) for t in terms))

        conn.create_function("matches_title", 1, matches_title, deterministic=True)
        prefix = """WITH headings AS MATERIALIZED (
            SELECT id FROM memory_topics WHERE redirect IS NULL AND matches_title(title)
            UNION SELECT a.topic_id FROM topic_aliases a JOIN memory_topics t ON t.id=a.topic_id
            WHERE t.redirect IS NULL AND matches_title(a.phrase)) """
        conditions.append("""a.topic_id IN (
            SELECT id FROM headings UNION SELECT ma.topic_id FROM memories_fts f
            JOIN memory_topic_members ma ON ma.memory_id=f.rowid WHERE memories_fts MATCH ?)""")
        args.append(fts)
        title_order = "(a.topic_id IN (SELECT id FROM headings)) DESC, "
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    having = " HAVING count(*)=1" if singleton_only else ""
    limit = min(100, max(1, limit))
    offset = max(0, offset)
    rows = conn.execute(prefix + _SUMMARY + where + " GROUP BY a.topic_id" + having +
        " ORDER BY " + title_order + "last_at DESC, a.topic_id DESC LIMIT ? OFFSET ?",
        (*args, limit + 1, offset)).fetchall()
    result = [dict(r) for r in rows[:limit]]
    # Avoid copying private content into topic names. Disambiguate split
    # subjects using a short, status-labelled sample in the directory only.
    if result:
        page = {r["topic_id"]:r for r in result}
        for row in conn.execute(f"""
            WITH ranked AS (
                SELECT a.topic_id, m.id, row_number() OVER (
                    PARTITION BY a.topic_id ORDER BY m.created_at DESC,m.id DESC) AS position
                FROM memory_topic_members a JOIN memories m ON m.id=a.memory_id
                WHERE a.topic_id IN ({_marks(page)}))
            SELECT r.topic_id, m.id, m.status, substr(m.content,1,125) preview
            FROM ranked r JOIN memories m ON m.id=r.id WHERE r.position=1
            """, tuple(page)):
            latest = dict(row)
            page[latest.pop("topic_id")]["latest"] = latest
    return {"topics": result, "next_offset": offset + limit if len(rows) > limit else None}


def history(conn, topic_id, memory_id, limit, offset, newest_first, render, health):
    if bool(topic_id) == bool(memory_id):
        raise ValueError("Provide either topic_id or memory_id")
    if memory_id:
        r = conn.execute("SELECT topic_id FROM memory_topic_members WHERE memory_id=?", (memory_id,)).fetchone()
        if not r:
            raise ValueError("Unknown memory_id")
        topic_id = r[0]
    requested = topic_id if isinstance(topic_id, list) else [topic_id]
    if not 1 <= len(requested) <= 100:
        raise ValueError("Provide 1..100 topic IDs")
    streams = {_resolve(conn, tid)["id"] for tid in requested}
    targets = sorted(streams)
    marks = _marks(targets)
    summaries = [dict(r) for r in conn.execute(_SUMMARY +
        f" WHERE a.topic_id IN ({marks}) GROUP BY a.topic_id ORDER BY a.topic_id", targets)]
    if len(summaries) != len(targets):
        raise ValueError("Missing or empty stream")
    if len(summaries) == 1:
        summary = summaries[0]
        topic = _resolve(conn, targets[0])
        summary["separate_topic_ids"] = [r[0] for r in conn.execute(
            """SELECT id FROM memory_topics WHERE project=? AND route=? AND redirect IS NULL
            AND id<>? ORDER BY id""", (topic["project"],topic["route"],targets[0]))] if not topic["route"].endswith("/other") else []
    else:
        summary = {k:sum(r[k] for r in summaries)
                   for k in ("total","active","superseded","deprecated","open_questions")}
        summary.update(streams=summaries, first_at=min(r["first_at"] for r in summaries),
                       last_at=max(r["last_at"] for r in summaries))
    limit = min(50, max(1, limit))
    offset = max(0, offset)
    direction = "DESC" if newest_first else "ASC"
    rows = conn.execute(f"""SELECT m.*,a.method,a.topic_id FROM memory_topic_members a JOIN memories m ON m.id=a.memory_id
                         WHERE a.topic_id IN ({marks}) ORDER BY m.created_at {direction},m.id {direction}
                         LIMIT ? OFFSET ?""", (*targets,limit,offset)).fetchall()
    states = health(conn, rows)
    entries = {}
    for r in rows:
        item = render(r, source_health=states[r["id"]])
        item.update(source_session=r["source_session"], updated_at=r["updated_at"], topic_method=r["method"], topic_id=r["topic_id"],
                    evidence=[], reviews=[], supersedes=[], topic_changes=[])
        entries[r["id"]] = item
    ids = list(entries)
    if ids:
        marks = _marks(ids)
        for r in conn.execute(f"""SELECT memory_id,id,source_type,document_id,chunk_id,
                                 document_version,observed_at,verified_at,reference_status
                                 FROM memory_evidence WHERE memory_id IN ({marks}) ORDER BY id""", ids):
            entries[r["memory_id"]]["evidence"].append({k: v for k,v in dict(r).items() if v and k != "memory_id"})
        for r in conn.execute(f"""SELECT * FROM memory_review_history WHERE memory_id IN ({marks})
                                ORDER BY created_at,id""", ids):
            review = dict(r)
            for key in ("old_values", "new_values"):
                try:
                    review[key] = json.loads(review[key])
                except (TypeError, ValueError):
                    pass
            entries[r["memory_id"]]["reviews"].append(review)
        for r in conn.execute(f"SELECT * FROM memory_topic_changes WHERE memory_id IN ({marks}) ORDER BY id", ids):
            entries[r["memory_id"]]["topic_changes"].append(dict(r))
        for mid, successor in conn.execute(f"SELECT id,superseded_by FROM memories WHERE superseded_by IN ({marks}) ORDER BY id", ids):
            entries[successor]["supersedes"].append(mid)
    end = offset + len(rows)
    return {"topic": summary, "order": "created_at,id " + direction, "entries": list(entries.values()),
            "next_offset": end if end < summary["total"] else None,
            "note": "Redoslijed unosa u memoriju. Puni izvori su u memory_details(memory_id)."}
