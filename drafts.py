"""
Nacrti (Skice) — JEDINI modul s pravom pisanja prema Outlooku.

STROGA GRANICA: "AI pise nacrt, covjek salje."
  - Stvaranje nacrta i nadopuna privitaka dopušteni su samo u mapi Skice.
    Za naknadni upis potrebni su identitet spremnika i privatna oznaka nacrta.
    Korisnik sam pregledava i šalje poruku iz Outlooka.

Nacrt dobiva prefiks u naslovu (npr. "[AI nacrt] ") da je odmah vidljivo da ga
je pripremio AI — korisnik ga pregleda, po potrebi uredi, makne prefiks i
posalje RUCNO iz Outlooka.

FEEDBACK-PETLJA (Opikov "feedback scores" koncept, lokalno bez LLM-a):
Svaki kreirani nacrt zapise se u ZASEBNU SQLite bazu ll-data/drafts.db
(loop.db learning-loopa se NE dira). Alat `check_outcomes` kasnije za svaki
nacrt utvrdi ishod:
  - pending         nacrt jos stoji u Skicama
  - sent_unchanged  potvrdeno slanje, normalizirani autorski tekst nije promijenjen
  - sent_edited     potvrdeno slanje, autorski tekst promijenjen (trazi pregled)
  - deleted         nacrt je pouzdano prepoznat u Izbrisanim stavkama
  - unknown/retry_error/ambiguous: ishod nije pouzdano utvrden
Samo potvrdeni ishodi v2 ulaze u mjeru neizmijenjenosti nacrta. Razlika
teksta sama po sebi ne dokazuje promjenu stila niti cinjenicnu ispravku.

COM: reuse postojece namjenske COM niti iz outlook_client (_get_worker) — sve
COM operacije izvrsavaju se u toj jednoj STA niti, kao i ostatak servera.
"""

from __future__ import annotations

from contextlib import closing
import difflib
import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import outlook_client
from draft_files import StagedFiles
from mail_identity import find_item

_HERE = Path(__file__).resolve().parent
DEFAULT_DB = _HERE / "ll-data" / "drafts.db"
DEFAULT_MARKER = "[AI nacrt] "

# Legacy exported constant; v2 detects every authored-text edit, even above 95%.
SENT_UNCHANGED_THRESHOLD = 0.95

OL_MAIL_ITEM = 0          # olMailItem (CreateItem)
OL_FOLDER_SENT = 5        # olFolderSentMail (GetDefaultFolder)
OL_FOLDER_DELETED = 3     # olFolderDeletedItems
OL_FOLDER_DRAFTS = 16     # olFolderDrafts
MATCHING_VERSION = 2
TRACKING_PROPERTY = "CodexDraftId"


# ---------------------------------------------------------------------------
# SQLite (zasebna baza; loop.db se NE dira)
# ---------------------------------------------------------------------------
_db_lock = threading.Lock()


def _db(path: Optional[str] = None) -> sqlite3.Connection:
    p = Path(path) if path else DEFAULT_DB
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_ts TEXT NOT NULL,
            kind TEXT NOT NULL,               -- 'reply' | 'new'
            orig_entry_id TEXT,               -- poruka na koju se odgovara (reply)
            draft_entry_id TEXT NOT NULL,     -- EntryID spremljenog nacrta
            store_id TEXT,                    -- StoreID nacrta (za pouzdan dohvat)
            to_addr TEXT,
            subject TEXT,                     -- naslov BEZ markera
            body TEXT,                        -- tekst nacrta (za usporedbu ishoda)
            status TEXT NOT NULL DEFAULT 'pending',
            similarity REAL,
            outcome_ts TEXT
        )"""
    )
    # Aditivna migracija (postojeci podaci netaknuti): diff nacrt->poslano.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(drafts)")}
    for col in ("sent_body TEXT", "style_diff TEXT", "tracking_id TEXT DEFAULT ''",
                "conversation_id TEXT DEFAULT ''", "recipients_json TEXT DEFAULT ''",
                "marker TEXT DEFAULT ''", "matching_version INTEGER DEFAULT 0",
                "outcome_provenance TEXT DEFAULT ''", "outcome_evidence TEXT DEFAULT ''",
                "change_kind TEXT DEFAULT ''", "review_state TEXT DEFAULT ''",
                "checked_ts TEXT", "error_detail TEXT DEFAULT ''",
                "review_note TEXT DEFAULT ''", "review_memory_ids TEXT DEFAULT '[]'",
                "reviewed_at TEXT", "review_provenance TEXT DEFAULT ''"):
        if col.split()[0] not in columns:
            conn.execute(f"ALTER TABLE drafts ADD COLUMN {col}")
    conn.execute("""CREATE TABLE IF NOT EXISTS draft_requests (
        request_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, tracking_id TEXT UNIQUE NOT NULL,
        created_ts TEXT NOT NULL, draft_id INTEGER REFERENCES drafts(id))""")
    conn.commit()
    return conn


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Pomocno
# ---------------------------------------------------------------------------
def _normalize(text: str) -> str:
    """Normaliziraj tekst za usporedbu (razmaci, CRLF)."""
    return re.sub(r"\s+", " ", text or "").strip().lower()


def _similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, _normalize(a), _normalize(b), autojunk=False).ratio()


def _authored_text(text: str) -> str:
    """Remove recognized quotation boundaries and explicit signature blocks.

    Generic greetings/name lines are deliberately preserved: they may be authored
    content. Unsupported signatures remain visible for review, not silently lost.
    """
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").splitlines()
    kept: list[str] = []
    for index, line in enumerate(lines):
        value = line.strip()
        if (re.match(r"^-{2,}\s*(?:original message|izvorna poruka|forwarded message).*?-{2,}$", value, re.I)
                or re.match(r"^On .+wrote:$", value, re.I)
                or re.match(r"^Dana .+(?:napisao|napisala|piše).*[.:]$", value, re.I)
                or value in ("--", "-- ")
                or re.match(r"^(?:Sent from my (?:iPhone|iPad|Android)|Get Outlook for (?:iOS|Android)|Poslano s (?:mojeg|mog))\b", value, re.I)):
            break
        # Outlook's plain-text header must be a recognizable multi-field block.
        if re.match(r"^(From|Šalje|Od):\s*", value, re.I):
            following = "\n".join(lines[index:index + 8])
            fields = sum(bool(re.search(pattern, following, re.I | re.M)) for pattern in (
                r"^(Sent|Poslano):", r"^(To|Prima|Za):", r"^(Subject|Predmet):"))
            if fields >= 2:
                break
        if value.startswith(">"):
            continue
        kept.append(line.rstrip())
    return "\n".join(kept).strip()


def _compare_authored(draft_body: str, sent_body: str) -> dict:
    before, after = _authored_text(draft_body), _authored_text(sent_body)
    before_key, after_key = (re.sub(r"\s+", " ", value).strip() for value in (before, after))
    similarity = round(difflib.SequenceMatcher(None, before_key, after_key, autojunk=False).ratio(), 3)
    unchanged = before_key == after_key
    return {"status": "sent_unchanged" if unchanged else "sent_edited",
            "similarity": similarity, "sent_body": after[:20000],
            "style_diff": None if unchanged else _style_diff(before, after),
            "change_kind": "none" if unchanged else "authored_text_changed",
            "review_state": "not_required" if unchanged else "unreviewed",
            "comparison_version": "authored-text-v2"}


def _strip_re(subject: str) -> str:
    """Skini RE:/FW:/Odg: prefikse radi usporedbe naslova."""
    s = subject or ""
    while True:
        new = re.sub(r"^\s*(re|fw|fwd|odg|odgovor)\s*:\s*", "", s, flags=re.IGNORECASE)
        if new == s:
            return s.strip()
        s = new


# ---------------------------------------------------------------------------
# COM poslovi (izvrsavaju se U COM niti, primaju `ns`)
# ---------------------------------------------------------------------------
def _quote_original(item: Any) -> str:
    """Citat originala ispod odgovora (klasicni Outlook stil, plain text)."""
    try:
        sender = str(getattr(item, "SenderName", "") or "")
        sent = getattr(item, "SentOn", None) or getattr(item, "ReceivedTime", None)
        sent_s = str(sent) if sent is not None else ""
        to = str(getattr(item, "To", "") or "")
        subj = str(getattr(item, "Subject", "") or "")
        body = str(getattr(item, "Body", "") or "")
    except Exception:
        return ""
    header = (
        "\r\n\r\n-----Izvorna poruka-----\r\n"
        f"Šalje: {sender}\r\nPoslano: {sent_s}\r\nPrima: {to}\r\nPredmet: {subj}\r\n\r\n"
    )
    return header + body


def _recipient_identity(item: Any) -> dict:
    """Canonical SMTP recipients by role; empty means insufficient evidence."""
    result: dict[str, list[str]] = {"to": [], "cc": [], "bcc": []}
    try:
        for recipient in item.Recipients:
            address = str(getattr(recipient, "Address", "") or "").strip().lower()
            if "@" not in address:
                try:
                    address = str(recipient.AddressEntry.GetExchangeUser().PrimarySmtpAddress or "").lower()
                except Exception:
                    return {}
            if not re.fullmatch(r"[^\s@;<>]+@[^\s@;<>]+", address):
                return {}
            role = {1: "to", 2: "cc", 3: "bcc"}.get(int(recipient.Type))
            if not role:
                return {}
            result[role].append(address)
        if any(result.values()):
            return {k: sorted(set(v)) for k, v in result.items()}
    except Exception:
        pass
    # Display names alone cannot establish matching recipients.
    for key, attr in (("to", "To"), ("cc", "CC"), ("bcc", "BCC")):
        value = str(getattr(item, attr, "") or "")
        for part in filter(None, re.split(r"[;,]", value)):
            addresses = re.findall(r"[\w.!#$%&'*+/=?^`{|}~-]+@[\w.-]+", part)
            if len(addresses) != 1:
                return {}
            result[key].append(addresses[0].lower())
    return {k: sorted(set(v)) for k, v in result.items()} if any(result.values()) else {}


def _tracking_id(item: Any) -> str:
    try:
        prop = item.UserProperties.Find(TRACKING_PROPERTY)
        return str(prop.Value or "") if prop else ""
    except Exception:
        return ""


def _creation_metadata(draft: Any, tracking_id: str, marker: str) -> dict:
    try:
        conversation_id = str(getattr(draft, "ConversationID", "") or "")
    except Exception:
        conversation_id = ""
    try:
        recipients = _recipient_identity(draft)
    except Exception:
        recipients = {}  # Optional metadata failure must not lose a saved draft.
    return {"tracking_id": tracking_id,
            "conversation_id": conversation_id,
            "recipients_json": json.dumps(recipients, sort_keys=True),
            "marker": marker, "matching_version": MATCHING_VERSION}


def _compose(ns, spec, marker, tracking_id):
    if spec["kind"] == "reply":
        original = find_item(ns, spec["entry_id"], spec.get("store_id"))
        item = original.ReplyAll() if spec["reply_all"] else original.Reply()
        subject = str(item.Subject or "")
        if marker and not subject.startswith(marker):
            item.Subject = marker + subject
        item.Body = spec["body"] + (_quote_original(original) if spec["include_original"] else "")
    else:
        item = ns.Application.CreateItem(OL_MAIL_ITEM)
        item.To = spec["to"]
        if spec["cc"]:
            item.CC = spec["cc"]
        item.Subject = marker + spec["subject"]
        item.Body = spec["body"]
    item.UserProperties.Add(TRACKING_PROPERTY, 1, False).Value = tracking_id
    return item


def _store_id_of(item: Any) -> str:
    try:
        return str(item.Parent.StoreID or "")
    except Exception:
        return ""


def _missing_item_error(exc: Exception) -> bool:
    # COM HRESULT MAPI_E_NOT_FOUND; other COM failures must remain retryable.
    return "-2147221233" in repr(exc.args) or "0x8004010f" in str(exc).lower() or "MAPI_E_NOT_FOUND" in str(exc)


def _folder_for_store(ns: Any, folder_id: int, store_id: str) -> Any:
    if store_id:
        folder = ns.GetStoreFromID(store_id).GetDefaultFolder(folder_id)
        if str(folder.StoreID or "") != store_id:
            raise ValueError("Folder store identity mismatch")
        return folder
    return ns.GetDefaultFolder(folder_id)


def _as_utc(value: Any) -> Optional[datetime]:
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        # Outlook supplies local COM datetimes in some configurations.
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


def _outcome_job(
    ns: Any, draft_entry_id: str, store_id: str, subject: str, body: str,
    created_ts: str, metadata: Optional[dict] = None,
) -> dict:
    """Read-only, conservative identity matching; absence is never deletion."""
    meta = metadata or {}
    evidence: dict = {"version": MATCHING_VERSION, "scan_limit": 300}

    def unresolved(status: str, reason: str) -> dict:
        return {"status": status, "similarity": None,
                "matching_version": MATCHING_VERSION, "outcome_provenance": reason,
                "outcome_evidence": evidence, "change_kind": "", "review_state": ""}

    try:
        draft = ns.GetItemFromID(draft_entry_id, store_id) if store_id else ns.GetItemFromID(draft_entry_id)
    except Exception as exc:
        if not _missing_item_error(exc):
            result = unresolved("retry_error", "item_lookup_error")
            result["error_detail"] = type(exc).__name__
            return result
        draft = None
    try:
        if draft is not None:
            actual_store = _store_id_of(draft)
            if store_id and actual_store != store_id:
                return unresolved("unknown", "item_store_mismatch")
            parent_id = str(draft.Parent.EntryID or "")
            drafts_folder = _folder_for_store(ns, OL_FOLDER_DRAFTS, store_id)
            if parent_id == str(drafts_folder.EntryID) and not bool(getattr(draft, "Sent", False)):
                return unresolved("pending", "observed_in_drafts")
            deleted_folder = _folder_for_store(ns, OL_FOLDER_DELETED, store_id)
            if parent_id == str(deleted_folder.EntryID) and not bool(getattr(draft, "Sent", False)):
                evidence["item_entry_id"] = str(getattr(draft, "EntryID", "") or "")
                return unresolved("deleted", "observed_in_deleted_items")

        if not store_id or not meta.get("recipients_json"):
            return unresolved("unknown", "legacy_insufficient_identity")
        expected_recipients = json.loads(meta["recipients_json"])
        created = _as_utc(created_ts)
        if not expected_recipients or created is None:
            return unresolved("unknown", "insufficient_identity")
        conversation_id = meta.get("conversation_id") or ""
        tracking_id = meta.get("tracking_id") or ""
        if not tracking_id and not conversation_id:
            return unresolved("unknown", "insufficient_thread_identity")

        sent_folder = _folder_for_store(ns, OL_FOLDER_SENT, store_id)
        items = sent_folder.Items
        items.Sort("[SentOn]", True)
        candidates: list[tuple[Any, str]] = []
        count = 0
        item = items.GetFirst()
        while item is not None and count < 300:
            count += 1
            sent_on = _as_utc(getattr(item, "SentOn", None))
            # Do not allow any message sent before this draft existed.
            if sent_on is not None and sent_on < created:
                item = None  # sorted history beyond draft creation is irrelevant
                break
            same_store = _store_id_of(item) == store_id
            same_recipients = _recipient_identity(item) == expected_recipients
            item_tracking = _tracking_id(item)
            same_tracking = bool(tracking_id and item_tracking == tracking_id)
            same_thread = bool(conversation_id and str(getattr(item, "ConversationID", "") or "") == conversation_id)
            # An explicitly different property rules out even a thread match.
            property_conflict = bool(item_tracking and tracking_id and item_tracking != tracking_id)
            item_subject = str(getattr(item, "Subject", "") or "")
            marker = meta.get("marker") or ""
            if marker and item_subject.startswith(marker):
                item_subject = item_subject[len(marker):]
            same_subject = _normalize(_strip_re(item_subject)) == _normalize(_strip_re(subject))
            if (sent_on is not None and sent_on <= datetime.now(timezone.utc)
                    and bool(getattr(item, "Sent", True)) and same_store and same_recipients
                    and not property_conflict and (same_tracking or (same_thread and same_subject))):
                candidates.append((item, "tracking_property" if same_tracking else "store_thread_recipients_time_subject"))
            item = items.GetNext()
        evidence.update({"scanned": count, "candidate_count": len(candidates), "scan_truncated": item is not None})
        if item is not None:
            return unresolved("unknown", "sent_scan_truncated")
        if len(candidates) > 1:
            return unresolved("ambiguous", "multiple_matching_sent_items")
        if not candidates:
            return unresolved("unknown", "not_found_in_bounded_sent_search")
        match, method = candidates[0]
        evidence.update({"item_entry_id": str(getattr(match, "EntryID", "") or ""),
                         "sent_on": _as_utc(match.SentOn).isoformat(), "store_id": store_id,
                         "identity_method": method})
        result = _compare_authored(body, str(getattr(match, "Body", "") or ""))
        result.update({"matching_version": MATCHING_VERSION,
                       "outcome_provenance": "verified_sent_identity",
                       "outcome_evidence": evidence})
        return result
    except Exception as exc:
        result = unresolved("retry_error", "mailbox_read_error")
        result["error_detail"] = type(exc).__name__
        return result


# ---------------------------------------------------------------------------
# Javni API (marshalira u COM nit + zapisuje u drafts.db)
# ---------------------------------------------------------------------------
def _save_creation_metadata(conn: sqlite3.Connection, draft_id: int, result: dict) -> None:
    conn.execute("UPDATE drafts SET tracking_id=?, conversation_id=?, recipients_json=?, "
                 "marker=?, matching_version=? WHERE id=?",
                 (result.get("tracking_id", ""), result.get("conversation_id", ""),
                  result.get("recipients_json", ""), result.get("marker", ""),
                  result.get("matching_version", MATCHING_VERSION), draft_id))


def _owned_draft(ns, record):
    if not record["tracking_id"] or not record["store_id"]:
        raise ValueError("Nacrt nema potvrđenu oznaku MCP-a ili sandučića.")
    item = find_item(ns, record["draft_entry_id"], record["store_id"])
    folder = _folder_for_store(ns, OL_FOLDER_DRAFTS, record["store_id"])
    if (int(item.Class) != 43 or bool(item.Sent)
            or str(item.Parent.EntryID) != str(folder.EntryID)
            or _tracking_id(item) != record["tracking_id"]):
        raise ValueError("Odabrana stavka više nije izvorni neposlani MCP nacrt u Skicama.")
    return item


def _recover_creation(ns, tracking_id):
    # A committed intent without an EntryID may already have reached Outlook.
    # Match only the private GUID; a missing result never authorizes recreation.
    for root in ns.Folders:
        try:
            folder = _folder_for_store(ns, OL_FOLDER_DRAFTS, str(root.StoreID))
            for item in folder.Items:
                if _tracking_id(item) == tracking_id and not item.Sent and int(item.Class) == 43:
                    return item
        except Exception:
            continue
    return None


def _sync_attachments(ns, record, staged):
    item = _owned_draft(ns, record)
    if not bool(item.Saved):
        raise ValueError("Spremi otvorene ručne izmjene nacrta prije dodavanja privitaka.")
    try:
        _, present = staged.inspect(item)
        missing = [entry for entry in staged.entries if (entry[1].casefold(), entry[2]) not in present]
        for path, _, _, _ in missing:
            item.Attachments.Add(path, 1)  # olByValue, using the staged original filename
        if missing:
            item.Save()
        del item
        actual, confirmed = staged.inspect(_owned_draft(ns, record))
    except Exception as exc:
        return {"attachment_status": "unconfirmed", "error_type": type(exc).__name__,
                "requested_attachments": staged.manifest,
                "recovery_hint": "Ponovi dodavanje u isti draft_db_id za provjeru sadržaja."}
    pending = [name for _, name, digest, _ in staged.entries if (name.casefold(), digest) not in confirmed]
    return {"attachment_status": "partial" if pending else "verified", "attachment_names": actual,
            "requested_attachments": staged.manifest, "missing_attachments": pending}


def _write_draft_job(ns, spec, marker, staged, request_key, fingerprint, db_path, draft_id=None):
    try:
        with closing(_db(db_path)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if draft_id is None:
                request = conn.execute("SELECT * FROM draft_requests WHERE request_key=?", (request_key,)).fetchone()
                if request and request["fingerprint"] != fingerprint:
                    raise ValueError("request_id je već povezan s drugim sadržajem.")
                if request:
                    draft_id = request["draft_id"]
                if not draft_id:
                    if request:
                        tracking_id = request["tracking_id"]
                        item = _recover_creation(ns, tracking_id)
                        if item is None:
                            return {"request_id": request_key, "status": "creation_unconfirmed",
                                    "recovery_hint": "Provjeri Skice i ponovi isti zahtjev s istim request_id."}
                    else:
                        tracking_id = str(uuid.uuid4())
                        item = _compose(ns, spec, marker, tracking_id)
                        conn.execute("INSERT INTO draft_requests VALUES (?,?,?,?,NULL)",
                                     (request_key, fingerprint, tracking_id, _now_iso()))
                        conn.commit()  # persist identity before the first mailbox write
                        try:
                            item.Save()
                        except Exception as exc:
                            return {"request_id": request_key, "status": "creation_unconfirmed",
                                    "error_type": type(exc).__name__,
                                    "recovery_hint": "Ponovi isti zahtjev radi provjere Skica."}
                        conn.execute("BEGIN IMMEDIATE")
                    # Another process may have recovered this same saved item.
                    draft_id = conn.execute("SELECT draft_id FROM draft_requests WHERE request_key=?",
                                            (request_key,)).fetchone()[0]
                    if not draft_id:
                        subject = str(item.Subject or "").removeprefix(marker)
                        entry_id, store_id = str(item.EntryID or ""), _store_id_of(item)
                        if not entry_id or not store_id:
                            raise ValueError("Outlook još nije potvrdio identifikatore spremljenog nacrta.")
                        draft_id = conn.execute("""INSERT INTO drafts
                            (created_ts,kind,orig_entry_id,draft_entry_id,store_id,to_addr,subject,body)
                            VALUES (?,?,?,?,?,?,?,?)""",
                            (_now_iso(), spec["kind"], spec.get("entry_id"), entry_id, store_id,
                             str(item.To or ""), subject, spec["body"])).lastrowid
                        _save_creation_metadata(conn, draft_id, _creation_metadata(item, tracking_id, marker))
                        conn.execute("UPDATE draft_requests SET draft_id=? WHERE request_key=?", (draft_id, request_key))
                    conn.commit()
                    conn.execute("BEGIN IMMEDIATE")
            record = conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
            if record is None:
                raise ValueError("MCP nacrt sa zadanim draft_db_id ne postoji.")
            item = _owned_draft(ns, record)
            result = {"draft_db_id": draft_id, "draft_entry_id": record["draft_entry_id"],
                      "store_id": record["store_id"], "to": str(item.To or ""),
                      "subject": str(item.Subject or "").removeprefix(marker), "folder": "Skice (Drafts)",
                      **_creation_metadata(item, record["tracking_id"], marker),
                      "note": "Nacrt je u Skicama za korisnikov pregled i ručno slanje."}
            if request_key:
                result["request_id"] = request_key
            del item
            if staged.entries:
                # The write transaction serializes verification/addition across MCP processes.
                result.update(_sync_attachments(ns, record, staged))
            conn.commit()
            return result
    finally:
        staged.close()


def _write(spec, marker, db_path, attachments, roots, request_id=None, draft_id=None):
    if request_id is not None and not re.fullmatch(r"[\w.-]{1,160}", request_id):
        raise ValueError("request_id mora imati 1–160 slova, znamenki, točaka, crtica ili podcrta.")
    db_file = Path(db_path or DEFAULT_DB).resolve()
    staged = StagedFiles(attachments, roots, db_file.parent / ".draft-files")
    fingerprint = hashlib.sha256(json.dumps([spec, staged.manifest], ensure_ascii=False,
                                             sort_keys=True).encode()).hexdigest()
    # Repeating a file-bearing creation without a supplied key resumes the exact
    # same request. An explicit fresh key intentionally starts a second copy.
    key = request_id or (fingerprint if attachments else str(uuid.uuid4()))
    try:
        return outlook_client._get_worker().call(
            _write_draft_job, spec, marker, staged, None if draft_id is not None else key,
            fingerprint, str(db_file), draft_id)
    except outlook_client.COMBusyError:
        # The worker rejected the call before queuing the job.
        staged.close()
        raise


def create_reply_draft(entry_id: str, body: str, reply_all: bool = False,
                       include_original: bool = True, marker: str = DEFAULT_MARKER,
                       db_path: Optional[str] = None, *, store_id=None, attachments=None,
                       attachment_roots=(), request_id=None) -> dict:
    spec = dict(kind="reply", entry_id=entry_id, store_id=store_id, body=body,
                reply_all=reply_all, include_original=include_original)
    return _write(spec, marker, db_path, attachments, attachment_roots, request_id)


def create_new_draft(to: str, subject: str, body: str, cc: Optional[str] = None,
                     marker: str = DEFAULT_MARKER, db_path: Optional[str] = None, *,
                     attachments=None, attachment_roots=(), request_id=None) -> dict:
    spec = dict(kind="new", to=to, subject=subject, body=body, cc=cc)
    return _write(spec, marker, db_path, attachments, attachment_roots, request_id)


def add_draft_attachments(draft_id, attachments, roots, db_path=None, marker=DEFAULT_MARKER):
    if not attachments or draft_id < 1:
        raise ValueError("Odaberi nacrt i barem jedan privitak.")
    return _write({}, marker, db_path, attachments, roots, draft_id=draft_id)


def _style_diff(draft_body: str, sent_body: str, max_chars: int = 4000) -> str:
    """Observed authored-text diff; semantic/style classification needs review."""
    diff = "".join(difflib.unified_diff(
        (draft_body or "").splitlines(keepends=True),
        (sent_body or "").splitlines(keepends=True),
        fromfile="AI nacrt", tofile="poslano (korisnik uredio)", n=1,
    ))
    if len(diff) > max_chars:
        diff = diff[:max_chars] + "\n… [diff skracen]"
    return diff


def _quality_from_rows(rows: list[dict]) -> dict:
    verified = [r for r in rows if r.get("matching_version") == MATCHING_VERSION
                and r.get("outcome_provenance") == "verified_sent_identity"
                and r.get("status") in ("sent_unchanged", "sent_edited")]
    unchanged = sum(r["status"] == "sent_unchanged" for r in verified)
    historical = sum(r.get("status") in ("sent_unchanged", "sent_edited", "deleted")
                     and (r.get("matching_version") or 0) < MATCHING_VERSION for r in rows)
    return {"assessed_count": len(verified), "unchanged_count": unchanged,
            "edited_count": len(verified) - unchanged,
            "historical_excluded_count": historical,
            "unresolved_count": sum(r.get("status") in ("unknown", "retry_error", "ambiguous", "pending") for r in rows),
            "reviewed_count": sum(r.get("review_state") == "reviewed" for r in verified),
            "quality_score": round(unchanged / len(verified), 3) if verified else None,
            "metric": "unchanged_share_among_verified_sends",
            "comparison_version": "authored-text-v2"}


def quality_stats(db_path: Optional[str] = None, days: Optional[int] = None) -> dict:
    """Read-only metrics; compatible with pre-migration databases, no COM calls."""
    path = Path(db_path) if db_path else DEFAULT_DB
    if not path.is_file():
        return _quality_from_rows([])
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM drafts")]
        if days is not None:
            cutoff = datetime.fromtimestamp(time.time() - max(1, int(days)) * 86400, tz=timezone.utc)
            rows = [r for r in rows if (_as_utc(r.get("created_ts")) or datetime.min.replace(tzinfo=timezone.utc)) >= cutoff]
        return _quality_from_rows(rows)
    finally:
        conn.close()


def review_outcome(draft_id: int, change_kind: str, note: str,
                   memory_ids: Optional[list[int]] = None,
                   db_path: Optional[str] = None) -> dict:
    """Record an explicit reviewer assessment; never infer facts/style or write LL."""
    if change_kind not in {"style", "factual", "both", "other"}:
        raise ValueError("change_kind must be style, factual, both or other")
    if not isinstance(note, str) or not note.strip():
        raise ValueError("A concrete review note is required")
    if memory_ids is not None and (not isinstance(memory_ids, list)
            or any(type(i) is not int or i <= 0 for i in memory_ids)):
        raise ValueError("memory_ids must be positive integer IDs")
    with _db_lock:
        conn = _db(db_path)
        try:
            rec = conn.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
            if rec is None:
                raise ValueError("Draft record not found")
            if (rec["status"] != "sent_edited" or rec["outcome_provenance"] != "verified_sent_identity"
                    or rec["matching_version"] != MATCHING_VERSION):
                raise ValueError("Only verified edited outcomes can be reviewed")
            reviewed_at = _now_iso()
            conn.execute("UPDATE drafts SET change_kind=?, review_state='reviewed', review_note=?, "
                         "review_memory_ids=?, reviewed_at=?, review_provenance='explicit_tool_review' WHERE id=?",
                         (change_kind, note.strip(), json.dumps(memory_ids or []), reviewed_at, draft_id))
            conn.commit()
            return {"draft_db_id": draft_id, "change_kind": change_kind,
                    "review_state": "reviewed", "review_note": note.strip(),
                    "memory_ids": memory_ids or [], "reviewed_at": reviewed_at,
                    "review_provenance": "explicit_tool_review"}
        finally:
            conn.close()


def check_outcomes(days: int = 30, db_path: Optional[str] = None, *, draft_db_id=None, refresh=False) -> dict:
    """Observe outcomes, preserving uncertainty and separating legacy metrics.

    This never sends mail, changes existing messages, or infers a style lesson.
    Only explicit review_outcome records a classification for a verified edit.
    """
    days = max(1, int(days))
    cutoff_iso = datetime.fromtimestamp(time.time() - days * 86400, tz=timezone.utc).isoformat(timespec="seconds")
    with _db_lock:
        conn = _db(db_path)
        try:
            if draft_db_id is None:
                cursor = conn.execute("SELECT * FROM drafts WHERE created_ts >= ? ORDER BY id DESC", (cutoff_iso,))
            else:
                cursor = conn.execute("SELECT * FROM drafts WHERE id=?", (draft_db_id,))
            rows = [dict(r) for r in cursor]
        finally:
            conn.close()
    results: list[dict] = []
    updates: list[tuple] = []
    for rec in rows:
        checked = _as_utc(rec.get("checked_ts"))
        recent = checked is not None and 0 <= time.time() - checked.timestamp() < 900
        cached = recent and not refresh and rec["status"] != "retry_error"
        if not cached and rec["status"] in {"pending", "unknown", "retry_error", "ambiguous"}:
            try:
                outcome = outlook_client._get_worker().call(
                    _outcome_job, rec["draft_entry_id"], rec["store_id"] or "",
                    rec["subject"] or "", rec["body"] or "", rec["created_ts"], rec)
            except Exception as exc:
                outcome = {"status": "retry_error", "similarity": None,
                           "matching_version": MATCHING_VERSION,
                           "outcome_provenance": "worker_call_error",
                           "outcome_evidence": {}, "error_detail": type(exc).__name__}
            checked_ts = _now_iso()
            outcome_ts = checked_ts if outcome["status"] in {"sent_unchanged", "sent_edited", "deleted"} else None
            evidence = json.dumps(outcome.get("outcome_evidence", {}), ensure_ascii=False, sort_keys=True)
            updates.append((outcome["status"], outcome.get("similarity"), outcome_ts,
                            outcome.get("sent_body"), outcome.get("style_diff"),
                            MATCHING_VERSION, outcome.get("outcome_provenance", ""), evidence,
                            outcome.get("change_kind", ""), outcome.get("review_state", ""),
                            checked_ts, outcome.get("error_detail", ""), rec["id"], rec["status"], rec.get("checked_ts")))
            rec.update(outcome)
            rec["checked_ts"] = checked_ts
        entry = {"draft_db_id": rec["id"], "created_ts": rec["created_ts"], "cached": cached,
                 "kind": rec["kind"], "to": rec["to_addr"], "subject": rec["subject"],
                 "status": rec["status"], "similarity": rec["similarity"]}
        for key in ("style_diff", "matching_version", "outcome_provenance", "outcome_evidence",
                    "change_kind", "review_state", "checked_ts", "error_detail", "review_note"):
            entry[key] = rec.get(key)
        results.append(entry)
    if updates:
        with _db_lock:
            conn = _db(db_path)
            try:
                conn.executemany("UPDATE drafts SET status=?, similarity=?, outcome_ts=?, sent_body=?, "
                                 "style_diff=?, matching_version=?, outcome_provenance=?, outcome_evidence=?, "
                                 "change_kind=?, review_state=?, checked_ts=?, error_detail=? "
                                 "WHERE id=? AND status=? AND checked_ts IS ?", updates)
                conn.commit()
            finally:
                conn.close()
    stats = {key: 0 for key in ("pending", "sent_unchanged", "sent_edited", "deleted", "unknown", "retry_error", "ambiguous")}
    for rec in results:
        stats[rec["status"]] = stats.get(rec["status"], 0) + 1
    quality = _quality_from_rows(results)
    return {"days": days, "drafts": results, "stats": stats,
            "quality_score": quality["quality_score"], "verified_quality": quality,
            "lessons_filed": 0,
            "review_candidates": [r["draft_db_id"] for r in results
                                  if r.get("review_state") == "unreviewed"],
            "note": "quality_score measures unchanged authored text among verified sends only; "
                    "historical outcomes, deleted drafts and unresolved matches are excluded. "
                    "Authored text changes require explicit review before deriving style or factual lessons."}
