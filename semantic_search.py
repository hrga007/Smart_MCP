"""Optional, offline multilingual retrieval over a derived, local SQLite index.

No model downloads or indexing occur in a search request. Exact citations and
document permissions/status are always resolved against the current corpus.
"""
from __future__ import annotations

import hashlib
import math
import json
import os
import re
import unicodedata
from contextlib import closing
from pathlib import Path
import sqlite3
import threading

MODEL = 'minishlab/potion-multilingual-128M'
FORMAT = 'potion-token-windows-384-48-v1'
_lock = threading.RLock()
_models = {}
_indexes = {}


def fingerprint(row):
    return hashlib.sha256(json.dumps([row['title'], row['section_ref'], row['content']],
                                    ensure_ascii=False).encode('utf-8')).hexdigest()


def encoder(cache_dir, *, download=False):
    key = str(Path(cache_dir).resolve())
    with _lock:
        if key not in _models:
            os.environ.setdefault('HF_HOME', str(Path(key) / 'hf-home'))
            os.environ.setdefault('HF_HUB_DISABLE_XET', '1')
            from fastembed import TextEmbedding
            _models[key] = TextEmbedding(MODEL, cache_dir=key, threads=4,
                                        local_files_only=not download)
        return _models[key]


def windows(tokenizer, title, content):
    """Token windows cover the whole passage, including its final paragraph."""
    offsets = [(a, b) for a, b in tokenizer.encode(content).offsets if b > a]
    if not offsets:
        return []
    title_offsets = [(a, b) for a, b in tokenizer.encode(title).offsets if b > a]
    prefix = title[:title_offsets[min(63, len(title_offsets) - 1)][1]] if title_offsets else ''
    result = []
    for pos in range(0, len(offsets), 336):
        start, end = offsets[pos][0], offsets[min(pos + 383, len(offsets) - 1)][1]
        result.append((start, end, prefix + '\n' + content[start:end]))
        if pos + 384 >= len(offsets):
            break
    return result


def build(docs_path, *, download=False, progress=None):
    """Incremental rebuild; a single transaction keeps the previous index usable."""
    import numpy as np
    docs_path = Path(docs_path).resolve()
    model = encoder(docs_path.parent / 'models', download=download)
    revision = Path(model.model._model_dir).name
    from tokenizers import Tokenizer
    tokenizer = Tokenizer.from_str(model.model.tokenizer.to_str())
    tokenizer.no_truncation()
    tokenizer.no_padding()
    index_path = docs_path.with_name('semantic.db')
    source = sqlite3.connect(docs_path.as_uri() + '?mode=ro', uri=True)
    source.row_factory = sqlite3.Row
    index = sqlite3.connect(index_path, timeout=1)
    try:
        index.executescript('''
            CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS vectors(chunk_id INTEGER, start INTEGER, end INTEGER,
                vector BLOB NOT NULL, PRIMARY KEY(chunk_id,start));
        ''')
        index.execute('BEGIN IMMEDIATE')
        meta = dict(index.execute('SELECT key,value FROM metadata'))
        if meta.get('format') != FORMAT or meta.get('model') != MODEL or meta.get('revision') != revision:
            index.execute('DELETE FROM vectors')
            index.execute('DELETE FROM chunks')
        prior = dict(index.execute('SELECT id,fingerprint FROM chunks'))
        rows = source.execute('''SELECT c.id AS chunk_id,c.section_ref,c.content,d.title
            FROM doc_chunks c JOIN documents d ON d.id=c.document_id ORDER BY c.id''').fetchall()
        live = set()
        updated = 0
        for number, row in enumerate(rows, 1):
            cid, digest = row['chunk_id'], fingerprint(row)
            live.add(cid)
            if prior.get(cid) != digest:
                parts = windows(tokenizer, row['title'], row['content'] or '')
                vectors = list(model.passage_embed([p[2] for p in parts], batch_size=16)) if parts else []
                index.execute('DELETE FROM vectors WHERE chunk_id=?', (cid,))
                for part, vector in zip(parts, vectors, strict=True):
                    array = np.asarray(vector, dtype=np.float32)
                    array /= max(float(np.linalg.norm(array)), 1e-12)
                    index.execute('INSERT INTO vectors VALUES (?,?,?,?)',
                                  (cid, part[0], part[1], array.tobytes()))
                index.execute('INSERT OR REPLACE INTO chunks VALUES (?,?)', (cid, digest))
                updated += 1
            if progress and (number % 100 == 0 or number == len(rows)):
                progress(number, len(rows))
        for cid in prior.keys() - live:
            index.execute('DELETE FROM vectors WHERE chunk_id=?', (cid,))
            index.execute('DELETE FROM chunks WHERE id=?', (cid,))
        metadata = {'format': FORMAT, 'model': MODEL, 'source_db': str(docs_path),
                    'revision': revision,
                    'chunks': str(len(live))}
        index.executemany('INSERT OR REPLACE INTO metadata VALUES (?,?)', metadata.items())
        index.commit()
        return {'chunks': len(live), 'updated': updated,
                'vectors': index.execute('SELECT count(*) FROM vectors').fetchone()[0],
                'model': MODEL, 'index': str(index_path)}
    finally:
        index.close()
        source.close()


_refresh_lock = threading.Lock()
_refresh_jobs = {}


def schedule_refresh(docs_path):
    """Coalesce ingests after commit; persistent generations survive a restart."""
    path = Path(docs_path).resolve()
    if not path.with_name("semantic.db").is_file():
        return
    with _refresh_lock:
        if path in _refresh_jobs:
            _refresh_jobs[path] = True
            return
        _refresh_jobs[path] = False
    try:
        threading.Thread(target=_refresh_worker, args=(path,), name="semantic-refresh", daemon=True).start()
    except RuntimeError:
        # Ingest is committed. A subsequent ingest or server start retries the durable request.
        with _refresh_lock:
            _refresh_jobs.pop(path, None)


def _refresh_worker(path):
    while True:
        try:
            with closing(sqlite3.connect(path, timeout=15)) as db:
                exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='semantic_refresh'").fetchone()
                row = db.execute("SELECT requested, completed FROM semantic_refresh WHERE id=1").fetchone() if exists else None
                if row and row[0] > row[1]:
                    try:
                        build(path, download=False)
                    except Exception as exc:
                        db.execute("UPDATE semantic_refresh SET last_error=? WHERE id=1", (type(exc).__name__,))
                    else:
                        db.execute("UPDATE semantic_refresh SET completed=max(completed,?),last_error='' WHERE id=1", (row[0],))
                    db.commit()
        finally:
            with _refresh_lock:
                again = _refresh_jobs.pop(path, False)
                if again:
                    _refresh_jobs[path] = False
        if not again:
            return


def _load(path):
    import numpy as np
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _lock:
        if key not in _indexes:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
                meta = dict(conn.execute('SELECT key,value FROM metadata'))
                fingerprints = dict(conn.execute('SELECT id,fingerprint FROM chunks'))
                values = conn.execute('SELECT chunk_id,start,end,vector FROM vectors').fetchall()
            if meta.get('format') != FORMAT or meta.get('model') != MODEL or not values:
                raise ValueError('index_requires_rebuild')
            matrix = np.vstack([np.frombuffer(v[3], dtype=np.float32) for v in values])
            value = (meta, fingerprints, [v[:3] for v in values], matrix)
            _indexes.clear()  # one corpus per process; bound cached derived data
            _indexes[key] = value
        return _indexes[key]


def search(conn, docs_path, query, where='', params=(), limit=80):
    """Apply the same SQL filters as lexical search, then verify returned text."""
    path = Path(docs_path).resolve()
    index_path = path.with_name('semantic.db')
    if not index_path.is_file():
        return [], {'state': 'index_missing', 'mode': 'lexical'}
    try:
        import numpy as np
        meta, fingerprints, values, matrix = _load(index_path)
        if meta.get('source_db') != str(path):
            raise ValueError('index_requires_rebuild')
        allowed = {r[0] for r in conn.execute('''SELECT c.id FROM doc_chunks c
            JOIN documents d ON d.id=c.document_id WHERE 1=1''' + where, params)}
        missing = len(allowed - fingerprints.keys())
        if not allowed:
            return [], {'state': 'ready', 'mode': 'hybrid', 'model': MODEL,
                        'stale_candidates_skipped': 0, 'unindexed_chunks': 0}
        model = encoder(os.environ.get('LEARNING_LOOP_SEMANTIC_MODELS') or path.parent / 'models')
        if meta.get('revision') != Path(model.model._model_dir).name:
            raise ValueError('index_requires_rebuild')
        query_vector = np.asarray(next(model.query_embed(query)), dtype=np.float32)
        query_vector /= max(float(np.linalg.norm(query_vector)), 1e-12)
        # A full matrix-vector product avoids copying the entire embedding matrix
        # for every request. Only permitted rows participate in ranking.
        scores = matrix @ query_vector
        if not np.isfinite(scores).all() or not np.any(query_vector):
            raise ValueError('invalid_embedding')
        positions = np.fromiter((i for i, v in enumerate(values) if v[0] in allowed), dtype=np.intp)
        order = positions[np.argsort(-scores[positions], kind='stable')]
        hits, seen, stale = [], set(), 0
        for rank in order:
            cid, start, end = values[int(rank)]
            if cid in seen:
                continue
            seen.add(cid)
            row = conn.execute('''SELECT c.id AS chunk_id,c.section_ref,c.content,
                d.id AS doc_id,d.family,d.title,d.version,d.status,0.0 AS rank
                FROM doc_chunks c JOIN documents d ON d.id=c.document_id WHERE c.id=?''' + where,
                               [cid] + list(params)).fetchone()
            if not row or fingerprint(row) != fingerprints.get(cid):
                stale += 1
                continue
            hits.append((float(scores[rank]), dict(row), (start, end)))
            if len(hits) >= limit:
                break
        return hits, {'state': 'ready' if not stale and not missing else 'partial',
                      'mode': 'hybrid', 'model': MODEL, 'stale_candidates_skipped': stale,
                      'unindexed_chunks': missing}
    except Exception as exc:
        # Avoid vendor exception strings (paths/URLs). Lexical results remain usable.
        return [], {'state': 'unavailable', 'mode': 'lexical', 'reason': type(exc).__name__,
                    'hint': 'Run Install.cmd again.'}


# Bilingual concept groups for titles and section headings, independent of the
# embedding model. Only candidate selection uses whitespace repair. Never
# rewrite source text, identifiers, quotes or offsets.
_CONCEPTS = (
    ('godisnj', 'annual', 'yearly'), ('izvjesc', 'izvjest', 'report'),
    ('nadzor', 'nadziran', 'supervis', 'oversight'),
    ('identitet', 'identity', 'identification'),
    ('provjer', 'utvrdiv', 'verific', 'verify', 'validation'),
    ('potvrd', 'certifikat', 'certificate'), ('kvalificir', 'qualified'),
    ('sukladn', 'conform', 'compliance'), ('ocjenjiv', 'assess', 'evaluat'),
    ('raspored', 'schedule'), ('troskov', 'cost', 'expense'),
    ('proracun', 'budzet', 'budget'), ('narudzb', 'order'), ('isporuk', 'delivery'),
    ('sastan', 'meeting'), ('projekt', 'project'), ('ponud', 'proposal', 'offer'),
    ('norma', 'norme', 'normi', 'normu', 'standard'),
    ('verzij', 'inacic', 'version', 'edition'),
    ('izmjen', 'promijen', 'preinak', 'amend', 'revision'),
    ('opoziv', 'revok', 'revocat'), ('potpis', 'signatur'),
    ('pecat', 'seal'), ('sigurnos', 'securit'), ('rizik', 'risk'),
    ('privatnos', 'privacy'), ('zastit', 'protect'), ('podat', 'data'),
    ('rokov', 'deadline'), ('ugovor', 'contract'), ('nabav', 'procurement'),
    ('revizij', 'revizor', 'audit'), ('akredit', 'accredit'),
)


def _fold(text):
    return ''.join(c for c in unicodedata.normalize('NFD', text.casefold().replace('đ', 'd'))
                   if not unicodedata.combining(c))


def concepts(query):
    words = _fold(query)
    return [group for group in _CONCEPTS
            if any(re.search(r'\b' + term, words) for term in group)]


def _matches(groups, text):
    # PDF extraction sometimes splits words, e.g. "go dišnje izv ješće".
    text = _fold(text)
    if re.search(r'\bv\d+\.\d+', text):
        text += ' version'
    text = re.sub(r'\s+', '', text)
    return {i for i, group in enumerate(groups) if any(t in text for t in group)}


def heading_hits(conn, groups, titles, where, params):
    """Find relevant sections even when their bilingual title was not in FTS."""
    if len(groups) < 2:
        return []
    candidates = []
    for doc_id, title in titles.items():
        matched = _matches(groups, title)
        if len(matched) >= 2:
            candidates.append((len(matched), doc_id, matched))
    result = []
    # Give a specific title concept more weight than ubiquitous terminology.
    weights = [1 + math.log((1 + len(candidates)) / (1 + sum(i in m for _, _, m in candidates)))
               for i in range(len(groups))]
    def weight(indices):
        return sum(weights[i] for i in indices) / sum(weights)

    for count, doc_id, matched in sorted(candidates, reverse=True)[:12]:
        passages = conn.execute('''SELECT c.id AS chunk_id,c.section_ref,c.content,
                d.id AS doc_id,d.family,d.title,d.version,d.status,0.0 AS rank
                FROM doc_chunks c JOIN documents d ON d.id=c.document_id
                WHERE d.id=?''' + where + ' ORDER BY c.seq LIMIT 40', [doc_id, *params])
        for position, row in enumerate(passages):
            head = _matches(groups, (row['section_ref'] or '') + ' ' + (row['content'] or '')[:450])
            if len(head) < 2:
                continue
            initial = _matches(groups, (row['content'] or '')[:110])
            score = weight(matched | head) + 0.5 * weight(initial) + 0.5 * weight(matched)
            # A fully matched title often continues past a long publication
            # number. Prefer its opening section to repeated page headers.
            if position == 0 and count == len(groups) and head == matched:
                score = 2.0
            result.append((score, row))
    return sorted(result, key=lambda x: -x[0])[:12]


def fuse(lexical, semantic, headings=(), *, exact=False):
    """Rank fusion with bounded contributions and a protected lexical leader."""
    scores, rows = {}, {}
    for rank, (_, row) in enumerate(lexical, 1):
        cid = row['chunk_id']
        scores[cid], rows[cid] = 1.0 / (6 + rank), row
    for rank, (_, row, _) in enumerate(semantic, 1):
        cid = row['chunk_id']
        scores[cid] = scores.get(cid, 0) + 0.8 / (6 + rank)
        rows[cid] = row
    for rank, (strength, row) in enumerate(headings, 1):
        cid = row['chunk_id']
        scores[cid] = scores.get(cid, 0) + 0.9 * strength / (6 + rank)
        rows[cid] = row
    if lexical:
        scores[lexical[0][1]['chunk_id']] += 0.035 if headings else 0.115
    if exact:
        # Explicit hybrid mode may supplement an identifier search but must
        # never displace a lexical identifier or quotation with a paraphrase.
        for rank, (_, row) in enumerate(lexical, 1):
            scores[row['chunk_id']] = 1.0 + 1.0 / (6 + rank)
    return sorted(((score, rows[cid]) for cid, score in scores.items()),
                  key=lambda pair: (-pair[0], pair[1]['chunk_id']))
