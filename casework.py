"""Evidence-based assignments and sweep checkpoints. Called inside the ledger transaction."""
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

FIELDS = {"action", "owner", "responsibility", "environment", "dependency", "source", "phase"}
RESPONSIBILITIES = {"self_explicit", "team", "inferred", "other", "unknown"}
TARGETS = {"inbox": ["default", "inbox"], "sent": ["default", "sent"]}
LANES = {"threads", "attachments", "index"}
COVERAGE = {"complete", "partial", "unknown"}
TOKEN = re.compile(r"presweep(?:dan|tjedan|am|pm)\d{8}", re.I)
LOOKUP_TOKEN = TOKEN
SWEEP_QUERIES = {"dnevni presweep", "tjedni backfill"}
SWEEP = ("Za potpuni dnevni/tjedni pregled koristi isključivo ciljeve iz targets. "
         "Broj mapa proizlazi iz popisa. Sender/domain služe ciljanoj pretrazi, izostavi ih za cijele mape. "
         "Za Morning/Evening koristi interval iz default_window. Za uvoz koristi cijele lokalne dane. "
         "Prati next_checkpoint do kraja i provjeri complete i partial_reasons. Primijeni references/presweep.md "
         "za nastavak, izvještaj po zaduženju i log_session(sweep_report=...).")


def ensure(conn):
    if conn.execute("""SELECT count(*) FROM sqlite_master WHERE type='table' AND
                     name IN ('case_metadata','sweep_runs','sweep_blockers','sweep_windows')""").fetchone()[0] == 4:
        return
    with conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS case_metadata(
                     memory_id INTEGER PRIMARY KEY REFERENCES memories(id), data TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS sweep_runs(
                     session_id INTEGER PRIMARY KEY REFERENCES sessions(id), token TEXT NOT NULL,
                     report TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS sweep_windows(
                     session_id INTEGER PRIMARY KEY REFERENCES sessions(id),
                     token TEXT NOT NULL, lower_utc TEXT NOT NULL, upper_utc TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS sweep_blockers(
                     code TEXT PRIMARY KEY, reason TEXT NOT NULL, retry_when TEXT NOT NULL,
                     session_id INTEGER NOT NULL REFERENCES sessions(id), resolution TEXT NOT NULL DEFAULT '')""")


def clean(value, field, limit=500):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{field} requires 1..{limit} characters")
    return value.strip()


def put_case(conn, mid, kind, info):
    if kind not in {"fact", "open_question"} or not isinstance(info, dict) or set(info) - FIELDS:
        raise ValueError("case_info requires a fact or open_question and supported keys")
    old = conn.execute("SELECT data FROM case_metadata WHERE memory_id=?", (mid,)).fetchone()
    data = {k: clean(v, k) for k, v in info.items()}
    if data:
        if not data.get("source") or data.get("responsibility", "unknown") not in RESPONSIBILITIES:
            raise ValueError("case_info needs a source and valid responsibility")
        if data.get("responsibility", "unknown") != "unknown" and not all(data.get(k) for k in ("owner","action")):
            raise ValueError("an assignment requires owner and action")
        conn.execute("INSERT OR REPLACE INTO case_metadata VALUES(?,?)", (mid, json.dumps(data, ensure_ascii=False)))
    else:
        conn.execute("DELETE FROM case_metadata WHERE memory_id=?", (mid,))
    return json.loads(old[0]) if old else {}, data


def annotate(conn, records):
    mapping = {}
    for item in records:
        mapping.setdefault(item["id"], []).append(item)
    ids = list(mapping)
    for start in range(0, len(ids), 400):
        batch = ids[start:start + 400]
        marks = ",".join("?" for _ in batch)
        for mid, raw in conn.execute(f"SELECT memory_id,data FROM case_metadata WHERE memory_id IN ({marks})", batch):
            for item in mapping[mid]:
                item["case_info"] = json.loads(raw)
    return records


def questions(conn, where, args, cutoff, limit, offset, snapshot, compact, render, annotate_topics):
    if offset < 0:
        raise ValueError("offset must be non-negative")
    conn.execute("BEGIN")
    # Keep only sort/filter keys in the fingerprint. Reading a record cannot invalidate a page.
    keys = [tuple(r) for r in conn.execute(f"""SELECT id,updated_at,work_status,due_at,review_at
                FROM memories WHERE {where}
                ORDER BY CASE WHEN review_at<>'' AND review_at<=? THEN 0 ELSE 1 END,
                CASE WHEN due_at<>'' AND due_at<=? THEN 0 ELSE 1 END,
                CASE WHEN due_at='' THEN 1 ELSE 0 END,due_at,created_at,id""", args+[cutoff,cutoff])]
    stamp = hashlib.sha256(json.dumps([where,args,keys]).encode()).hexdigest()
    if snapshot and stamp != snapshot:
        raise ValueError("question list changed; restart from offset 0")
    ids = [r[0] for r in keys[offset:offset+max(1,min(limit,200))]]
    items = []
    if ids:
        marks = ",".join("?" for _ in ids)
        indexed = {r["id"]:render(r) for r in conn.execute(f"SELECT * FROM memories WHERE id IN ({marks})", ids)}
        items = [indexed[i] for i in ids]
        annotate_topics(conn, items)
        annotate(conn, items)
        for mid, eid in conn.execute(f"SELECT memory_id,id FROM memory_evidence WHERE memory_id IN ({marks}) ORDER BY id", ids):
            indexed[mid].setdefault("evidence_ids", []).append(eid)
        for r in items:
            r.update(review_due=bool(r.get("review_at") and r["review_at"]<=cutoff),
                     deadline_due=bool(r.get("due_at") and r["due_at"]<=cutoff))
            if compact:
                for k in ("context","confidence","access_count","status","topic_method","kind","created_at"):
                    r.pop(k,None)
                if len(r["content"]) > 200:
                    r["content"] = r["content"][:199]+"…"
    end = offset + len(ids)
    return dict(questions=items, total=len(keys), returned=len(items), offset=offset,
                next_offset=end if end<len(keys) else None, snapshot=stamp, as_of=cutoff,
                note="Read memory_details before acting. A missing assignment or due date is unknown.")


def _next_start(conn, cutoff):
    """Only completed scheduled runs advance coverage. Persist even a failed first start."""
    row = conn.execute("""SELECT MAX(w.upper_utc)
        FROM sweep_windows w JOIN sweep_runs r ON r.session_id=w.session_id
        WHERE json_extract(r.report,'$.complete')=1""").fetchone()
    if row[0]:
        return datetime.fromisoformat(row[0])
    earliest = conn.execute("SELECT MIN(lower_utc) FROM sweep_windows").fetchone()[0]
    if earliest:
        return datetime.fromisoformat(earliest)

    # Seed from contiguous whole-day reports on first use or upgrade.
    cursor = None
    for (raw,) in conn.execute("""SELECT report FROM sweep_runs
            WHERE token LIKE 'presweepdan%' ORDER BY json_extract(report,'$.start')"""):
        report = json.loads(raw)
        if report.get("targets") != TARGETS:
            continue
        start = datetime.fromisoformat(report["start"]).astimezone(timezone.utc)
        stop = datetime.fromisoformat(report["end"]).astimezone(timezone.utc) + timedelta(seconds=1)
        if start >= cutoff:
            continue
        if cursor is None:
            cursor = start.replace(second=0, microsecond=0)
        if report["complete"] and start <= cursor and stop <= cutoff:
            cursor = max(cursor, stop.replace(second=0, microsecond=0))
    if cursor:
        return cursor
    yesterday = cutoff.astimezone().date() - timedelta(days=1)
    return datetime.combine(yesterday, datetime.min.time()).astimezone(timezone.utc)


def _scheduled_window(conn, sid, mode, instant, others):
    # Outlook DASL has minute precision. Both tasks use adjacent half-open intervals.
    row = conn.execute("SELECT token,lower_utc,upper_utc FROM sweep_windows WHERE session_id=?",
                       (sid,)).fetchone()
    if row:
        token, lower, upper = row
        start, stop = datetime.fromisoformat(lower), datetime.fromisoformat(upper)
        mode = "morning" if token.startswith("presweepam") else "evening"
    else:
        stop = instant.astimezone(timezone.utc).replace(second=0, microsecond=0)
        start = _next_start(conn, stop)
        if start >= stop:
            return dict(mode=mode, up_to_date=True, other_unclosed_sessions=others)
        prefix = "presweepam" if mode == "morning" else "presweeppm"
        token = prefix + (stop - timedelta(seconds=1)).astimezone().strftime("%Y%m%d")
        with conn:
            conn.execute("INSERT INTO sweep_windows VALUES(?,?,?,?)",
                         (sid,token,start.isoformat(),stop.isoformat()))
    return dict(mode=mode, token=token, up_to_date=False, date_timezone="interval",
                date_from=start.isoformat(), date_to=stop.isoformat(),
                start=start.isoformat(), end=(stop - timedelta(seconds=1)).isoformat(),
                other_unclosed_sessions=others,
                note="Use date_from inclusive and date_to exclusive for search_mail_folders. "
                     "Copy start and end verbatim into sweep_report. Only complete coverage advances both runs.")


def schedule_context(conn, sid, topic, instant):
    """Bind scheduled windows, preserving whole-day manual imports."""
    utc = datetime.fromisoformat(instant)
    local = utc.astimezone()
    today = local.date()
    weekly = "tjedn" in topic.casefold()
    if weekly:
        end = today - timedelta(days=today.weekday()+1)
        start = end - timedelta(days=6)
        markers = [start+timedelta(days=n) for n in (0,1,2,3,6)]
    else:
        end = today - timedelta(days=1)
        start = end
        markers = [end]
    others = [dict(row) for row in conn.execute("""
        SELECT s.id,s.started_at FROM sessions s JOIN topic_sweeps t ON t.session_id=s.id
        WHERE s.id<>? AND coalesce(s.ended_at,'')='' AND s.started_at>=? AND s.started_at<=?
        ORDER BY s.started_at DESC""",(sid,(utc-timedelta(days=1)).isoformat(timespec="seconds"),instant))]
    mode = {"morning presweep": "morning", "evening presweep": "evening"}.get(topic.strip().casefold())
    if mode:
        return _scheduled_window(conn, sid, mode, utc, others)
    procedure = "references/presweep.md"
    return dict(mode="weekly" if weekly else "daily", date_timezone="local",
                project_procedure="smart-memory/"+procedure,
                date_from=start.isoformat(),date_to=end.isoformat(),
                token=("presweeptjedan" if weekly else "presweepdan")+end.strftime("%Y%m%d"),
                check_daily=[d.strftime("presweepdan%Y%m%d") for d in markers],
                other_unclosed_sessions=others,
                note="Za redovni zadatak primijeni project_procedure iz aktivnog projekta. "
                     "Zadani zatvoreni dani. Sačuvaj ručni raspon i dopuni ranije rupe. "
                     "Prije poziva Outlooku provjeri preklapanje. Nezatvorena sesija je signal za provjeru.")


def find_sessions(conn, query, limit):
    q = query.strip().casefold()
    exact = LOOKUP_TOKEN.fullmatch(q)
    if not q:
        raise ValueError("query required")
    pattern = re.compile(r"(?<!\w)"+re.escape(q)+r"(?!\w)") if exact else None
    found = []
    for row in conn.execute("""SELECT s.id,s.started_at,s.ended_at,s.summary,r.report
                FROM sessions s LEFT JOIN sweep_runs r ON r.session_id=s.id
                WHERE s.ended_at IS NOT NULL AND s.ended_at<>'' AND s.summary<>''
                ORDER BY s.ended_at DESC,s.id DESC"""):
        content = row["summary"].casefold()
        if not (pattern.search(content) if exact else all(t in content for t in q.split())):
            continue
        item = dict(row)
        report = item.pop("report")
        if report:
            item["sweep_report"] = json.loads(report)
        found.append(item)
        if len(found) >= limit:
            break
    return dict(results=found,mode="exact_token" if exact else "recent_all_terms")


def sweep_state(conn):
    latest = {}
    for sid, token, report in conn.execute("""SELECT r.* FROM sweep_runs r JOIN sessions s
                    ON r.session_id=s.id ORDER BY s.ended_at DESC,r.session_id DESC"""):
        key = token[:-8]
        latest.setdefault(key,dict(session_id=sid,report=json.loads(report)))
        if len(latest)==4:
            break
    return dict(protocol=SWEEP, targets=TARGETS, latest=latest,
                blockers=[dict(r) for r in conn.execute("SELECT * FROM sweep_blockers WHERE resolution='' ORDER BY code")])


def save_sweep(conn, sid, summary, report):
    if not isinstance(report, dict) or set(report) - (LANES | {"token","start","end","folders","blockers","resolved","resume"}):
        raise ValueError("unknown sweep_report fields")
    token = clean(report.get("token"), "token", 32).lower()
    if not TOKEN.fullmatch(token) or not re.search(r"(?<!\w)"+token+r"(?!\w)", summary, re.I):
        raise ValueError("exact sweep token required in summary")
    start,end = [datetime.fromisoformat(clean(report.get(k),k,40)) for k in ("start","end")]
    if not start.tzinfo or not end.tzinfo or end <= start:
        raise ValueError("start/end need offsets and an increasing inclusive interval")
    window = conn.execute("SELECT token,lower_utc,upper_utc FROM sweep_windows WHERE session_id=?", (sid,)).fetchone()
    if window:
        if (token != window[0] or start != datetime.fromisoformat(window[1])
                or end + timedelta(seconds=1) != datetime.fromisoformat(window[2])):
            raise ValueError("use the exact token, start and end from this session's default_window")
    elif token.startswith(("presweepam", "presweeppm")):
        raise ValueError("scheduled token requires a Morning Presweep or Evening Presweep briefing")
    if not window and end.astimezone().strftime("%Y%m%d") != token[-8:]:
        raise ValueError("token must match last included local date")
    folders = report.get("folders")
    if not isinstance(folders,dict) or set(folders)!=set(TARGETS):
        raise ValueError("folders must match the configured targets")
    states = list(folders.values()) + [report.get(k) for k in LANES]
    if not all(isinstance(s,str) and s in COVERAGE for s in states):
        raise ValueError("use complete, partial or unknown per folder and lane")
    if "resume" in report or any(s!="complete" for s in states):
        clean(report.get("resume"), "resume", 1400)
    changed = set()
    for field in ("blockers","resolved"):
        values = report.get(field,[])
        if not isinstance(values,list):
            raise ValueError("expected list of blockers or resolutions")
        for item in values:
            if not isinstance(item,dict):
                raise ValueError("invalid blocker")
            code = clean(item.get("code"),"code",120).casefold()
            if code in changed:
                raise ValueError("repeated blocker code")
            changed.add(code)
            if field=="resolved":
                if set(item)!={"code","proof"}:
                    raise ValueError("resolution needs code and proof")
                n = conn.execute("UPDATE sweep_blockers SET resolution=?,session_id=? WHERE code=? AND resolution=''",
                                 (clean(item["proof"],"proof"),sid,code)).rowcount
                if not n:
                    raise ValueError("no open blocker with that code")
            else:
                if set(item)!={"code","reason","retry_when"}:
                    raise ValueError("blocker needs code, reason, retry_when")
                conn.execute("""INSERT INTO sweep_blockers VALUES(?,?,?,?,'')
                            ON CONFLICT(code) DO UPDATE SET reason=excluded.reason,retry_when=excluded.retry_when,
                            session_id=excluded.session_id,resolution=''""",
                            (code,clean(item["reason"],"reason"),clean(item["retry_when"],"retry_when"),sid))
    pending = conn.execute("SELECT count(*) FROM sweep_blockers WHERE resolution=''").fetchone()[0]
    record = dict(report,token=token,targets=TARGETS,pending_blockers=pending)
    record["complete"] = all(s=="complete" for s in states) and not pending
    conn.execute("INSERT INTO sweep_runs VALUES(?,?,?)",(sid,token,json.dumps(record,ensure_ascii=False)))
    return record
