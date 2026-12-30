"""Surface unassessed, explicitly used sources without inventing feedback."""
from __future__ import annotations

import sqlite3


def pending(conn, session_id, docs_path, limit=10):
    session = conn.execute('SELECT task_id,client_id FROM sessions WHERE id=?', (session_id,)).fetchone()
    ids = [session_id]
    if session and session['task_id']:
        ids = [r[0] for r in conn.execute('SELECT id FROM sessions WHERE task_id=? AND client_id=?', tuple(session))]
    marks = ','.join('?' for _ in ids)
    memory = [dict(r) for r in conn.execute(f"""
        SELECT f.memory_id,f.retrieval_id,f.response_ref,f.session_id
        FROM knowledge_feedback f WHERE f.event='used'
        AND f.origin IN ('observed','user_correction') AND f.session_id IN ({marks})
        AND NOT EXISTS (SELECT 1 FROM knowledge_feedback a
          WHERE a.memory_id=f.memory_id AND a.retrieval_id IS f.retrieval_id
          AND a.response_ref=f.response_ref AND a.event IN ('helpful','corrected')
          AND a.origin IN ('observed','user_correction')
          AND (f.retrieval_id IS NOT NULL OR (f.response_ref!='' AND a.session_id IN ({marks}))))
        ORDER BY f.id DESC LIMIT ?""", (*ids, *ids, limit))]
    documents = []
    doc_status = 'available'
    if docs_path.is_file():
        dc = None
        try:
            dc = sqlite3.connect(docs_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)
            dc.row_factory = sqlite3.Row
            # Old installed schemas are expected before first document tool use.
            columns = {r[1] for r in dc.execute('PRAGMA table_info(docs_search_feedback)')}
            ref = 'f.response_ref' if 'response_ref' in columns else "''"
            same_ref = 'AND a.response_ref=f.response_ref' if 'response_ref' in columns else ''
            documents = [dict(r) for r in dc.execute(f"""
                SELECT f.search_id,f.document_id,f.chunk_id,{ref} AS response_ref,f.session_id
                FROM docs_search_feedback f JOIN docs_search_events e ON e.id=f.search_id
                WHERE f.outcome='used' AND e.source IN ('user','observed','production')
                AND f.session_id IN ({marks})
                AND NOT EXISTS (SELECT 1 FROM docs_search_feedback a
                  WHERE a.search_id=f.search_id AND a.document_id=f.document_id
                  AND a.chunk_id=f.chunk_id AND a.outcome IN ('helpful','corrected') {same_ref})
                ORDER BY f.id DESC LIMIT ?""", (*map(str, ids), limit))]
        except sqlite3.Error:
            doc_status = 'unavailable'
        finally:
            if dc is not None:
                dc.close()
    else:
        doc_status = 'unavailable'
    return {'memories': memory, 'documents': documents, 'documents_status': doc_status,
            'limit_per_type': limit,
            'reminder': 'Optional follow-up only when an observed outcome exists. No feedback is not failure; never infer helpful from used.'}
