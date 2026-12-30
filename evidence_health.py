"""Batch, read-only freshness checks of structured memory/document evidence.

Freshness is derived at retrieval time: an unavailable or replaced source is
never silently certified, and historical memory/evidence rows are not rewritten.
"""
from __future__ import annotations

import sqlite3


def inspect(conn, memory_ids, docs_path):
    ids = list(dict.fromkeys(memory_ids))
    result = {mid: {'state': 'unlinked', 'needs_review': False, 'reasons': []}
              for mid in ids}
    if not ids:
        return result
    refs = []
    for start in range(0, len(ids), 400):
        batch = ids[start:start + 400]
        refs.extend(conn.execute(
            'SELECT * FROM memory_evidence WHERE memory_id IN (' + ','.join('?' for _ in batch) + ')', batch))
    dc = None
    try:
        if any(r['source_type'] == 'document' for r in refs) and docs_path.is_file():
            dc = sqlite3.connect(docs_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)
            dc.row_factory = sqlite3.Row
        cache = {}
        for ref in refs:
            health = result[ref['memory_id']]
            if health['state'] == 'unlinked':
                health['state'] = 'linked_unchecked'
            if ref['source_type'] != 'document':
                continue
            reason = ''
            try:
                if dc is None:
                    reason = 'database_unavailable'
                else:
                    key = (ref['document_id'], ref['chunk_id'])
                    if key not in cache:
                        doc = dc.execute('SELECT * FROM documents WHERE id=?', (key[0],)).fetchone()
                        chunk = (dc.execute('SELECT document_id FROM doc_chunks WHERE id=?', (key[1],)).fetchone()
                                 if key[1] else None)
                        cache[key] = doc, chunk
                    doc, chunk = cache[key]
                    if doc is None:
                        reason = 'missing_document'
                    elif doc['status'] != 'current':
                        reason = 'source_' + doc['status']
                    elif ref['document_hash'] and ref['document_hash'] != doc['content_hash']:
                        reason = 'source_changed'
                    elif ref['chunk_id'] and (chunk is None or chunk['document_id'] != ref['document_id']):
                        reason = 'missing_or_changed_chunk'
                    elif 'extraction_quality' in doc.keys() and doc['extraction_quality'] in {'partial', 'failed'}:
                        reason = 'source_' + doc['extraction_quality']
            except sqlite3.Error:
                reason = 'database_unavailable'
            if reason:
                health['needs_review'] = True
                if reason not in health['reasons']:
                    health['reasons'].append(reason)
            health['state'] = 'needs_review' if health['needs_review'] else 'current'
    except sqlite3.Error:
        for ref in refs:
            if ref['source_type'] == 'document':
                result[ref['memory_id']] = {'state': 'needs_review', 'needs_review': True,
                                           'reasons': ['database_unavailable']}
    finally:
        if dc is not None:
            dc.close()
    return result


def annotate(memory, health):
    memory['source_health'] = health
    if health['needs_review'] and memory['effective_validity'] not in {'expired', 'not_yet_valid'}:
        memory['effective_validity'] = 'needs_review'
    return memory
