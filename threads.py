"""
Razgovori i dosjei osoba (read-only COM sloj).

  - get_thread(entry_id):       kronologija razgovora (conversation) uz izricitu
                                oznaku potpunosti i ogranicenja dohvata.
  - get_contact_stats(email):   statistika dopisivanja s osobom: koliko, kada,
                                zadnje teme u oba smjera.

STROGO READ-ONLY: iskljucivo citanje (GetConversation/Restrict/iteracija).
Reuse postojece COM niti iz outlook_client (_get_worker) — bez izmjena tog modula.
"""

from __future__ import annotations

from typing import Any, Optional

from mail_identity import STORE_ENTRY_ID, find_item, row_store, store_of

import outlook_client  # reuse COM niti; modul se NE mijenja

OL_FOLDER_SENT = 5
OL_FOLDER_INBOX = 6

DASL_TO = "urn:schemas:httpmail:displayto"
DASL_CC = "urn:schemas:httpmail:displaycc"
DASL_FROM_EMAIL = "urn:schemas:httpmail:fromemail"
DASL_FROM_NAME = "urn:schemas:httpmail:fromname"


def _dasl_quote(text: str) -> str:
    return (text or "").replace("'", "''")


def _to_iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    try:
        return value.isoformat()
    except Exception:
        try:
            return str(value)
        except Exception:
            return None


def _item_brief(item: Any, body_chars: int) -> dict:
    body = ""
    truncated = False
    body_read_error = False
    try:
        body = str(getattr(item, "Body", "") or "")
    except Exception:
        body = ""
        body_read_error = True
    if body_chars and len(body) > body_chars:
        body = body[:body_chars]
        truncated = True
    try:
        sender = str(getattr(item, "SenderName", "") or "")
    except Exception:
        sender = ""
    when = getattr(item, "SentOn", None) or getattr(item, "ReceivedTime", None)
    return {
        "entry_id": str(getattr(item, "EntryID", "") or ""),
        "store_id": store_of(item),
        "when": _to_iso(when),
        "from": sender,
        "to": str(getattr(item, "To", "") or ""),
        "subject": str(getattr(item, "Subject", "") or ""),
        "body": body,
        "body_truncated": truncated,
        "body_read_error": body_read_error,
        "folder": _folder_name(item),
    }


def _folder_name(item: Any) -> str:
    try:
        return str(item.Parent.Name)
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# THREAD (razgovor)
# ---------------------------------------------------------------------------
def _conversation_store(ns, entry_id):
    matches = set()
    for root in ns.Folders:
        sid = str(root.StoreID)
        try:
            item = ns.GetItemFromID(entry_id, sid)
        except Exception as exc:
            if "-2147221233" in repr(exc.args) or "MAPI_E_NOT_FOUND" in str(exc) or "0x8004010f" in str(exc).lower():
                continue
            raise
        if item is not None and store_of(item).casefold() == sid.casefold():
            matches.add(sid)
    if len(matches) != 1:
        raise ValueError("Identitet sandučića retka razgovora nije jednoznačan.")
    return matches.pop()


def _thread_job(ns: Any, entry_id: str, max_messages: int, body_chars: int, excluded=None, store_id=None) -> dict:
    """U COM niti: dohvati poruke razgovora, kronoloski, uz status potpunosti.

    Primarno preko item.GetConversation() (pokriva sve mape, ukljucivo Sent);
    fallback: pretraga Inbox+Sent po ConversationTopic.
    """
    _validate_thread_limits(max_messages, body_chars)
    excluded = excluded or set()
    anchor = find_item(ns, entry_id, store_id)
    topic = str(getattr(anchor, "ConversationTopic", "") or
                getattr(anchor, "Subject", "") or "")
    items: list = []
    method = "GetConversation"
    partial_reasons: list[str] = []
    failed_folders: list[str] = []
    failed_message_count = 0
    messages_truncated = False

    def partial(reason: str) -> None:
        if reason not in partial_reasons:
            partial_reasons.append(reason)

    try:
        conv = anchor.GetConversation()
    except Exception:
        conv = None

    if conv is not None:
        entry_ids: list[tuple[str, str]] = []
        try:
            table = conv.GetTable()
            try:
                table.Columns.Add(STORE_ENTRY_ID)
                has_store_column = True
            except Exception:
                has_store_column = False
            rows_scanned = 0
            while not table.EndOfTable and len(entry_ids) < max_messages * 2 and rows_scanned < 20000:
                row = table.GetNextRow()
                rows_scanned += 1
                try:
                    entry = row.Item("EntryID") if callable(getattr(row, "Item", None)) else row["EntryID"]
                    eid = str(entry or "")
                    if not eid:
                        raise ValueError("Missing EntryID")
                    sid = row_store(row) if has_store_column else ""
                    if not sid and (store_id or getattr(ns, "Folders", None)):
                        # Some providers omit PR_STORE_ENTRYID. Resolve only if the
                        # EntryID identifies exactly one item among mounted stores.
                        sid = _conversation_store(ns, eid)
                    if excluded and not sid:
                        sid = store_of(find_item(ns, eid))
                    if (sid, eid) not in excluded:
                        entry_ids.append((eid, sid))
                except Exception:
                    failed_message_count += 1
                    partial("conversation_row_failed")
            if not table.EndOfTable:
                messages_truncated = True
                partial("conversation_scan_limit")
        except Exception:
            partial("conversation_enumeration_failed")
        for eid, sid in entry_ids:
            try:
                it = find_item(ns, eid, sid)
                if it is None:
                    raise ValueError("Message unavailable")
                items.append(it)
            except Exception:
                failed_message_count += 1
                partial("message_read_failed")
    else:
        partial("conversation_unavailable")

    if not items and (conv is None or partial_reasons):
        # Fallback: Restrict po ConversationTopic u Inbox + Sent
        method = "topic-search"
        partial("fallback_scope_limited")
        dasl = ("@SQL=\"http://schemas.microsoft.com/mapi/proptag/0x0070001F\""
                f" = '{_dasl_quote(topic)}'")
        for folder_const, folder_name in ((OL_FOLDER_INBOX, "Inbox"),
                                          (OL_FOLDER_SENT, "Sent")):
            try:
                anchor_store = store_of(anchor)
                owner = ns.GetStoreFromID(anchor_store) if anchor_store else ns
                folder = owner.GetDefaultFolder(folder_const)
                coll = folder.Items.Restrict(dasl)
                it = coll.GetFirst()
                n = 0
                scanned = 0
                while it is not None and n <= max_messages and scanned < 20000:
                    scanned += 1
                    if (store_of(it), str(getattr(it, 'EntryID', '') or '')) not in excluded:
                        items.append(it)
                        n += 1
                    it = coll.GetNext()
                if it is not None or n > max_messages:
                    messages_truncated = True
                    partial("folder_scan_limit")
            except Exception:
                failed_folders.append(folder_name)
                partial("folder_read_failed")
        if not items and (store_of(anchor), entry_id) not in excluded:
            items = [anchor]

    briefs = []
    seen = set()
    for it in items:
        try:
            b = _item_brief(it, body_chars)
        except Exception:
            failed_message_count += 1
            partial("message_read_failed")
            continue
        key = (b["store_id"], b["entry_id"])
        if key in seen or key in excluded:
            continue
        seen.add(key)
        if b["body_read_error"]:
            failed_message_count += 1
            partial("body_read_failed")
        briefs.append(b)
    briefs.sort(key=lambda b: b["when"] or "")
    if len(briefs) > max_messages:
        messages_truncated = True
        partial("message_limit")
    briefs = briefs[-max_messages:]
    body_truncated = any(b["body_truncated"] for b in briefs)
    if body_truncated:
        partial("body_truncated")

    return {
        "topic": topic,
        "message_count": len(briefs),
        "method": method,
        "messages": briefs,
        "complete": not partial_reasons,
        "partial_reasons": partial_reasons,
        "messages_truncated": messages_truncated,
        "body_truncated": body_truncated,
        "failed_message_count": failed_message_count,
        "failed_folders": failed_folders,
        "recovery_hint": (
            "Rezultat nije cijeli procitani razgovor. Za ogranicenje broja poruka "
            "povecaj max_messages do limita alata; za skracena tijela koristi body_chars=0 "
            "ili read_mail. Za greske ponovi dohvat; topic-search pokriva samo "
            "Inbox i Sent, pa provjeri i ostale mape."
        ) if partial_reasons else None,
    }


def _validate_thread_limits(max_messages: int, body_chars: int) -> None:
    if not isinstance(max_messages, int) or isinstance(max_messages, bool) or not 1 <= max_messages <= 1000:
        raise ValueError("max_messages mora biti cijeli broj izmedu 1 i 1000")
    if not isinstance(body_chars, int) or isinstance(body_chars, bool) or body_chars < 0:
        raise ValueError("body_chars mora biti nenegativan cijeli broj (0 = cijelo tijelo)")


def get_thread(entry_id: str, max_messages: int = 15, body_chars: int = 2000,
               cursor: str | None = None, cursor_owner: str = '', store_id: str | None = None) -> dict:
    import paging
    _validate_thread_limits(max_messages, body_chars)
    scope = (cursor_owner, store_id, entry_id, max_messages, body_chars)
    state = paging.THREAD.resume(cursor, scope)
    result = outlook_client._get_worker().call(
        _thread_job, entry_id, max_messages, body_chars, state['seen'], store_id
    )
    return paging.finish(paging.THREAD, scope, state, result, 'messages', 'messages_truncated',
                         {'conversation_scan_limit', 'message_limit', 'folder_scan_limit'},
                         key=lambda row: (row['store_id'], row['entry_id']))


# ---------------------------------------------------------------------------
# CONTACT (dosje osobe)
# ---------------------------------------------------------------------------
def _contact_job(ns: Any, email: str, name_hint: str, max_scan: int) -> dict:
    """U COM niti: statistika dopisivanja s adresom/osobom (Inbox + Sent)."""
    email_l = (email or "").strip().lower()
    name_l = (name_hint or "").strip().lower()

    def scan(folder_const: int, direction: str) -> dict:
        out = {"count": 0, "first": None, "last": None, "subjects": []}
        try:
            folder = ns.GetDefaultFolder(folder_const)
            items = folder.Items
            items.Sort("[ReceivedTime]" if direction == "in" else "[SentOn]", True)
        except Exception:
            return out
        if direction == "in":
            dasl = (f"@SQL=\"{DASL_FROM_EMAIL}\" LIKE '%{_dasl_quote(email_l)}%'")
            if name_l:
                dasl += f" OR \"{DASL_FROM_NAME}\" LIKE '%{_dasl_quote(name_l)}%'"
        else:
            # Outlook u To/CC cesto drzi IME (display name), ne SMTP adresu —
            # zato trazimo i po adresi i po imenu.
            dasl = (f"@SQL=\"{DASL_TO}\" LIKE '%{_dasl_quote(email_l)}%'"
                    f" OR \"{DASL_CC}\" LIKE '%{_dasl_quote(email_l)}%'")
            if name_l:
                dasl += (f" OR \"{DASL_TO}\" LIKE '%{_dasl_quote(name_l)}%'"
                         f" OR \"{DASL_CC}\" LIKE '%{_dasl_quote(name_l)}%'")
        try:
            coll = items.Restrict(dasl)
        except Exception:
            return out
        it = None
        try:
            it = coll.GetFirst()
        except Exception:
            return out
        n = 0
        while it is not None and n < max_scan:
            n += 1
            when = _to_iso(getattr(it, "ReceivedTime", None) or getattr(it, "SentOn", None))
            if out["last"] is None:
                out["last"] = when
            out["first"] = when  # zadnji u silaznoj iteraciji = najstariji videni
            if len(out["subjects"]) < 6:
                try:
                    out["subjects"].append({
                        "subject": str(getattr(it, "Subject", "") or "")[:120],
                        "when": when,
                        "entry_id": str(getattr(it, "EntryID", "") or ""),
                    })
                except Exception:
                    pass
            try:
                it = coll.GetNext()
            except Exception:
                break
        out["count"] = n
        return out

    received = scan(OL_FOLDER_INBOX, "in")
    sent = scan(OL_FOLDER_SENT, "out")
    return {
        "email": email_l,
        "received_from": received,   # njihovi mailovi tebi
        "sent_to": sent,             # tvoji mailovi njima
        "note": (f"Skenirano do {max_scan} poruka po smjeru (Inbox/Sent, silazno "
                 "po datumu); count je donja granica ako je dopisivanje vece."),
    }


def get_contact_stats(email: str, name_hint: str = "", max_scan: int = 200) -> dict:
    return outlook_client._get_worker().call(_contact_job, email, name_hint, max_scan)
