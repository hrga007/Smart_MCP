"""
COM/MAPI sloj za lokalni read-only Outlook MCP server.

SIGURNOST (hard constraint): Ovaj modul SMIJE pozivati ISKLJUCIVO read pozive
COM API-ja. Zabranjeno je pozivati Send, Delete, Move, Save, MarkAsRead ili
postavljati bilo koji property objekta poruke. Sav kod ovdje samo cita.

COM threading: svi COM pozivi izvrsavaju se u JEDNOJ namjenskoj STA niti.
MCP adapter izvodi blokirajuce cekanje izvan svoje petlje dogadjaja.
"""

from __future__ import annotations

import os
import queue
import threading
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any, Callable, Optional

from mail_identity import find_item, store_of

import pythoncom
import win32com.client

# --- DASL / MAPI property tagovi -------------------------------------------
PR_SMTP_ADDRESS = "http://schemas.microsoft.com/mapi/proptag/0x39FE001E"
PR_CLIENT_SUBMIT_TIME = "http://schemas.microsoft.com/mapi/proptag/0x00390040"
PR_MESSAGE_DELIVERY_TIME = "http://schemas.microsoft.com/mapi/proptag/0x0E060040"

# DASL schema URI-ji za Restrict
DASL_DATERECEIVED = "urn:schemas:httpmail:datereceived"
DASL_SUBJECT = "urn:schemas:httpmail:subject"
DASL_BODY = "urn:schemas:httpmail:textdescription"

OL_MAIL_CLASS = 43  # olMail

# Tvrdi gornji limit po pozivu (zastita od slucajnog dohvata cijelog mailboxa)
HARD_CAP = 1000

# Maksimalna duljina tijela u read_mail prije skracivanja
BODY_MAX_CHARS = 20000


# ---------------------------------------------------------------------------
# Namjenska COM nit
# ---------------------------------------------------------------------------
class _COMWorker:
    """Drzi Outlook COM apartment u jednoj niti i serijalizira sve pozive."""

    def __init__(self) -> None:
        self._jobs: "queue.Queue[Any]" = queue.Queue()
        self._ready = threading.Event()
        self._init_error: Optional[BaseException] = None
        self.poisoned = False   # True kad je nit zapela u COM pozivu (timeout)
        self._thread = threading.Thread(
            target=self._run, name="outlook-com", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        initialized = False
        try:
            pythoncom.CoInitialize()
            initialized = True
            app = win32com.client.Dispatch("Outlook.Application")
            self._ns = app.GetNamespace("MAPI")
        except BaseException as exc:  # noqa: BLE001 - prijavi inicijalizaciju
            self._init_error = exc
            self._ready.set()
            if initialized:
                pythoncom.CoUninitialize()
            return

        self._ready.set()
        try:
            while True:
                job = self._jobs.get()
                if job is None:
                    break
                fn, args, kwargs, reply = job
                try:
                    reply.put(("ok", fn(self._ns, *args, **kwargs)))
                except BaseException as exc:  # noqa: BLE001
                    reply.put(("err", exc))
        finally:
            pythoncom.CoUninitialize()

    def call_with_timeout(
        self,
        timeout: Optional[float],
        fn: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Izvrsi `fn` u COM niti; ako u `timeout` s nema odgovora, nit se
        proglasava zapelom (poisoned) i vise se ne koristi."""
        if self.poisoned:
            raise COMStuckError("Prethodni Outlook poziv jos se oporavlja; ne ponavljaj zahtjev.")
        if not self._ready.wait(CONNECT_TIMEOUT_SECONDS):
            self.poisoned = True
            self.shutdown()
            raise COMStuckError("Outlook povezivanje nije odgovorilo u roku; pricekaj oporavak Outlooka.")
        if self._init_error is not None:
            raise self._init_error
        reply: "queue.Queue[Any]" = queue.Queue()
        self._jobs.put((fn, args, kwargs, reply))
        try:
            status, value = reply.get(timeout=timeout)
        except queue.Empty:
            self.poisoned = True
            self.shutdown()
            raise COMStuckError(
                "Outlook COM poziv nije odgovorio u %s s (Outlook zapeo ili "
                "ceka na modalnom dijalogu). Ishod moze biti nepoznat; ne ponavljaj "
                "izradu nacrta bez provjere. Novi pozivi cekaju kraj stare niti." % timeout
            ) from None
        if status == "err":
            raise value
        return value

    def call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        return self.call_with_timeout(CALL_TIMEOUT_SECONDS, fn, *args, **kwargs)

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    def shutdown(self) -> None:
        """Zamoli nit da zavrsi. Ako je zapela u COM pozivu, ostaje kao daemon
        nit i umire s procesom — bitno je samo da je vise ne koristimo."""
        try:
            self._jobs.put(None)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Zivotni ciklus COM niti (samoizljecenje)
# ---------------------------------------------------------------------------
# Outlook COM objekti (`Outlook.Application` -> `GetNamespace("MAPI")`) vezani su
# uz KONKRETAN Outlook.exe proces. Kad se Outlook u meduvremenu ugasi i ponovno
# pokrene — a to je obavezan korak pri dodavanju racuna/mailboxa ili profila —
# kesirani `ns` pokazuje na mrtav proces i SVAKI daljnji poziv pada instantno
# (win32com dinamicki dispatch to javi kao AttributeError "GetNamespace.Folders").
# Prije ovoga je jedini lijek bio rucni restart servera. Sada se apartment
# nova nit podize tek nakon zavrsetka stare. Prekinuti posao se ne ponavlja.

# Gornji rok za JEDAN COM poziv. Velike pretrage (npr. arhiva s 20k poruka) smiju
# trajati; rok postoji samo da modalni dijalog u Outlooku ne zamrzne server zauvijek.
CALL_TIMEOUT_SECONDS: float = float(os.environ.get("OUTLOOK_COM_TIMEOUT", "180"))
CONNECT_TIMEOUT_SECONDS: float = float(os.environ.get("OUTLOOK_COM_CONNECT_TIMEOUT", "30"))


class COMStuckError(RuntimeError):
    """COM call exceeded its deadline; its outcome may still be unknown."""


# HRESULT-ovi koji znace "objekt/posluzitelj vise nije tu".
_DEAD_COM_HRESULTS = frozenset((
    -2147417848,  # 0x80010108 RPC_E_DISCONNECTED
    -2147417851,  # 0x80010105 RPC_E_SERVERFAULT
    -2147220995,  # 0x800401FD CO_E_OBJNOTCONNECTED
    -2147023174,  # 0x800706BA RPC_S_SERVER_UNAVAILABLE
    -2147023170,  # 0x800706BE RPC_S_CALL_FAILED
    -2146959355,  # 0x80080005 CO_E_SERVER_EXEC_FAILURE
))


def _is_dead_com(exc: BaseException) -> bool:
    if isinstance(exc, COMStuckError):
        return True
    if isinstance(exc, AttributeError):
        # Dinamicki dispatch na mrtvom objektu ne baca com_error nego
        # AttributeError s imenom svojstva (npr. "GetNamespace.Folders").
        return True
    if isinstance(exc, pythoncom.com_error):
        try:
            return int(exc.args[0]) in _DEAD_COM_HRESULTS
        except Exception:
            return False
    return False


_worker: Optional[_COMWorker] = None
_worker_lock = threading.Lock()
_call_lock = threading.Lock()


def _live_worker() -> _COMWorker:
    """Never create a replacement while an abandoned COM call is still alive."""
    global _worker
    with _worker_lock:
        if _worker is not None and _worker.poisoned and _worker.alive:
            raise COMStuckError("Prethodni Outlook poziv jos traje. Pricekaj ili provjeri Outlook; memorija i korpus ostaju dostupni.")
        if _worker is None or not _worker.alive:
            old, _worker = _worker, None
            if old is not None:
                old.shutdown()
            _worker = _COMWorker()
        return _worker


def _reset_worker() -> None:
    global _worker
    with _worker_lock:
        old = _worker
        if old is not None:
            old.poisoned = True
    if old is not None:
        old.shutdown()


class _WorkerProxy:
    """Serialize calls and reconnect only after the old STA has exited."""

    def call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        # A busy caller fails promptly instead of filling a queue with jobs that
        # may execute after its timeout (particularly unsafe for draft writes).
        if not _call_lock.acquire(blocking=False):
            raise COMBusyError("Outlook vec obradjuje poziv. Pricekaj njegov zavrsetak.")
        try:
            return _live_worker().call(fn, *args, **kwargs)
        except BaseException as exc:
            if _is_dead_com(exc):
                _reset_worker()
            # A disconnection does not prove that a write never reached Outlook.
            # Reconnect on the next explicit call, never replay this operation.
            raise
        finally:
            _call_lock.release()


class COMBusyError(RuntimeError):
    """Another Outlook operation is already executing; no job was queued."""


_worker_proxy = _WorkerProxy()


def _get_worker() -> _WorkerProxy:
    return _worker_proxy


# ---------------------------------------------------------------------------
# Pomocne funkcije (izvrsavaju se UNUTAR COM niti, primaju `ns`)
# ---------------------------------------------------------------------------
def _to_iso(value: Any) -> Optional[str]:
    """pywintypes/datetime -> ISO 8601 string."""
    if value is None:
        return None
    try:
        return value.isoformat()
    except Exception:
        try:
            return str(value)
        except Exception:
            return None


def _dasl_quote(text: str) -> str:
    """Escape jednostrukih navodnika unutar DASL string literala."""
    return text.replace("'", "''")


def _resolve_sender_smtp(item: Any) -> str:
    """GOTCHA 1: na Exchange racunu SenderEmailAddress vraca EX/X.500.

    Razrjesava pravu SMTP adresu preko PropertyAccessora, uz fallback lanac.
    """
    try:
        smtp = item.PropertyAccessor.GetProperty(PR_SMTP_ADDRESS)
        if smtp:
            return str(smtp)
    except Exception:
        pass
    # Fallback: ako je posiljatelj Exchange korisnik, dohvati primarni SMTP
    try:
        if getattr(item, "SenderEmailType", "") == "EX":
            sender = item.Sender
            if sender is not None:
                exuser = sender.GetExchangeUser()
                if exuser is not None and exuser.PrimarySmtpAddress:
                    return str(exuser.PrimarySmtpAddress)
    except Exception:
        pass
    try:
        return str(item.SenderEmailAddress or "")
    except Exception:
        return ""


def _is_mail(item: Any) -> bool:
    """GOTCHA 4: mapa moze sadrzavati non-mail stavke."""
    try:
        return int(getattr(item, "Class", 0)) == OL_MAIL_CLASS
    except Exception:
        return False


def _safe_count(folder: Any) -> Optional[int]:
    try:
        return int(folder.Items.Count)
    except Exception:
        return None


# --- list_folders -----------------------------------------------------------
def _walk_folder(folder: Any, prefix: str, store_name: str, out: list) -> None:
    name = ""
    try:
        name = str(folder.Name)
    except Exception:
        return
    path = f"{prefix}/{name}" if prefix else name
    out.append(
        {
            "store_name": store_name,
            "folder_path": path,
            "item_count": _safe_count(folder),
        }
    )
    try:
        subfolders = folder.Folders
    except Exception:
        return
    for sub in subfolders:
        _walk_folder(sub, path, store_name, out)


def _list_folders(ns: Any) -> list:
    out: list = []
    for root in ns.Folders:
        try:
            store_name = str(root.Name)
        except Exception:
            store_name = "?"
        try:
            children = root.Folders
        except Exception:
            continue
        for child in children:
            _walk_folder(child, "", store_name, out)
    return out


# --- pronalazak mape po putanji --------------------------------------------
def _iter_store_roots(ns: Any, store_name: Optional[str]):
    for root in ns.Folders:
        if store_name is None:
            yield root
        else:
            try:
                if str(root.Name) == store_name:
                    yield root
            except Exception:
                continue


def _resolve_folder(ns: Any, folder_path: str, store_name: Optional[str]) -> Any:
    if store_name == "default" and folder_path in ("inbox", "sent"):
        return ns.GetDefaultFolder({"inbox": 6, "sent": 5}[folder_path])
    parts = [p for p in folder_path.replace("\\", "/").split("/") if p]
    if not parts:
        raise ValueError("Prazan folder_path")
    for root in _iter_store_roots(ns, store_name):
        current = root
        ok = True
        for part in parts:
            found = None
            try:
                for sub in current.Folders:
                    if str(sub.Name).lower() == part.lower():
                        found = sub
                        break
            except Exception:
                found = None
            if found is None:
                ok = False
                break
            current = found
        if ok:
            return current
    raise ValueError(f"Mapa nije pronadena: {folder_path}")


def _collect_folders(folder: Any, recurse: bool, out: list, issues: Optional[list] = None) -> None:
    out.append(folder)
    if not recurse:
        return
    try:
        for sub in folder.Folders:
            _collect_folders(sub, True, out, issues)
    except Exception:
        if issues is not None:
            issues.append("folder_enumeration_failed")


# Default OL folder kodovi koje preskacemo u "cijeli mailbox" pretrazi:
# 3 = Deleted Items (Izbrisane stavke), 23 = Junk Email (Nezeljena posta).
_EXCLUDED_DEFAULT_FOLDER_CODES = (3, 23)


def _excluded_entryids(ns: Any) -> set:
    ids: set = set()
    for code in _EXCLUDED_DEFAULT_FOLDER_CODES:
        try:
            f = ns.GetDefaultFolder(code)
            ids.add(str(f.EntryID))
        except Exception:
            continue
    return ids


def _collect_folders_filtered(folder: Any, recurse: bool, out: list, excluded: set,
                              issues: Optional[list] = None) -> None:
    try:
        if str(folder.EntryID) in excluded:
            return  # preskoci mapu I cijelo njeno podstablo
    except Exception:
        pass
    out.append(folder)
    if not recurse:
        return
    try:
        for sub in folder.Folders:
            _collect_folders_filtered(sub, True, out, excluded, issues)
    except Exception:
        if issues is not None:
            issues.append("folder_enumeration_failed")


def _all_folders(ns: Any, issues: Optional[list] = None, store_name: Optional[str] = None) -> list:
    out: list = []
    excluded = _excluded_entryids(ns)
    found_store = False
    try:
        for root in ns.Folders:
            if store_name is not None and str(root.Name) != store_name:
                continue
            found_store = True
            try:
                for child in root.Folders:
                    _collect_folders_filtered(child, True, out, excluded, issues)
            except Exception:
                if issues is not None:
                    issues.append("folder_enumeration_failed")
    except Exception:
        if issues is not None:
            issues.append("store_enumeration_failed")
    if store_name is not None and not found_store:
        raise ValueError(f"Store nije pronaden: {store_name}")
    return out


# --- search_mail ------------------------------------------------------------
def _date_bounds(date_from: Optional[str], date_to: Optional[str], date_timezone="UTC"):
    """Whole dates include the final day. Offset timestamps exclude the upper minute."""
    if date_timezone == "interval":
        if not date_from or not date_to:
            raise ValueError("Both interval bounds are required")
        start, stop = datetime.fromisoformat(date_from), datetime.fromisoformat(date_to)
        if any(not t.tzinfo or t.second or t.microsecond or t.utcoffset().total_seconds() % 60
               for t in (start, stop)) or start >= stop:
            raise ValueError("Use increasing ISO minute boundaries with UTC offsets")
        return start.astimezone(timezone.utc), stop.astimezone(timezone.utc)
    start = date.fromisoformat(date_from) if date_from else None
    end = date.fromisoformat(date_to) if date_to else None
    if start and end and start > end:
        raise ValueError("date_from mora biti prije ili jednak date_to")
    if date_timezone == "local":
        zone = None  # astimezone interprets naive dates in the OS zone, including DST
    else:
        try:
            zone = timezone.utc if date_timezone == "UTC" else ZoneInfo(date_timezone)
        except ZoneInfoNotFoundError:
            raise ValueError(f"Nepoznata vremenska zona: {date_timezone}")
    lower = datetime.combine(start, datetime.min.time(), zone).astimezone(timezone.utc) if start else None
    upper = (datetime.combine(end + timedelta(days=1), datetime.min.time(), zone).astimezone(timezone.utc)
             if end else None)
    return lower, upper


def _build_dasl(
    query: Optional[str],
    subject_contains: Optional[str],
    body_contains: Optional[str],
    date_from: Optional[str],
    date_to: Optional[str],
    date_timezone: str = 'UTC',
    sent: bool = False,
) -> Optional[str]:
    parts: list = []
    time_field = PR_CLIENT_SUBMIT_TIME if sent else DASL_DATERECEIVED
    lower, upper = _date_bounds(date_from, date_to, date_timezone)
    if lower:
        parts.append(f"\"{time_field}\" >= '{lower:%Y-%m-%d %H:%M}'")
    if upper:
        parts.append(f"\"{time_field}\" < '{upper:%Y-%m-%d %H:%M}'")
    if query:
        # Slobodni upit: pojam u naslovu ILI tijelu (OR, ne AND).
        q = _dasl_quote(query)
        parts.append(
            f"(\"{DASL_SUBJECT}\" LIKE '%{q}%' OR \"{DASL_BODY}\" LIKE '%{q}%')"
        )
    if subject_contains:
        v = _dasl_quote(subject_contains)
        parts.append(f"\"{DASL_SUBJECT}\" LIKE '%{v}%'")
    if body_contains:
        v = _dasl_quote(body_contains)
        parts.append(f"\"{DASL_BODY}\" LIKE '%{v}%'")
    if not parts:
        return None
    return "@SQL=" + " AND ".join(parts)


def _item_to_meta(item: Any, folder_path: str) -> dict:
    try:
        has_att = int(item.Attachments.Count) > 0
    except Exception:
        has_att = False
    return {
        "entry_id": str(getattr(item, "EntryID", "") or ""),
        "store_id": str(getattr(getattr(item, 'Parent', None), 'StoreID', '') or ''),
        "folder_path": folder_path,
        "sender_smtp": _resolve_sender_smtp(item),
        "sender_name": str(getattr(item, "SenderName", "") or ""),
        "to": str(getattr(item, "To", "") or ""),
        "subject": str(getattr(item, "Subject", "") or ""),
        "received": _to_iso(getattr(item, "ReceivedTime", None)),
        "has_attachments": has_att,
    }


def _search_one_folder(
    folder: Any,
    folder_path: str,
    dasl: Optional[str],
    query_l: Optional[str],
    subject_l: Optional[str],
    body_l: Optional[str],
    sender: Optional[str],
    domain: Optional[str],
    remaining: int,
    lower: Optional[datetime] = None,
    upper: Optional[datetime] = None,
    excluded=None,
    sent=False,
) -> dict:
    results: list = []
    reasons: list[str] = []
    report = {"folder_path": folder_path, "complete": False, "partial_reasons": reasons,
              "filter_mode": "manual", "truncated": False, "results": results}
    try:
        items = folder.Items
    except Exception:
        reasons.append("folder_unreadable")
        return report
    try:
        items.Sort("[SentOn]" if sent else "[ReceivedTime]", True)  # silazno, najnovije prvo
    except Exception:
        reasons.append("sort_failed")

    # Retain safe metadata matches when the content index is unavailable.
    restricted = False
    collection = items
    if dasl:
        try:
            collection = items.Restrict(dasl)
            restricted = True
            report["filter_mode"] = "dasl"
        except Exception:
            collection = items
            report["filter_mode"] = "fallback"

    if not restricted and body_l:
        reasons.append("body_filter_unavailable")
        return report
    if not restricted and query_l:
        reasons.append("query_body_unavailable")

    sender_l = sender.lower() if sender else None
    domain_l = domain.lower().lstrip("@") if domain else None

    def candidates():
        try:
            item = collection.GetFirst()
        except Exception:
            yield from collection
            return
        while item is not None:
            yield item
            item = collection.GetNext()

    try:
        for item in candidates():
            try:
                if excluded and (str(getattr(getattr(item, 'Parent', None), 'StoreID', '') or ''),
                                 str(getattr(item, 'EntryID', '') or '')) in excluded:
                    continue
                _maybe_add(item, folder_path, restricted, query_l, subject_l,
                           body_l, sender_l, domain_l, results, remaining + 1, lower, upper, sent)
            except Exception:
                reasons.append("item_unreadable")
            if len(results) > remaining:
                report["truncated"] = True
                reasons.append("result_limit")
                break
    except Exception:
        reasons.append("item_enumeration_failed")
    report["partial_reasons"] = sorted(set(reasons))
    report["complete"] = not reasons
    return report


def _maybe_add(item, folder_path, restricted, query_l, subject_l,
               body_l, sender_l, domain_l, results, remaining, lower=None, upper=None, sent=False) -> None:
    if len(results) >= remaining:
        return
    if int(item.Class) != OL_MAIL_CLASS:
        return

    if not restricted and (lower or upper):
        # ReceivedTime is a local OOM value and COM can attach a misleading
        # timezone. The raw delivery-time MAPI property is UTC (VT_DATE).
        received = item.PropertyAccessor.GetProperty(PR_CLIENT_SUBMIT_TIME if sent else PR_MESSAGE_DELIVERY_TIME)
        if not isinstance(received, datetime):
            raise ValueError("UTC vrijeme dostave nije dostupno")
        received = received.replace(tzinfo=timezone.utc)
        if (lower and received < lower) or (upper and received >= upper):
            return

    smtp = None
    if sender_l or domain_l:
        smtp = _resolve_sender_smtp(item).lower()
        if "@" not in smtp or smtp.startswith("/"):
            raise ValueError("SMTP adresa nije dostupna za provjeru filtra")
        if sender_l and sender_l not in smtp:
            return
        if domain_l and not smtp.endswith("@" + domain_l) and ("@" + domain_l) not in smtp:
            return

    # A subject match proves query(subject OR body); sender alone does not.
    if not restricted and (query_l or subject_l or body_l):
        subj = str(getattr(item, "Subject", "") or "").lower()
        if query_l and query_l not in subj:
            return
        if subject_l and subject_l not in subj:
            return
        if body_l:
            return  # tijelo se ne moze pouzdano provjeriti bez indeksa

    results.append(_item_to_meta(item, folder_path))


def _has_att(item) -> bool:
    try:
        return int(item.Attachments.Count) > 0
    except Exception:
        return False


def _search_mail(
    ns: Any,
    folder_path: Optional[str],
    sender: Optional[str],
    domain: Optional[str],
    query: Optional[str],
    subject_contains: Optional[str],
    body_contains: Optional[str],
    date_from: Optional[str],
    date_to: Optional[str],
    max_results: int,
    recurse: bool,
    store_name: Optional[str],
    excluded=None,
    date_timezone: str = 'UTC',
) -> dict:
    max_results = max(1, min(int(max_results), HARD_CAP))
    lower, upper = _date_bounds(date_from, date_to, date_timezone)
    sent = store_name == "default" and folder_path == "sent"
    dasl = _build_dasl(query, subject_contains, body_contains, date_from, date_to, date_timezone, sent)
    query_l = query.lower() if query else None
    subject_l = subject_contains.lower() if subject_contains else None
    body_l = body_contains.lower() if body_contains else None

    reasons: list[str] = []
    if folder_path:
        base = _resolve_folder(ns, folder_path, store_name)
        targets: list = []
        _collect_folders(base, recurse, targets, reasons)
    else:
        # Cijeli mailbox: sve mape OSIM Deleted Items / Junk (vidi _all_folders).
        targets = _all_folders(ns, reasons, store_name)

    # Skupljamo kandidate iz SVAKE mape (do max_results po mapi), pa TEK ONDA
    # globalno sortiramo i odrezujemo. Time se izbjegava da jedna velika mapa
    # (npr. Izbrisane stavke) zasiti rezultat prije nego se dode do Inboxa.
    results: list = []
    folders: list = []
    for folder in targets:
        try:
            fpath = _folder_full_path(folder)
        except Exception:
            fpath = ""
        report = _search_one_folder(folder, fpath, dasl, query_l, subject_l, body_l,
                                    sender, domain, max_results, lower, upper, excluded, sent)
        results.extend(report.pop("results"))
        reasons.extend(report["partial_reasons"])
        folders.append(report)

    # Globalno sortiranje silazno po received (preko vise mapa) pa rez.
    results.sort(key=lambda r: r.get("received") or "", reverse=True)
    truncated = len(results) > max_results or any(f["truncated"] for f in folders)
    if truncated:
        reasons.append("result_limit")
    return {"results": results[:max_results], "result_count": min(len(results), max_results),
            "complete": not reasons, "partial_reasons": sorted(set(reasons)),
            "truncated": truncated, "folders": folders,
            "filters": {"date_from": date_from, "date_to": date_to, "sender": sender,
                        "domain": domain, "query": query, "subject_contains": subject_contains,
                        "body_contains": body_contains, "folder_path": folder_path,
                        "store_name": store_name, "recurse": recurse},
            "date_timezone": date_timezone,
            "utc_from": lower.isoformat() if lower else None, "utc_until": upper.isoformat() if upper else None,
            "recovery_hint": ("Narrow the date range/folder or raise max_results when limited. "
                              "Retry failed folders/indexed filters before concluding no matches."
                              if reasons else None)}


def _folder_full_path(folder: Any) -> str:
    """Izgradi 'StoreChild/.../Folder' putanju (bez imena store roota)."""
    names = []
    current = folder
    try:
        while current is not None:
            parent = None
            try:
                parent = current.Parent
            except Exception:
                parent = None
            # Zaustavi se na store rootu (parent je Namespace ili nema Name)
            if parent is None:
                break
            parent_is_store_root = False
            try:
                # Store root: njegov Parent je MAPI Namespace (nema FolderPath)
                grand = parent.Parent
                if grand is None:
                    parent_is_store_root = True
            except Exception:
                parent_is_store_root = True
            names.append(str(current.Name))
            if parent_is_store_root:
                break
            current = parent
    except Exception:
        try:
            return str(folder.Name)
        except Exception:
            return ""
    return "/".join(reversed(names))


# --- read_mail --------------------------------------------------------------
def _read_mail(ns: Any, entry_id: str, include_attachment_names: bool, store_id: str | None = None) -> dict:
    item = find_item(ns, entry_id, store_id)

    body = ""
    body_unavailable = False
    truncated = False
    try:
        body = str(item.Body or "")
    except Exception:
        body_unavailable = True
    if len(body) > BODY_MAX_CHARS:
        body = body[:BODY_MAX_CHARS]
        truncated = True

    att_names: list = []
    if include_attachment_names:
        try:
            for att in item.Attachments:
                try:
                    att_names.append(str(att.FileName))
                except Exception:
                    continue
        except Exception:
            pass

    return {
        "entry_id": str(getattr(item, "EntryID", "") or entry_id),
        "store_id": store_of(item),
        "folder_path": _folder_full_path(item.Parent),
        "subject": str(getattr(item, "Subject", "") or ""),
        "sender_smtp": _resolve_sender_smtp(item),
        "sender_name": str(getattr(item, "SenderName", "") or ""),
        "to": str(getattr(item, "To", "") or ""),
        "cc": str(getattr(item, "CC", "") or ""),
        "received": _to_iso(getattr(item, "ReceivedTime", None)),
        "body": body,
        "body_truncated": truncated,
        "body_unavailable": body_unavailable,
        "attachment_names": att_names,
    }


# --- get_store_stats --------------------------------------------------------
def _store_stats_for_root(root: Any) -> dict:
    total = 0
    min_date: Optional[str] = None
    max_date: Optional[str] = None
    folders: list = []
    try:
        for child in root.Folders:
            _collect_folders(child, True, folders)
    except Exception:
        pass
    for folder in folders:
        c = _safe_count(folder)
        if c:
            total += c
        try:
            items = folder.Items
            items.Sort("[ReceivedTime]", True)
            newest = items.GetFirst()
            oldest = items.GetLast()
            n_iso = _to_iso(getattr(newest, "ReceivedTime", None)) if newest else None
            o_iso = _to_iso(getattr(oldest, "ReceivedTime", None)) if oldest else None
            if n_iso and (max_date is None or n_iso > max_date):
                max_date = n_iso
            if o_iso and (min_date is None or o_iso < min_date):
                min_date = o_iso
        except Exception:
            continue
    try:
        store_name = str(root.Name)
    except Exception:
        store_name = "?"
    return {
        "store_name": store_name,
        "total_messages": total,
        "date_from": min_date,
        "date_to": max_date,
    }


def _get_store_stats(ns: Any) -> list:
    out: list = []
    for root in ns.Folders:
        out.append(_store_stats_for_root(root))
    return out


# ---------------------------------------------------------------------------
# Javni API (marshalira u COM nit)
# ---------------------------------------------------------------------------
def list_folders() -> list:
    return _get_worker().call(_list_folders)


def search_mail(
    folder_path: Optional[str] = None,
    sender: Optional[str] = None,
    domain: Optional[str] = None,
    query: Optional[str] = None,
    subject_contains: Optional[str] = None,
    body_contains: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    max_results: int = 100,
    recurse: bool = True,
    store_name: Optional[str] = None,
    cursor: Optional[str] = None,
    cursor_owner: str = '',
    date_timezone: str = 'UTC',
) -> dict:
    import paging
    scope = (cursor_owner, folder_path, sender, domain, query, subject_contains,
             body_contains, date_from, date_to, max_results, recurse, store_name, date_timezone)
    state = paging.MAIL.resume(cursor, scope)
    result = _get_worker().call(
        _search_mail,
        folder_path,
        sender,
        domain,
        query,
        subject_contains,
        body_contains,
        date_from,
        date_to,
        max_results,
        recurse,
        store_name,
        state['seen'], date_timezone,
    )
    return paging.finish(paging.MAIL, scope, state, result, 'results', 'truncated', {'result_limit'},
                         key=lambda row: (row.get('store_id', ''), row['entry_id']))


def read_mail(entry_id: str, include_attachment_names: bool = True, store_id: str | None = None) -> dict:
    return _get_worker().call(_read_mail, entry_id, include_attachment_names, store_id)


def get_store_stats() -> list:
    return _get_worker().call(_get_store_stats)


# ---------------------------------------------------------------------------
# Standalone smoke test (vidi brief §8.1)
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import json

    print("== list_folders ==")
    folders = list_folders()
    for f in folders[:50]:
        print(f"  [{f['store_name']}] {f['folder_path']}  ({f['item_count']})")
    print(f"... ukupno mapa: {len(folders)}")

    print("\n== get_store_stats ==")
    print(json.dumps(get_store_stats(), ensure_ascii=False, indent=2))
