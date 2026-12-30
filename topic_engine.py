"""Subject identity, conservative routing, and reversible editorial decisions."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3

from learning_upgrade import utcnow
from topic_rules import fold

SCHEMA = """
CREATE TABLE IF NOT EXISTS topic_aliases(
    topic_id INTEGER NOT NULL REFERENCES memory_topics(id), phrase TEXT NOT NULL,
    PRIMARY KEY(topic_id,phrase));
CREATE TABLE IF NOT EXISTS topic_operations(
    id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, session_id INTEGER,
    action TEXT NOT NULL, reason TEXT NOT NULL, before_json TEXT NOT NULL,
    after_json TEXT NOT NULL, undone_by INTEGER REFERENCES topic_operations(id));
CREATE TABLE IF NOT EXISTS topic_batches(
    batch_id INTEGER NOT NULL, operation_id INTEGER PRIMARY KEY REFERENCES topic_operations(id),
    target_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS topic_decisions(
    memory_id INTEGER PRIMARY KEY REFERENCES memories(id), topic_id INTEGER NOT NULL,
    method TEXT NOT NULL, recorded_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS topic_vectors(
    memory_id INTEGER PRIMARY KEY REFERENCES memories(id), signature TEXT NOT NULL,
    embedding BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS topic_candidates(
    left_id INTEGER NOT NULL, right_id INTEGER NOT NULL, score REAL NOT NULL,
    basis TEXT NOT NULL, signature TEXT NOT NULL, left_memory INTEGER NOT NULL,
    right_memory INTEGER NOT NULL, PRIMARY KEY(left_id,right_id));
CREATE TABLE IF NOT EXISTS topic_exclusions(
    left_id INTEGER NOT NULL, right_id INTEGER NOT NULL, signature TEXT NOT NULL,
    reason TEXT NOT NULL, created_at TEXT NOT NULL, session_id INTEGER,
    PRIMARY KEY(left_id,right_id));
CREATE TABLE IF NOT EXISTS topic_checks(
    id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, session_id INTEGER,
    revision INTEGER NOT NULL, metrics TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS topic_sweeps(session_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS topic_generation(id INTEGER PRIMARY KEY, revision INTEGER NOT NULL);
INSERT OR IGNORE INTO topic_generation VALUES(1,1);
CREATE TRIGGER IF NOT EXISTS topics_changed AFTER UPDATE OF topic_id ON memory_topic_members
BEGIN UPDATE topic_generation SET revision=revision+1 WHERE id=1; END;
CREATE TRIGGER IF NOT EXISTS topics_added AFTER INSERT ON memory_topic_members
BEGIN UPDATE topic_generation SET revision=revision+1 WHERE id=1; END;
CREATE TRIGGER IF NOT EXISTS topics_text AFTER UPDATE OF content,kind,project,status ON memories
BEGIN UPDATE topic_generation SET revision=revision+1 WHERE id=1; END;
CREATE TRIGGER IF NOT EXISTS topics_redirect AFTER UPDATE OF redirect,title ON memory_topics
BEGIN UPDATE topic_generation SET revision=revision+1 WHERE id=1; END;
"""

# A compact label cannot become a second copy of correspondence or a credential.
_SECRET = re.compile(r"@|://|[\w+/=-]{30,}|\d{9,}|\b(?:token|secret|lozink\w*|password|pin|client[_ -]?id|api[_ -]?key)\b",re.I)
def norm(value):
    return " ".join(re.findall(r"[a-z0-9]+",fold(value)))

def checked_label(value,limit=120):
    label=" ".join(value.split())
    if not norm(label) or len(label)>limit or _SECRET.search(label) or re.match(r"zapis\s*#\s*\d+",label,re.I):
        raise ValueError("Provide a short descriptive label without credentials or contact details")
    return label

def family(kind):
    return "rules/" if kind in {"rule","procedure","correction","preference"} else "knowledge/"

def same_kind(topic,kind):
    return topic['route'].startswith(family(kind))

def clean_alias(value):
    alias=norm(checked_label(value,80))
    words=alias.split()
    if not anchors(alias) and (len(''.join(words))<6 or len(words)<2 and not any(c.isdigit() for c in alias)
            or not any(c.isalpha() for c in alias)):
        raise ValueError("Alias must be specific, e.g. a multiword subject or reference with digits")
    return alias

def words(value):
    return set(re.findall(r'[a-z0-9]{3,}',fold(value))) - {
        'kako','prema','dana','koji','koja','koje','tako','kao','ima','ili','mail','nije',
        'samo','taj','kada','zbog','kod','radi','jos','ako','pod','prije','kroz','dio','biti',
        'izmedu','dok','moze','nakon','bilo','sve','ali','treba','sada','ima','dostavio'}

def short_title(head):
    # Filter unsafe fields before selecting a short extract. Keep numbers in
    # references but suppress addresses and long IDs.
    prefix='Pravila · ' if family(head['kind'])=='rules/' else ''
    body=re.sub(r'(?i)\S*(?:@|://)\S*|\b(?:\d{1,3}\.){3}\d{1,3}\b|\+?\d[\d ()-]{7,}\d',' ',head['content'])
    body=re.sub(r'(?i)\b(?:token|secret|lozink\w*|password|pin|client[_ -]?id|api[_ -]?key)\b.*',' ',body,flags=re.S)
    body=re.sub(r'[\w+/=-]{25,}|\b[A-Fa-f0-9]{12,}\b',' ',body)
    body=re.sub(r'(?i)^\s*(?:\[?provjeriti\]?|nova tema|ispravak|napomena)\s*[:–-]?\s*','',body)
    tokens=re.findall(r'[\w]+(?:[/-][\w]+)*',body)
    parts=[]
    for token in tokens[:35]:
        if not parts and (len(token)<3 or token.isdecimal()): continue
        if _SECRET.search(token): continue
        if len(" ".join(parts+[token]))>74 or len(parts)>=10: break
        parts.append(token)
    while parts and norm(parts[-1]) in {'za','na','u','s','iz','o','i','ili','je','su','od','prema'}:parts.pop()
    title=" ".join(parts)
    if not title or not norm(title) or _SECRET.search(title):
        title={'open_question':'Otvoreno pitanje','legal_source':'Pravni izvor','rule':'Postupak'}.get(head['kind'],'Predmet za pregled')
    return prefix+title[:1].upper()+title[1:]

def anchors(text):
    """High precision case references, never personal names or mail addresses."""
    q=' '+norm(text)+' '
    found=set()
    for kind, number in re.findall(r"\b(ticket|order|invoice|case|predmet|narudzba|racun|projekt|project|cr|rn) +(\d{2,9})\b", q):
        found.add(f"{kind} {number}")
    return found

def environment(value):
    q=' '+norm(value)+' '
    return {k for k,p in [('test',r' (test |testn|tst )'),('prod',r' (prod |produkcij|production )'),('pilot',r' pilot')]
            if re.search(p,q)}

def incompatible(a,b):
    e,f=environment(a),environment(b)
    if e and f and e!=f:return True
    x,y=anchors(a),anchors(b)
    return bool(x and y and x!=y)

def match(conn,head):
    """Only strong, unique identifiers can route. Similarity is a review signal."""
    project=head['project'] or ''
    body=head['content']
    q=' '+norm(body)+' '
    keys=anchors(body)
    named=set()
    if len(keys) > 1 or len(environment(body)) > 1:
        return None,'ambiguous'
    for tid,alias,title in conn.execute("""SELECT a.topic_id,a.phrase,t.title
            FROM topic_aliases a JOIN memory_topics t ON t.id=a.topic_id
            WHERE t.project=? AND t.redirect IS NULL AND t.route GLOB ?""",
            (project,family(head['kind'])+'*')):
        if alias in keys or (' '+alias+' ') in q:
            if incompatible(body,title):return None,'ambiguous'
            named.add(tid)
    if len(named)==1:return named.pop(),'alias'
    if named:return None,'ambiguous'
    if keys:
        # A known identifier with no local match must not fall through to a
        # broad subject guessing another environment or work package.
        for tid,title in conn.execute("""SELECT id,title FROM memory_topics WHERE project=?
                AND redirect IS NULL AND route GLOB ?""",(project,family(head['kind'])+'*')):
            if keys==anchors(title) and not incompatible(body,title):named.add(tid)
        if len(named)==1:return named.pop(),'identifier'
        if len(named)>1:return None,'ambiguous'
    return None,''

def add_aliases(conn,tid,aliases):
    prepared={clean_alias(a) for a in aliases}
    if len(prepared)>30:raise ValueError("Too many aliases")
    added=conn.executemany("INSERT OR IGNORE INTO topic_aliases VALUES(?,?)",[(tid,a) for a in sorted(prepared)])
    if added.rowcount>0:conn.execute("UPDATE topic_generation SET revision=revision+1 WHERE id=1")

def record_decision(conn,mid,target,method):
    conn.execute("INSERT OR IGNORE INTO topic_decisions VALUES(?,?,?,?)",(mid,target,method,utcnow()))

def fingerprint(conn):
    """No memory text in the journal. Limit a delta to changed subjects."""
    state={str(i):[p,t,r,d,[],[]] for i,p,t,r,d in conn.execute(
        'SELECT id,project,title,route,redirect FROM memory_topics')}
    for mid,tid,method in conn.execute("SELECT * FROM memory_topic_members ORDER BY memory_id"):
        state[str(tid)][4].append([mid,method])
    for tid,phrase in conn.execute("SELECT * FROM topic_aliases ORDER BY topic_id,phrase"):
        state[str(tid)][5].append(phrase)
    return state

def digest(state):
    return hashlib.sha256(json.dumps(state,ensure_ascii=False,sort_keys=True).encode()).hexdigest()

def journal(conn,before,action,reason,sid,after=None):
    if after is None:after=fingerprint(conn)
    diff={k for k in after if after.get(k)!=before.get(k)}
    if not diff:return None
    def saved(d):return json.dumps({k:d.get(k) for k in sorted(diff)},ensure_ascii=False)
    return conn.execute("""INSERT INTO topic_operations(created_at,session_id,action,reason,before_json,after_json)
        VALUES(?,?,?,?,?,?)""",(utcnow(),sid,action,reason,saved(before),saved(after))).lastrowid

def learn(conn,tids,records,aliases):
    """Remember reviewed keys. A rival binding disables implicit selection."""
    if len(tids)!=1:raise ValueError('Expected one destination')
    target=next(iter(tids))
    approved=set(aliases or [])
    for mid in records:
        text=conn.execute('SELECT content FROM memories WHERE id=?',(mid,)).fetchone()[0]
        keys=anchors(text)
        if len(keys)==1: approved.update(keys)
    add_aliases(conn,target,approved)

def organize(conn,items,reason,sid,expected):
    """Atomic rename/merge, preserving each surviving ID and complete chains."""
    import memory_topics as mt
    if not reason.strip() or not 1<=len(items)<=300:raise ValueError("Provide 1..300 changes and reason")
    before=fingerprint(conn)
    if expected!=digest(before):raise ValueError('Topic state changed. Refresh review_memory_topics first.')
    sources=set()
    targets=set()
    touched=set()
    changes=[]
    step=before
    for item in items:
        if not isinstance(item,dict) or set(item)-{'topic_id','title','merge_ids','memory_ids','aliases'}:
            raise ValueError('Unknown change fields')
        target=int(item['topic_id'])
        dst=mt._resolve(conn,target)
        if dst['id']!=target or target in sources or target in targets:raise ValueError("Target must be a distinct current topic")
        targets.add(target)
        title=checked_label(item.get('title',dst['title']))
        group=dst['route'].split('/')[0]+'/'
        for other in conn.execute('SELECT id,title FROM memory_topics WHERE project=? AND redirect IS NULL',(dst['project'],)):
            if other[0]!=target and norm(other[1])==norm(title) and title!=dst['title']:
                raise ValueError(f'Title already exists: {other[0]}')
        if title!=dst['title']:
            # Keep the canonical rule route for system-defined subjects.
            route=dst['route']
            if route.endswith('/other') or '/manual/' in route:route=group+'manual/'+fold(title)
            conn.execute('UPDATE memory_topics SET title=?,route=? WHERE id=?',(title,route,target))
        aliases=list(item.get('aliases',[]))
        selected=list(item.get('memory_ids',[]))
        for src in item.get('merge_ids',[]):
            if src in sources or src in targets: raise ValueError('Conflicting merge sets')
            old=mt._resolve(conn,src)
            if old['id']!=src or old['project']!=dst['project'] or not old['route'].startswith(group):
                raise ValueError('Merge requires same project and family')
            sources.add(src)
            selected.extend(row[0] for row in before[str(src)][4])
            aliases.extend(before[str(src)][5])
        if selected:
            moved=mt.assign(conn,selected,target,'',reason,sid)
            if touched.intersection(moved['memory_ids']):raise ValueError('Repeated assignment')
            touched.update(moved['memory_ids'])
        add_aliases(conn,target,aliases)
        updated=fingerprint(conn)
        op=journal(conn,step,'organize',reason,sid,updated)
        if op:
            changes.append(op)
            conn.execute('INSERT INTO topic_batches VALUES(?,?,?)',(changes[0],op,target))
        step=updated
    for src in sources:
        if mt._resolve(conn,src)['id']==src:raise ValueError('Incomplete merge')
    mt.validate(conn)
    return dict(operation_id=changes[0] if changes else None,operations=len(changes),
                affected_targets=len(targets),merged=len(sources),
                moved=len(touched),summary=mt.stats(conn))

def undo(conn,operation_id,reason,sid,whole_batch=False):
    """Optimistic undo never overwrites later work on an affected subject."""
    if whole_batch:
        ids=[r[0] for r in conn.execute(
            'SELECT operation_id FROM topic_batches WHERE batch_id=? ORDER BY operation_id DESC',(operation_id,))]
        if not ids:raise ValueError("Provide the original batch ID")
        for i in ids:
            result=undo(conn,i,reason,sid)
        result['operations']=len(ids)
        return result
    import memory_topics as mt
    row=conn.execute('SELECT * FROM topic_operations WHERE id=?',(operation_id,)).fetchone()
    if not reason.strip() or not row or row['undone_by'] or row['action']=='undo':
        raise ValueError('Select a reversible operation and provide a reason')
    old,new=json.loads(row['before_json']),json.loads(row['after_json'])
    current=fingerprint(conn)
    if any(current.get(k)!=v for k,v in new.items()):raise ValueError("Affected topic changed since this operation")
    original={m[0]:int(k) for k,v in old.items() if v for m in v[4]}
    if any(v is None and not new[k][4] for k,v in old.items()):
        raise ValueError('New topic has no restorable member')
    for k,v in new.items():
        tid=int(k)
        conn.execute('DELETE FROM topic_aliases WHERE topic_id=?',(tid,))
        if old[k] is None:
            # Empty newly created manual subjects become redirects, never
            # recycle an ID or erase a previous reference.
            conn.execute('UPDATE memory_topics SET redirect=? WHERE id=?',(original[v[4][0][0]],tid))
        for mid,method in v[4]:
            if original[mid]!=tid:
                conn.execute("""INSERT INTO memory_topic_changes(memory_id,old_topic,new_topic,reason,created_at,session_id)
                    VALUES(?,?,?,?,?,?)""",(mid,tid,original[mid],reason,utcnow(),sid))
    for k,v in old.items():
        if not v:continue
        tid=int(k)
        conn.execute('UPDATE memory_topics SET project=?,title=?,route=?,redirect=? WHERE id=?',(*v[:4],tid))
        conn.executemany("UPDATE memory_topic_members SET topic_id=?,method=? WHERE memory_id=?",
                         [(tid,method,mid) for mid,method in v[4]])
        add_aliases(conn,tid,v[5])
    mt.validate(conn)
    restored=fingerprint(conn)
    if any(v and restored[k]!=v for k,v in old.items()):raise ValueError('Incomplete restore')
    op=journal(conn,current,'undo',reason,sid)
    conn.execute('UPDATE topic_operations SET undone_by=? WHERE id=?',(op,operation_id))
    return dict(operation_id=op,reversed=operation_id,summary=mt.stats(conn))
