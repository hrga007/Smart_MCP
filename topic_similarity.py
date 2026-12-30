"""Offline suggestions for memory. Similarity never moves a record."""
from __future__ import annotations

from collections import defaultdict, Counter
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from learning_upgrade import utcnow
import topic_engine as eng

def generation(c):
    return c.execute('SELECT revision FROM topic_generation WHERE id=1').fetchone()[0]

def local_model(c):
    # Reuse the already available document encoder. No download or external API.
    root=Path(__file__).resolve().parent
    db=Path(c.execute('PRAGMA database_list').fetchone()[2]).resolve()
    cache=(db.parent/'models').resolve()
    if not db.is_relative_to(root) or not cache.is_relative_to(root) or not cache.is_dir():
        return None,'local_model_missing'
    os.environ.setdefault('HF_HUB_OFFLINE','1')
    os.environ.setdefault('HF_HUB_DISABLE_TELEMETRY','1')
    import semantic_search
    model=semantic_search.encoder(cache,download=False)
    return model,semantic_search.MODEL+'@'+Path(model.model._model_dir).name+'-memory-v1'

def signature(text):
    return hashlib.sha256(text.encode()).hexdigest()

def members(c):
    return [dict(r) for r in c.execute("""SELECT m.id,m.content,m.status,m.kind,a.topic_id,a.method,
            t.title,t.project,t.route FROM memories m JOIN memory_topic_members a ON m.id=a.memory_id
            JOIN memory_topics t ON t.id=a.topic_id WHERE t.redirect IS NULL ORDER BY m.id""")]

def vectors(c,rows,query=None):
    """Reuse unchanged encodings. Compute outside write transactions."""
    try:
        model,revision=local_model(c)
        if model is None:return {},None,{},revision
        import numpy as np
        old={i:(s,v) for i,s,v in c.execute('SELECT * FROM topic_vectors')}
        updates={}
        available={}
        pending=[]
        for r in rows:
            mid=r['id']
            sig=signature(revision+'\n'+r['content'])
            if mid in old and old[mid][0]==sig and len(old[mid][1])==1024:
                available[mid]=np.frombuffer(old[mid][1],dtype=np.float32)
            else:
                pending.append((mid,sig,r['content']))
        def unit(v):
            a=np.asarray(v,dtype=np.float32)
            if a.shape!=(256,) or not np.isfinite(a).all():raise ValueError("Unexpected local vector")
            return a/max(float(np.linalg.norm(a)),1e-12)
        if pending:
            generated=model.passage_embed([p[2] for p in pending],batch_size=32)
            for (mid,sig,_),v in zip(pending,generated,strict=True):
                available[mid]=unit(v)
                updates[mid]=(sig,available[mid].tobytes())
        q=unit(next(iter(model.query_embed(query)))) if query else None
        return available,q,updates,revision
    except Exception as exc:
        # No record text or library traceback in the user-visible diagnostics.
        return {},None,{},'offline_fallback:'+type(exc).__name__

def overlap(a,b):
    return len(a&b)/max(1,len(a|b))

def suggest(c,query,project,kind,limit):
    if not query.strip() or len(query)>12000:raise ValueError('Provide a bounded subject query')
    project=project.lower().strip()
    rows=[r for r in members(c) if r['project']==project and eng.same_kind(r,kind)]
    match,method=eng.match(c,dict(project=project,content=query,kind=kind))
    vec,q,_,model=vectors(c,rows,query)
    qw=eng.words(query)
    ranked={}
    for r in rows:
        tid=r['topic_id']
        text=r['content']
        lexical=max(overlap(qw,eng.words(r['title'])),overlap(qw,eng.words(text)))
        semantic=max(0.0,float(q@vec[r['id']])) if q is not None else None
        strength=0.6*semantic+0.4*lexical if semantic is not None else lexical
        if lexical==0 and (semantic or 0)<0.48 and tid!=match:continue
        if eng.incompatible(query,r['title']+' '+text):continue
        score=round(strength,4)
        if tid not in ranked or score>ranked[tid]['score']:
            ranked[tid]=dict(topic_id=tid,title=r['title'],memory_id=r['id'],status=r['status'],
                score=score,semantic=round(semantic,4) if semantic is not None else None,
                lexical=round(lexical,4),identified=tid==match)
    result=sorted(ranked.values(),key=lambda x:(not x['identified'],-x['score'],x['topic_id']))
    return dict(candidates=result[:max(1,min(20,limit))],identifier_match=match,
                model=model,method=method or 'review',review_required=True)

def possible_pairs(rows,vec):
    """Bound the working set per project. Compare chunks of rows, not whole histories."""
    by_group=defaultdict(list)
    by_topic=defaultdict(list)
    for r in rows:
        by_topic[r['topic_id']].append(r)
        if r['status']=='active':
            by_group[(r['project'],r['route'].split('/')[0])].append(r)
    names={t:eng.norm(v[0]['title']) for t,v in by_topic.items()}
    stamps={t:signature(json.dumps([(r['id'],r['title'],r['status'],signature(r['content'])) for r in v]))
            for t,v in by_topic.items()}
    pairs={}
    for group in by_group.values():
        if len(group)<2:continue
        keys=[eng.anchors(r['content']) for r in group]
        terms=[eng.words(r['content']) for r in group]
        ids=[int(r['topic_id']) for r in group]
        if vec:
            import numpy as np
            matrix=np.stack([vec[r['id']] for r in group])
        for start in range(0,len(group),128):
            if vec:similarities=matrix[start:start+128]@matrix.T
            for i in range(start,min(start+128,len(group))):
                for j in range(i):
                    a,b=sorted((ids[i],ids[j]))
                    if a==b:continue
                    sim=float(similarities[i-start,j]) if vec else 0.
                    identical=names[a]==names[b]
                    key=keys[i]==keys[j] and len(keys[i])==1
                    if not (identical or key or sim>=0.76 or len(terms[i]&terms[j])>=6):continue
                    shared=overlap(terms[i],terms[j])
                    if not (identical or key or shared>=0.42 or (sim>=0.80 and shared>=0.11)):continue
                    if eng.incompatible(group[i]['title']+' '+group[i]['content'],group[j]['title']+' '+group[j]['content']):continue
                    basis='title' if identical else 'identifier' if key else 'semantic+terms' if vec else 'terms'
                    score=1.0 if identical or key else round(.6*sim+.4*shared if vec else shared,4)
                    # Preserve a missing pair after a rejection until the membership changes.
                    if (a,b) not in pairs or pairs[a,b][0]<score:
                        l,r=(i,j) if ids[i]==a else (j,i)
                        pairs[a,b]=(score,basis,signature(stamps[a]+stamps[b]),group[l]['id'],group[r]['id'])
    return pairs

def check(c,sid,force=False):
    revision=generation(c)
    last=c.execute('SELECT created_at,revision,metrics FROM topic_checks ORDER BY id DESC LIMIT 1').fetchone()
    if (not force and last and last[0][:10]==utcnow()[:10] and last[1]==revision
            and json.loads(last[2])['semantic_ready']):
        return {'reused':True,**json.loads(last[2])}
    rows=members(c)
    vec,_,pending,model=vectors(c,rows)
    pairs=possible_pairs(rows,vec)
    topics=Counter(r['topic_id'] for r in rows)
    decisions=c.execute("""SELECT count(*), coalesce(sum(d.topic_id<>m.topic_id),0) FROM topic_decisions d
        JOIN memory_topic_members m ON m.memory_id=d.memory_id
        WHERE d.method NOT IN ('explicit','replacement')""").fetchone()
    metrics=dict(topics=len(topics),members=len(rows),singletons=sum(n==1 for n in topics.values()),
         generic=len({r['topic_id'] for r in rows if r['title'].startswith('Zapis #')}),
         review_topics=len({r['topic_id'] for r in rows if r['route'].endswith('/other')}),
         semantic_ready=bool(vec),model=model,vectors=len(vec),updated=len(pending),
         auto_assignments=decisions[0],subsequently_moved=decisions[1],
         assignment_methods=dict(Counter(r['method'] for r in rows)))
    with c:
        c.execute('BEGIN IMMEDIATE')
        if generation(c)!=revision:raise ValueError('Topics changed, retry maintenance')
        c.executemany("INSERT OR REPLACE INTO topic_vectors VALUES(?,?,?)",
                      [(i,s,b) for i,(s,b) in pending.items()])
        c.execute("DELETE FROM topic_candidates")
        rejected={(a,b):s for a,b,s in c.execute('SELECT left_id,right_id,signature FROM topic_exclusions')}
        active=[(a,b,*v) for (a,b),v in pairs.items() if rejected.get((a,b))!=v[2]]
        c.executemany('INSERT INTO topic_candidates VALUES(?,?,?,?,?,?,?)',active)
        metrics.update(candidates=len(active),dismissed=len(pairs)-len(active))
        c.execute('INSERT INTO topic_checks(created_at,session_id,revision,metrics) VALUES(?,?,?,?)',
                  (utcnow(),sid,revision,json.dumps(metrics)))
    return metrics

def scheduled(c,sid):
    try:
        return check(c,sid)
    except Exception as exc:
        c.rollback()
        return dict(error=type(exc).__name__,retry='maintain_memory_topics')

def reject(c,items,sid):
    if not 1<=len(items)<=100:raise ValueError('Select 1..100 reviewed pairs')
    with c:
        c.execute("BEGIN IMMEDIATE")
        if stale(c):raise ValueError('Refresh topic candidates first')
        for item in items:
            a,b=sorted(item['pair'])
            reason=item['reason'].strip()
            if not reason:raise ValueError('Explain the separate subjects')
            x=c.execute('SELECT signature FROM topic_candidates WHERE left_id=? AND right_id=?',(a,b)).fetchone()
            if not x:raise ValueError('Refresh topic candidates first')
            c.execute("INSERT OR REPLACE INTO topic_exclusions VALUES(?,?,?,?,?,?)",(a,b,x[0],reason,utcnow(),sid))
            c.execute("DELETE FROM topic_candidates WHERE left_id=? AND right_id=?",(a,b))
        c.execute("UPDATE topic_generation SET revision=revision+1 WHERE id=1")

def stale(c):
    row=c.execute('SELECT revision FROM topic_checks ORDER BY id DESC LIMIT 1').fetchone()
    return not row or row[0]!=generation(c)

def review(c,limit=20,offset=0,change_offset=0,subject_offset=0):
    limit,offset=max(1,min(100,limit)),max(0,offset)
    checks=[dict(checked_at=r[0],**json.loads(r[1])) for r in c.execute(
        'SELECT created_at,metrics FROM topic_checks ORDER BY id DESC LIMIT 7')]
    pairs=[dict(r) for r in c.execute("""SELECT v.left_id,v.right_id,l.title left_title,r.title right_title,
        l.project,v.basis,v.score,v.left_memory,v.right_memory FROM topic_candidates v JOIN memory_topics l ON l.id=v.left_id
        JOIN memory_topics r ON r.id=v.right_id WHERE l.redirect IS NULL AND r.redirect IS NULL
        ORDER BY score DESC,left_id,right_id LIMIT ? OFFSET ?""",(limit+1,offset))]
    change_offset=max(0,change_offset)
    subject_offset=max(0,subject_offset)
    pending=[dict(r) for r in c.execute("""SELECT t.id AS topic_id,t.project,t.title,
        max(m.id) AS latest_id,count(*) AS records FROM memory_topics t
        JOIN memory_topic_members a ON a.topic_id=t.id JOIN memories m ON m.id=a.memory_id
        WHERE t.redirect IS NULL AND t.route IN ('knowledge/other','rules/other')
        GROUP BY t.id ORDER BY max(m.id) DESC LIMIT ? OFFSET ?""",(limit+1,subject_offset))]
    log=[dict(r) for r in c.execute("""SELECT o.id,o.action,o.session_id,o.created_at,o.reason,o.undone_by,
                      b.batch_id,b.target_id FROM topic_operations o
                      LEFT JOIN topic_batches b ON b.operation_id=o.id
                      ORDER BY o.id DESC LIMIT 11 OFFSET ?""",(change_offset,))]
    return dict(state_hash=eng.digest(eng.fingerprint(c)),stale=stale(c),checks=checks,
                provisional=pending[:limit],next_subject_offset=subject_offset+limit if len(pending)>limit else None,
                changes=log[:10],next_change_offset=change_offset+10 if len(log)>10 else None,
                candidates=pairs[:limit],next_offset=offset+limit if len(pairs)>limit else None)
