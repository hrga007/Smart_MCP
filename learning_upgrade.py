"""Additive storage primitives for evidence, scoped sessions and safe skill writes.

No database is opened at import time. Production and isolated tests use the same
schema; evaluation feedback is retained for audit but never treated as utility.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_evidence (
 id INTEGER PRIMARY KEY, memory_id INTEGER NOT NULL REFERENCES memories(id),
 source_type TEXT NOT NULL, document_id INTEGER, chunk_id INTEGER,
 document_hash TEXT DEFAULT '', document_version TEXT DEFAULT '',
 mail_entry_id TEXT DEFAULT '', mail_store_id TEXT DEFAULT '',
 uri TEXT DEFAULT '', source_ref TEXT DEFAULT '', quote TEXT DEFAULT '',
 observed_at TEXT NOT NULL, verified_at TEXT DEFAULT '', reference_status TEXT NOT NULL,
 evidence_hash TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(memory_id, evidence_hash)
);
CREATE INDEX IF NOT EXISTS evidence_memory ON memory_evidence(memory_id);
CREATE TABLE IF NOT EXISTS unrelated_memories (
 first_id INTEGER NOT NULL REFERENCES memories(id), second_id INTEGER NOT NULL REFERENCES memories(id),
 reviewed_at TEXT NOT NULL, note TEXT DEFAULT '', PRIMARY KEY(first_id, second_id), CHECK(first_id < second_id)
);
CREATE TABLE IF NOT EXISTS retrieval_events (
 id TEXT PRIMARY KEY, query TEXT NOT NULL, memory_ids TEXT NOT NULL,
 session_id INTEGER REFERENCES sessions(id), origin TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS knowledge_feedback (
 id INTEGER PRIMARY KEY, memory_id INTEGER NOT NULL REFERENCES memories(id),
 event TEXT NOT NULL CHECK(event IN ('retrieved','used','helpful','corrected')),
 retrieval_id TEXT REFERENCES retrieval_events(id), session_id INTEGER REFERENCES sessions(id),
 origin TEXT NOT NULL CHECK(origin IN ('observed','user_correction','synthetic','evaluation')),
 note TEXT DEFAULT '', event_key TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS feedback_memory ON knowledge_feedback(memory_id,event,origin);
CREATE TABLE IF NOT EXISTS learning_evaluations (
 id INTEGER PRIMARY KEY, observation TEXT NOT NULL, change_ref TEXT NOT NULL,
 test_case TEXT NOT NULL, metric TEXT NOT NULL, before_score REAL NOT NULL,
 after_score REAL NOT NULL, higher_is_better INTEGER NOT NULL DEFAULT 1,
 sample_size INTEGER NOT NULL, origin TEXT NOT NULL, artifact_ref TEXT NOT NULL,
 session_id INTEGER REFERENCES sessions(id), created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evaluation_lessons (
 evaluation_id INTEGER NOT NULL REFERENCES learning_evaluations(id),
 lesson_id INTEGER NOT NULL REFERENCES lessons(id), PRIMARY KEY(evaluation_id,lesson_id)
);
CREATE TABLE IF NOT EXISTS lesson_links (
 lesson_id INTEGER NOT NULL REFERENCES lessons(id), target_type TEXT NOT NULL,
 target_id INTEGER NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(lesson_id,target_type,target_id)
);
CREATE TABLE IF NOT EXISTS skill_write_journal (
 id TEXT PRIMARY KEY, skill_name TEXT NOT NULL, target_path TEXT NOT NULL,
 old_content TEXT, new_content TEXT NOT NULL, old_hash TEXT NOT NULL,
 new_hash TEXT NOT NULL, state TEXT NOT NULL, detail TEXT DEFAULT '',
 created_at TEXT NOT NULL, resolved_at TEXT
);
CREATE TABLE IF NOT EXISTS memory_review_history (
 id INTEGER PRIMARY KEY, memory_id INTEGER NOT NULL REFERENCES memories(id),
 old_values TEXT NOT NULL, new_values TEXT NOT NULL, reason TEXT NOT NULL,
 session_id INTEGER REFERENCES sessions(id), created_at TEXT NOT NULL
);
"""

COLUMNS = {
 'sessions': {'task_id': "TEXT NOT NULL DEFAULT ''", 'client_id': "TEXT NOT NULL DEFAULT ''"},
 'memories': {
  'verified_at': "TEXT DEFAULT ''", 'valid_from': "TEXT DEFAULT ''", 'valid_to': "TEXT DEFAULT ''",
  'validity_status': "TEXT NOT NULL DEFAULT 'unverified'", 'work_status': "TEXT DEFAULT ''",
  'due_at': "TEXT DEFAULT ''", 'due_source_ref': "TEXT DEFAULT ''", 'review_at': "TEXT DEFAULT ''",
  'review_reason': "TEXT DEFAULT ''"},
 'lessons': {'project': "TEXT DEFAULT ''", 'observation_ref': "TEXT DEFAULT ''",
             'priority': 'INTEGER NOT NULL DEFAULT 2'},
 'skill_proposals': {'base_hash': "TEXT DEFAULT ''", 'lesson_ids': "TEXT DEFAULT '[]'",
                     'evaluation_ids': "TEXT DEFAULT '[]'"},
}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def migrate(conn: sqlite3.Connection) -> None:
    for table, columns in COLUMNS.items():
        existing = {r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
        for name, definition in columns.items():
            if name not in existing:
                conn.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')
    conn.executescript(SCHEMA)
    if 'response_ref' not in {r[1] for r in conn.execute('PRAGMA table_info(knowledge_feedback)')}:
        conn.execute("ALTER TABLE knowledge_feedback ADD COLUMN response_ref TEXT NOT NULL DEFAULT ''")
    # Historic sessions remain unscoped; the unique constraint applies only to
    # newly identifiable tasks and does not rewrite their historical identity.
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS scoped_open_session ON sessions(task_id,client_id) WHERE ended_at IS NULL AND (task_id<>'' OR client_id<>'')")
    conn.commit()


def session(conn: sqlite3.Connection, session_id: int | None = None,
            task_id: str = '', client_id: str = '', create: bool = False) -> int | None:
    task_id, client_id = task_id.strip(), client_id.strip()
    if session_id is not None:
        row = conn.execute('SELECT * FROM sessions WHERE id=?', (session_id,)).fetchone()
        if not row or row['ended_at']:
            raise ValueError('session_id does not identify an open session')
        if (task_id and task_id != row['task_id']) or (client_id and client_id != row['client_id']):
            raise ValueError('session_id belongs to a different task/client')
        return row['id']
    if not task_id and not client_id and not create:
        return None  # compatibility: unscoped writes have no invented provenance
    owned_transaction = not conn.in_transaction
    if owned_transaction:
        conn.execute('BEGIN IMMEDIATE')
    try:
        if task_id or client_id:
            row = conn.execute('SELECT id FROM sessions WHERE ended_at IS NULL AND task_id=? AND client_id=?',
                               (task_id, client_id)).fetchone()
            if row:
                if owned_transaction:
                    conn.commit()
                return row['id']
        sid = conn.execute('INSERT INTO sessions(started_at,task_id,client_id) VALUES (?,?,?)',
                           (utcnow(), task_id, client_id)).lastrowid
        if owned_transaction:
            conn.commit()
        return sid
    except Exception:
        if owned_transaction:
            conn.rollback()
        raise


def timestamp(value: str, field: str) -> str:
    """Normalize a sourced instant to UTC.

    Date-only values use UTC calendar days. valid_to and due_at include that
    entire day (23:59:59); other dates begin at 00:00:00. For local/legal time
    boundaries callers must provide an explicit timezone-qualified datetime.
    """
    if not value or not value.strip():
        return ''
    try:
        parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            if len(value.strip()) != 10:
                raise ValueError('datetime requires an explicit timezone')
            parsed = parsed.replace(tzinfo=timezone.utc)
            if field in {'valid_to','due_at'}:
                parsed = parsed.replace(hour=23,minute=59,second=59)
        return parsed.astimezone(timezone.utc).isoformat(timespec='seconds')
    except (ValueError, TypeError) as exc:
        raise ValueError(f'{field}: ISO date or timezone-qualified datetime required') from exc


def effective_validity(values: dict, as_of: str) -> str:
    """Compare actual instants, including legacy date-only/space-separated text."""
    try:
        point=datetime.fromisoformat(timestamp(as_of,'as_of'))
        bounds={key:datetime.fromisoformat(timestamp(str(values[key]),key))
                for key in ('valid_from','valid_to','review_at') if values.get(key)}
    except ValueError:
        return 'needs_review'
    if values.get('validity_status')=='expired' or ('valid_to' in bounds and bounds['valid_to']<point):
        return 'expired'
    if 'valid_from' in bounds and bounds['valid_from']>point:
        return 'not_yet_valid'
    if 'review_at' in bounds and bounds['review_at']<=point:
        return 'review_due'
    return values.get('validity_status') or 'unverified'


def validate_review(kind: str, fields: dict, has_evidence: bool) -> dict:
    result = dict(fields)
    for key in ('verified_at','valid_from','valid_to','due_at','review_at'):
        result[key] = timestamp(str(result.get(key) or ''), key)
    if result['valid_from'] and result['valid_to'] and result['valid_from'] > result['valid_to']:
        raise ValueError('valid_from must not be later than valid_to')
    if result['verified_at'] and result['verified_at'] > utcnow():
        raise ValueError('verified_at cannot be in the future')
    if result.get('validity_status', 'unverified') not in {'unverified','current','needs_review','expired'}:
        raise ValueError('validity_status must be unverified | current | needs_review | expired')
    if (result['verified_at'] or result.get('validity_status') == 'current') and not has_evidence:
        raise ValueError('verification/current status requires structured evidence')
    status = result.get('work_status', '')
    if status and (kind != 'open_question' or status not in {'open','in_progress','blocked','resolved','cancelled'}):
        raise ValueError('work_status is only for open_question: open | in_progress | blocked | resolved | cancelled')
    if result['due_at'] and not str(result.get('due_source_ref', '')).strip():
        raise ValueError('due_at requires due_source_ref; never infer a deadline from age')
    if result['review_at'] and not str(result.get('review_reason', '')).strip():
        raise ValueError('review_at requires review_reason')
    return result


def evidence_records(evidence: list[dict] | None, docs_path: Path) -> list[dict]:
    records = []
    if evidence and len(evidence) > 30:
        raise ValueError('at most 30 evidence references per operation')
    for raw in evidence or []:
        kind = str(raw.get('source_type', '')).strip().lower()
        if kind not in {'document','mail','user','observation','url'}:
            raise ValueError('source_type must be document | mail | user | observation | url')
        r = {key: str(raw.get(key) or '').strip() for key in
             ('mail_entry_id','mail_store_id','uri','source_ref','quote')}
        r.update(source_type=kind, document_id=None, chunk_id=None,
                 document_hash='', document_version='', reference_status='reference_only',
                 observed_at=timestamp(str(raw.get('observed_at') or utcnow()), 'observed_at'),
                 verified_at=timestamp(str(raw.get('verified_at') or ''), 'evidence.verified_at'))
        if r['verified_at'] and r['verified_at'] > utcnow():
            raise ValueError('evidence.verified_at cannot be in the future')
        if kind == 'document':
            if not docs_path.is_file():
                raise ValueError('document evidence requires the configured docs database')
            doc_id, chunk_id = raw.get('document_id', raw.get('doc_id')), raw.get('chunk_id')
            if not doc_id and not chunk_id:
                raise ValueError('document evidence requires document_id or chunk_id')
            dc = sqlite3.connect(docs_path.resolve().as_uri() + '?mode=ro', uri=True)
            dc.row_factory = sqlite3.Row
            try:
                if chunk_id:
                    chunk = dc.execute('SELECT document_id,content FROM doc_chunks WHERE id=?', (int(chunk_id),)).fetchone()
                    if not chunk or (doc_id and int(doc_id) != chunk['document_id']):
                        raise ValueError('chunk does not exist or belongs to another document')
                    doc_id = chunk['document_id']
                    if r['quote'] and r['quote'] not in chunk['content']:
                        raise ValueError('evidence quote is not present in the referenced chunk')
                    r['chunk_id'] = int(chunk_id)
                doc = dc.execute('SELECT * FROM documents WHERE id=?', (int(doc_id),)).fetchone()
                if not doc:
                    raise ValueError('document evidence does not exist')
                if r['quote'] and not chunk_id:
                    if not any(r['quote'] in c[0] for c in dc.execute('SELECT content FROM doc_chunks WHERE document_id=?',(int(doc_id),))):
                        raise ValueError('evidence quote is not present in the referenced document')
                r['document_id'] = int(doc_id)
                r['document_version'] = str(doc['version'] or '') if 'version' in doc.keys() else ''
                r['document_hash'] = str(doc['content_hash'] or '') if 'content_hash' in doc.keys() else ''
                r['reference_status'] = 'resolved'  # reference integrity, not claim truth
            finally:
                dc.close()
        elif kind == 'mail' and not r['mail_entry_id']:
            raise ValueError('mail evidence requires mail_entry_id')
        elif kind in {'user','observation'} and not r['source_ref']:
            raise ValueError('user/observation evidence requires a traceable source_ref')
        elif kind == 'url' and not r['uri'].startswith(('https://','http://')):
            raise ValueError('URL evidence requires an http(s) URI')
        r['evidence_hash'] = hashlib.sha256(json.dumps({k:v for k,v in r.items() if k!='observed_at'},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        records.append(r)
    return records


def insert_evidence(conn: sqlite3.Connection, memory_id: int, records: list[dict]) -> None:
    for record in records:
        data = dict(record, memory_id=memory_id, created_at=utcnow())
        conn.execute(f"INSERT OR IGNORE INTO memory_evidence ({','.join(data)}) VALUES ({','.join('?' for _ in data)})", tuple(data.values()))


def feedback(conn: sqlite3.Connection, ids: list[int], event: str, query: str,
             retrieval_id: str, session_id: int | None, origin: str, note: str = '',
             event_id: str = '', response_ref: str = '') -> dict:
    if len(response_ref) > 500:
        raise ValueError('response_ref exceeds 500 characters')
    if event not in {'retrieved','used','helpful','corrected'}:
        raise ValueError('event must be retrieved | used | helpful | corrected')
    if origin not in {'observed','user_correction','synthetic','evaluation'}:
        raise ValueError('origin must be observed | user_correction | synthetic | evaluation')
    ids = list(dict.fromkeys(int(i) for i in ids))
    if len(ids) > 100 or (not ids and event != 'retrieved'):
        raise ValueError('provide 1..100 memory_ids')
    for mid in ids:
        if not conn.execute('SELECT 1 FROM memories WHERE id=?', (mid,)).fetchone():
            raise ValueError(f'memory {mid} does not exist')
    retrieval_session_id=session_id
    if retrieval_id:
        retrieval = conn.execute('SELECT * FROM retrieval_events WHERE id=?', (retrieval_id,)).fetchone()
        if not retrieval:
            raise ValueError('retrieval_id does not exist')
        if not set(ids) <= set(json.loads(retrieval['memory_ids'])):
            raise ValueError('feedback contains memories outside this retrieval')
        retrieval_session_id=retrieval['session_id']
        if session_id != retrieval_session_id:
            # Delayed outcomes belong to the new assessment session, while the
            # retrieval keeps its original provenance. Permit continuity only
            # for a closed source session of the same explicitly scoped task.
            source=conn.execute('SELECT * FROM sessions WHERE id=?',(retrieval_session_id,)).fetchone() if retrieval_session_id is not None else None
            assessor=conn.execute('SELECT * FROM sessions WHERE id=?',(session_id,)).fetchone() if session_id is not None else None
            same_task=bool(source and assessor and source['ended_at'] and not assessor['ended_at']
                           and source['task_id'] and source['task_id']==assessor['task_id']
                           and source['client_id']==assessor['client_id'])
            if not same_task:
                raise ValueError('feedback requires the original open session or a new open session with the same explicit task_id/client_id after the source session closes')
        if retrieval['origin'] in {'synthetic','evaluation'}:
            origin = retrieval['origin']  # cannot launder test exposure into utility
    elif event == 'retrieved':
        retrieval_id = uuid.uuid4().hex
        conn.execute('INSERT INTO retrieval_events VALUES (?,?,?,?,?,?)',
                     (retrieval_id, query, json.dumps(ids), session_id, origin, utcnow()))
    elif not event_id:
        raise ValueError('non-retrieval feedback requires retrieval_id or explicit event_id')
    if event in {'helpful','corrected'} and not note.strip():
        raise ValueError('helpful/corrected feedback requires an outcome or correction note')
    inserted = 0
    inserted_ids = []
    for mid in ids:
        key = f'{event_id or retrieval_id}:{event}:{mid}'
        previous = conn.execute('SELECT response_ref FROM knowledge_feedback WHERE event_key=?', (key,)).fetchone()
        if previous and previous['response_ref'] != response_ref:
            raise ValueError('feedback retry has a different response_ref; use a distinct retrieval/event_id for another answer')
        count = conn.execute('INSERT OR IGNORE INTO knowledge_feedback(memory_id,event,retrieval_id,session_id,origin,note,event_key,created_at,response_ref) VALUES (?,?,?,?,?,?,?,?,?)',
                             (mid,event,retrieval_id or None,session_id,origin,note,key,utcnow(),response_ref)).rowcount
        inserted += count
        if count:
            inserted_ids.append(mid)
    return {'retrieval_id':retrieval_id or None,'recorded':inserted,'origin':origin,'response_ref':response_ref,
            'inserted_memory_ids':inserted_ids,
            'retrieval_session_id':retrieval_session_id,'assessment_session_id':session_id,
            'utility_eligible':origin in {'observed','user_correction'} and event in {'helpful','corrected'}}


def utility(conn: sqlite3.Connection, memory_id: int) -> float:
    return utility_from_counts(outcome_counts(conn, [memory_id])[memory_id])


def outcome_counts(conn: sqlite3.Connection, ids: list[int]) -> dict[int, dict]:
    """Fetch the explicit outcomes for one candidate window in a single read."""
    counts = {mid: {} for mid in ids}
    if ids:
        marks = ','.join('?' for _ in ids)
        for mid, event, n in conn.execute(f"""
            SELECT memory_id,event,count(*) FROM knowledge_feedback
            WHERE memory_id IN ({marks}) AND origin IN ('observed','user_correction')
            AND event IN ('used','helpful','corrected') GROUP BY memory_id,event""", ids):
            counts[mid][event] = n
    return counts


def utility_from_counts(counts: dict) -> float:
    return max(-0.2,min(0.15,0.025 * (counts.get('helpful',0) - 2*counts.get('corrected',0))))


def content_hash(content: str | None) -> str:
    return 'absent' if content is None else hashlib.sha256(content.encode('utf-8')).hexdigest()


def atomic_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True,exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '.',suffix='.tmp',dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8',newline='') as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary,path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def skill_file_lock(lock_path: Path):
    """OS-released cross-process lock also serializes crash-journal recovery."""
    lock_path.parent.mkdir(parents=True,exist_ok=True)
    with open(lock_path,'a+b') as handle:
        handle.seek(0,os.SEEK_END)
        if handle.tell()==0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        if os.name=='nt':
            import msvcrt
            msvcrt.locking(handle.fileno(),msvcrt.LK_LOCK,1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(),fcntl.LOCK_EX)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name=='nt':
                msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
            else:
                fcntl.flock(handle.fileno(),fcntl.LOCK_UN)


def recover_writes(conn: sqlite3.Connection, skills_root: Path) -> list[dict]:
    """Compensate a crash before SQLite commit; never overwrite external edits."""
    result = []
    for row in conn.execute("SELECT * FROM skill_write_journal WHERE state='prepared'").fetchall():
        path = Path(row['target_path']).resolve()
        if not path.is_relative_to(skills_root.resolve() / "smart-memory"):
            state, detail = 'conflict', 'journal target outside configured skills root'
        else:
            current = path.read_text(encoding='utf-8') if path.exists() else None
            digest = content_hash(current)
            if digest == row['new_hash']:
                if row['old_content'] is None:
                    path.unlink()
                else:
                    atomic_text(path,row['old_content'])
                state, detail = 'recovered', 'restored pre-operation content after interrupted transaction'
            elif digest == row['old_hash']:
                state, detail = 'recovered', 'file still has pre-operation content'
            else:
                state, detail = 'conflict', 'external edit detected; manual review required'
        conn.execute('UPDATE skill_write_journal SET state=?,detail=?,resolved_at=? WHERE id=?',
                     (state,detail,utcnow(),row['id']))
        result.append({'operation_id':row['id'],'state':state,'detail':detail})
    conn.commit()
    return result
