from __future__ import annotations

import html
import hashlib
import json
import os
import re
import sys
import tomllib
from pathlib import Path
from typing import Any, Optional
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
import attachments as attachments_mod
import drafts as drafts_mod
import enrichment as enrichment_mod
import outlook_client
from tool_runtime import background_tool
import threads as threads_mod
from audit import AuditLog, timer
from security import (
    FolderAllowlist,
    RateLimiter,
    RateLimitError,
    SecurityConfig,
    ValidationError,
    validate_date,
    validate_entry_id,
    validate_folder_path,
    validate_max_results,
    validate_query,
)

_HERE = Path(__file__).resolve().parent

LOCAL_STDIO = True
with (_HERE / "config.codex.toml").open("rb") as stream:
    CONFIG = tomllib.load(stream)
_srv = CONFIG.get("server", {})
_sec = CONFIG.get("security", {})
_folders_cfg = _sec.get("folders", {})
_audit_cfg = CONFIG.get("audit", {})
_drafts_cfg = CONFIG.get("drafts", {})

# Nacrti (Skice): opcionalna sposobnost pisanja — SAMO spremanje nacrta,
# NIKAD slanje. Default ISKLJUCENO; ukljucuje se u config.toml ([drafts]).
DRAFTS_ENABLED = bool(_drafts_cfg.get("enabled", False))
DRAFTS_MARKER = str(_drafts_cfg.get("subject_marker", "[AI nacrt] "))
DRAFT_ATTACHMENT_ROOTS = [str(_HERE / path) for path in _drafts_cfg.get("attachment_roots", [])]
DRAFTS_MAX_BODY = int(_drafts_cfg.get("max_body_chars", 100_000))
DRAFTS_DB = str(_HERE / _drafts_cfg.get("db_path", "ll-data/drafts.db"))

# Obogacivanje mail-alata memorijom (loop.db) i korpusom dokumenata (docs.db).
_enrich_cfg = CONFIG.get("enrichment", {})
ENRICH_ENABLED = bool(_enrich_cfg.get("enabled", True))
ENRICH_MAX_MEMORIES = int(_enrich_cfg.get("max_memories", 4))
ENRICH_MAX_DOCS = int(_enrich_cfg.get("max_docs", 3))

# Izvoz originalnih privitaka na disk (save_attachments): dopusteni korijeni.
# Prazno = alat odbija svaki izvoz (fail-safe).
_attexp_cfg = CONFIG.get("attachments_export", {})
ATT_EXPORT_ROOTS = [str(_HERE / r) for r in _attexp_cfg.get("allowed_roots", []) if str(r).strip()]
SECURITY = SecurityConfig(
    max_results_cap=int(_sec.get("max_results_cap", 200)),
    max_query_len=int(_sec.get("max_query_len", 256)),
    rate_limit_per_min=int(_sec.get("rate_limit_per_min", 60)),
    rate_limit_burst=int(_sec.get("rate_limit_burst", 20)),
    allowlist_enabled=bool(_folders_cfg.get("allowlist_enabled", False)),
    allow=list(_folders_cfg.get("allow", [])),
)
ALLOWLIST = FolderAllowlist(SECURITY)
RATE = RateLimiter(SECURITY.rate_limit_per_min, SECURITY.rate_limit_burst)
AUDIT = AuditLog(
    _HERE / _audit_cfg.get("path", "logs/audit.jsonl"),
    rotate_max_bytes=int(_audit_cfg.get("rotate_max_bytes", 5 * 1024 * 1024)),
    rotate_backups=int(_audit_cfg.get("rotate_backups", 5)),
)

READONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)

INSTRUCTIONS = None
if bool(_srv.get("send_instructions", True)):
    try:
        INSTRUCTIONS = enrichment_mod.build_instructions()
    except Exception:
        INSTRUCTIONS = None


mcp = FastMCP("smart_mcp", instructions=INSTRUCTIONS)


def _identity():
    return None, "local-codex", "smart_mcp"


def _rate_key(subject: Optional[str], client_id: Optional[str]) -> str:
    return subject or client_id or "authenticated"


def _guard_rate() -> None:
    _, subject, client_id = _identity()
    RATE.check(_rate_key(subject, client_id))


# ---------------------------------------------------------------------------
# Alati (STROGO READ-ONLY; reuse outlook_client)
# ---------------------------------------------------------------------------
@background_tool(mcp, annotations=READONLY)
def list_folders() -> list[dict[str, Any]]:
    """Vrati hijerarhiju svih mapa kroz sve store-ove (mailboxe).

    Za svaku mapu: store_name, folder_path (npr. 'Inbox/Projects/Alpha'),
    item_count. (Ako je folder allowlist aktivan, vraca samo dopustene mape.)
    """
    token, subject, client_id = _identity()
    with timer() as t:
        try:
            _guard_rate()
            folders = outlook_client.list_folders()
            folders = ALLOWLIST.filter_folders(folders)
            AUDIT.log_call("list_folders", {}, token=token, subject=subject,
                           client_id=client_id, result_count=len(folders),
                           duration_ms=t.ms)
            return folders
        except (ValidationError, RateLimitError) as exc:
            AUDIT.log_call("list_folders", {}, token=token, subject=subject,
                           client_id=client_id, status="rejected",
                           error=str(exc), duration_ms=t.ms)
            raise
        except Exception as exc:
            AUDIT.log_call("list_folders", {}, token=token, subject=subject,
                           client_id=client_id, status="error",
                           error=str(exc), duration_ms=t.ms)
            raise


@background_tool(mcp, annotations=READONLY)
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
    date_timezone: str = 'UTC',
) -> dict[str, Any]:
    """Pretrazi poste i vrati SAMO metapodatke (bez tijela poruke).

    query: slobodni upit - pojam se trazi u naslovu ILI tijelu (OR); ako tijelo
    nije indeksirano, fallback pretrazuje naslov i oznacava nepotpunost. Bez folder_path pretrazuje
    cijeli mailbox OSIM Izbrisanih stavki i Nezeljene poste. Dodatno: ulazna
    validacija + (opcionalni) folder allowlist; max_results se clampa na cap.
    Vraca results, result_count, complete, partial_reasons, truncated i folders.
    Prazni results uz complete=False NISU dokaz da poruka ne postoji.
    date_from/date_to su uključivi datumi u date_timezone (zadano UTC). Za lokalne dane koristi local.
    Za date_timezone="interval" pošalji ISO vremena s pomakom, od početka minute do isključive gornje granice.
    next_cursor nastavlja pretragu; ponovi iste filtre i max_results s cursor.
    Cursor vrijedi 15 minuta i vezan je uz pozivatelja. Stranice nisu snimka mailboxa.
    """
    token, subject, client_id = _identity()
    params = {
        "folder_path": folder_path, "sender": sender, "domain": domain,
        "query": query,
        "subject_contains": subject_contains, "body_contains": body_contains,
        "date_from": date_from, "date_to": date_to, "max_results": max_results,
        "recurse": recurse, "store_name": store_name,
    }
    with timer() as t:
        try:
            _guard_rate()
            folder_path = validate_folder_path(folder_path, SECURITY)
            store_name = validate_query(store_name, "store_name", SECURITY)
            sender = validate_query(sender, "sender", SECURITY)
            domain = validate_query(domain, "domain", SECURITY)
            query = validate_query(query, "query", SECURITY)
            subject_contains = validate_query(subject_contains, "subject_contains", SECURITY)
            body_contains = validate_query(body_contains, "body_contains", SECURITY)
            if date_timezone == "interval":
                outlook_client._date_bounds(date_from, date_to, date_timezone)
            else:
                date_from = validate_date(date_from, "date_from")
                date_to = validate_date(date_to, "date_to")
            max_results = validate_max_results(max_results, SECURITY)
            ALLOWLIST.require_search_scope(folder_path)

            results = outlook_client.search_mail(
                folder_path=folder_path, sender=sender, domain=domain,
                query=query,
                subject_contains=subject_contains, body_contains=body_contains,
                date_from=date_from, date_to=date_to, max_results=max_results,
                recurse=recurse, store_name=store_name,
                cursor=cursor, cursor_owner=repr((subject, client_id)), date_timezone=date_timezone,
            )
            original_count = len(results["results"])
            original_folders = len(results['folders'])
            results["results"] = ALLOWLIST.filter_results(results["results"])
            results["folders"] = ALLOWLIST.filter_results(results["folders"])
            results["result_count"] = len(results["results"])
            if results["result_count"] != original_count or len(results['folders']) != original_folders:
                results["complete"] = False
                results["partial_reasons"] = sorted(set(results["partial_reasons"] + ["allowlist_filtered"]))
                results["recovery_hint"] = "Search a narrower allowed folder."
                results['next_cursor'] = None
            AUDIT.log_call("search_mail", {**params, "date_timezone": date_timezone, "complete": results["complete"],
                                           "partial_reasons": ",".join(results["partial_reasons"])}, token=token, subject=subject,
                           client_id=client_id, result_count=results["result_count"],
                           duration_ms=t.ms)
            return results
        except (ValidationError, RateLimitError) as exc:
            AUDIT.log_call("search_mail", params, token=token, subject=subject,
                           client_id=client_id, status="rejected",
                           error=str(exc), duration_ms=t.ms)
            raise
        except Exception as exc:
            AUDIT.log_call("search_mail", params, token=token, subject=subject,
                           client_id=client_id, status="error",
                           error=str(exc), duration_ms=t.ms)
            raise


@background_tool(mcp, annotations=READONLY)
def search_mail_folders(targets: list[dict[str, str]], date_from: str, date_to: str,
                        date_timezone: str = "local", max_results: int = 100,
                        checkpoint: Optional[dict] = None) -> dict[str, Any]:
    """Dnevni pregled. Jedan poziv čita jednu stranicu jedne mape za cijeli lokalni raspon.
    Za Morning/Evening Presweep kopiraj date_from, date_to i date_timezone="interval" iz default_window.
    Nastavi s next_checkpoint i istim parametrima. retry_checkpoint ponavlja samo nepotpunu mapu.
    Ako istekne cursor, folder_checkpoint ponavlja sadašnju mapu od početka."""
    if not targets or any(set(t) != {"store_name", "folder_path"} or not all(t.values()) for t in targets):
        raise ValidationError("Svaka meta zahtijeva store_name i folder_path.")
    if not date_from or not date_to:
        raise ValidationError("Potrebna su oba datuma.")
    scope = hashlib.sha256(json.dumps([targets, date_from, date_to, date_timezone, max_results,
                                       _identity()[1:]], sort_keys=True).encode()).hexdigest()
    state = checkpoint if checkpoint is not None else {"scope": scope, "index": 0}
    index = state.get("index")
    if state.get("scope") != scope or type(index) is not int or not 0 <= index < len(targets):
        raise ValidationError("Checkpoint ne pripada ovom rasponu i popisu mapa.")
    earlier = state.get("partial_folders", [])
    if not isinstance(earlier, list) or any(type(i) is not int or not 0 <= i < index for i in earlier):
        raise ValidationError("Neispravan popis nepotpunih mapa.")
    folder_start = {"scope": scope, "index": index, "partial_folders": earlier}
    try:
        page = search_mail(**targets[index], date_from=date_from, date_to=date_to,
                           date_timezone=date_timezone, max_results=max_results, recurse=False,
                           cursor=state.get("cursor"))
    except Exception as exc:
        return {"complete": False, "error": str(exc), "target": targets[index],
                "partial_folders": [*earlier, index], "retry_checkpoint": state,
                "next_checkpoint": ({"scope": scope, "index": index + 1, "partial_folders": [*earlier, index]}
                                    if index + 1 < len(targets) else None),
                "folder_checkpoint": folder_start}
    cursor = page.get("next_cursor")
    next_index = index if cursor else index + 1
    partial = earlier + ([index] if not page["complete"] and not cursor and index not in earlier else [])
    following = {"scope": scope, "index": next_index, "partial_folders": partial, "cursor": cursor}
    return {"target": targets[index], "page": page, "partial_folders": partial,
            "complete": next_index == len(targets) and not partial,
            "next_checkpoint": following if next_index < len(targets) else None,
            "retry_checkpoint": folder_start if index in partial else None,
            "folder_checkpoint": folder_start}


@background_tool(mcp, annotations=READONLY)
def read_mail(entry_id: str, include_attachment_names: bool = True, store_id: Optional[str] = None) -> dict[str, Any]:
    """Vrati puni sadrzaj jedne poruke po entry_id (tijelo skraceno na ~20k).

    Args:
        entry_id: Stabilan EntryID iz search_mail rezultata.
        include_attachment_names: Ukljuci listu imena privitaka (bez sadrzaja).
    """
    token, subject, client_id = _identity()
    with timer() as t:
        try:
            _guard_rate()
            entry_id = validate_entry_id(entry_id, SECURITY)
            result = outlook_client.read_mail(entry_id, include_attachment_names,
                                              validate_entry_id(store_id, SECURITY) if store_id else None)
            # Ako je allowlist aktivan, ne propustaj poruke izvan dopustenih mapa.
            if ALLOWLIST.enabled and not ALLOWLIST.is_allowed(result.get("folder_path")):
                AUDIT.log_call("read_mail", {"entry_id": entry_id},
                               token=token, subject=subject, client_id=client_id,
                               status="rejected", error="allowlist", duration_ms=t.ms)
                raise ValidationError("Poruka nije unutar dopustenih mapa (allowlist).")
            # Obogacivanje: relevantne memorije + dokumenti uz poruku (best-effort).
            if ENRICH_ENABLED:
                q = f"{result.get('subject', '')} {result.get('sender_name', '')}".strip()
                mems = enrichment_mod.related_memories(q, limit=ENRICH_MAX_MEMORIES)
                docs_hits = enrichment_mod.related_docs(
                    result.get("subject", ""), limit=ENRICH_MAX_DOCS)
                if mems:
                    result["related_memories"] = mems
                if docs_hits:
                    result["related_docs"] = docs_hits
            AUDIT.log_call("read_mail", {"entry_id": entry_id, "include_attachment_names": include_attachment_names},
                           token=token, subject=subject, client_id=client_id,
                           result_count=1, duration_ms=t.ms)
            return result
        except (ValidationError, RateLimitError) as exc:
            AUDIT.log_call("read_mail", {"entry_id": entry_id}, token=token,
                           subject=subject, client_id=client_id, status="rejected",
                           error=str(exc), duration_ms=t.ms)
            raise
        except Exception as exc:
            AUDIT.log_call("read_mail", {"entry_id": entry_id}, token=token,
                           subject=subject, client_id=client_id, status="error",
                           error=str(exc), duration_ms=t.ms)
            raise


@background_tool(mcp, annotations=READONLY)
def read_attachment(
    entry_id: str,
    filename: Optional[str] = None,
    max_chars: Optional[int] = None,
    pages: Optional[str] = None,
    store_id: Optional[str] = None,
    review_offset: int = 0,
    review_limit: int = 50,
) -> dict[str, Any]:
    """Procitaj SADRZAJ privitaka jedne poruke (read-only prema mailboxu).

    Izvlaci tekst iz privitka: pdf, docx, xlsx/xlsm te tekstualni formati
    (txt, csv, json, xml, html, kod, ...). Slike i ostali binarni tipovi
    vracaju se kao base64. Stari .doc/.xls nemaju pouzdano izvlacenje teksta.

    SKENIRANI PDF-ovi prolaze kroz OCR. Pravilo (kad `pages` NIJE zadan):
    do 5 stranica OCR-a se cijeli dokument; vise od 5 -> OCR samo prvih 5, a u
    polju `note` (i `pages_remaining`) javlja se koliko je preostalo. Tada
    PITAJ korisnika zeli li nastavak i, ako da, pozovi alat ponovno s `pages`
    za sljedeci raspon (npr. pages="6-150").

    Args:
        entry_id: EntryID poruke (iz search_mail / read_mail).
        filename: Ime privitka iz `read_mail` (polje attachment_names),
            case-insensitive. Ako je None, obraduju se SVI privici poruke.
        max_chars: Opcionalno ogranicenje duljine izvucenog teksta po privitku.
        review_offset, review_limit: Stranica Word revizija i komentara (zadano 50).
            Odaberi filename i nastavi s next_review_offset dok ne bude null.
        pages: Raspon stranica za PDF, npr. "6-150", "1-5,8" ili "3". Ako je
            zadan, OCR-aju/citaju se tocno te stranice (bez auto-limita).

    Returns:
        entry_id, attachment_count, attachments[]: svaki s filename, size_bytes,
        kind, text, text_truncated, base64, note, pages_total, pages_processed,
        pages_remaining, ocr_used.
    """
    token, subject, client_id = _identity()
    with timer() as t:
        try:
            _guard_rate()
            entry_id = validate_entry_id(entry_id, SECURITY)
            if filename is not None:
                filename = validate_query(filename, "filename", SECURITY)
            if max_chars is not None:
                try:
                    max_chars = int(max_chars)
                except (TypeError, ValueError):
                    raise ValidationError("max_chars mora biti cijeli broj ili izostavljen.")
                if max_chars < 1:
                    raise ValidationError("max_chars mora biti >= 1 (ili izostavljen za bez limita).")
            if pages is not None:
                pages = str(pages).strip()
                if not re.match(r"^\d+(-\d+)?(\s*,\s*\d+(-\d+)?)*$", pages):
                    raise ValidationError(
                        "pages mora biti oblik npr. '6-150', '1-5,8' ili '3'."
                    )

            result = attachments_mod.extract_attachments(
                entry_id, filename=filename, max_chars=max_chars, pages=pages,
                review_offset=review_offset, review_limit=review_limit,
                store_id=validate_entry_id(store_id, SECURITY) if store_id else None
            )
            atts = result.get("attachments", [])
            total = sum((a.get("size_bytes") or 0) for a in atts)
            AUDIT.log_call(
                "read_attachment",
                {"entry_id": entry_id, "filename": filename, "max_chars": max_chars,
                 "pages": pages, "total_bytes": total},
                token=token, subject=subject, client_id=client_id,
                result_count=len(atts), duration_ms=t.ms,
            )
            return result
        except (ValidationError, RateLimitError) as exc:
            AUDIT.log_call("read_attachment", {"entry_id": entry_id, "filename": filename},
                           token=token, subject=subject, client_id=client_id,
                           status="rejected", error=str(exc), duration_ms=t.ms)
            raise
        except Exception as exc:
            AUDIT.log_call("read_attachment", {"entry_id": entry_id, "filename": filename},
                           token=token, subject=subject, client_id=client_id,
                           status="error", error=str(exc), duration_ms=t.ms)
            raise


@background_tool(mcp, annotations=READONLY)
def get_store_stats() -> list[dict[str, Any]]:
    """Vrati volumen i raspon datuma po store-u (za procjenu opsega)."""
    token, subject, client_id = _identity()
    with timer() as t:
        try:
            _guard_rate()
            stats = outlook_client.get_store_stats()
            AUDIT.log_call("get_store_stats", {}, token=token, subject=subject,
                           client_id=client_id, result_count=len(stats),
                           duration_ms=t.ms)
            return stats
        except (ValidationError, RateLimitError) as exc:
            AUDIT.log_call("get_store_stats", {}, token=token, subject=subject,
                           client_id=client_id, status="rejected",
                           error=str(exc), duration_ms=t.ms)
            raise
        except Exception as exc:
            AUDIT.log_call("get_store_stats", {}, token=token, subject=subject,
                           client_id=client_id, status="error",
                           error=str(exc), duration_ms=t.ms)
            raise


@background_tool(mcp, annotations=ToolAnnotations(
    readOnlyHint=False,      # pise DATOTEKE na disk (mailbox ostaje read-only)
    destructiveHint=True,    # overwrite=True moze prepisati postojecu datoteku
    idempotentHint=False,
    openWorldHint=False,
))
def save_attachments(
    entry_id: str,
    dest_dir: Optional[str] = None,
    filename: Optional[str] = None,
    overwrite: bool = False,
    skip_inline: bool = True,
    store_id: Optional[str] = None,
    ingest: bool = False,
    project: str = "",
    family: str = "",
) -> dict[str, Any]:
    """Spremi izvorne bajtove odabranih privitaka u projektnu mapu. Zadana mapa
    je prvi konfigurirani attachments_export.allowed_roots. filename bira jedan
    privitak, store_id određuje sandučić, a skip_inline preskače slike potpisa.
    Rezultat za svaku datoteku sadrži saved_path, sha256 i reused. Različite
    datoteke istog imena dobivaju redni broj, osim uz izričito overwrite=True.
    Uz ingest=True svaki se spremljeni izvornik unosi u korpus. Provjeri
    complete i ingestion po datoteci. Nedovršeni unos nastavi s lokalnog
    saved_path, uz project i family iz prvog poziva."""
    token, subject, client_id = _identity()
    if dest_dir is None and ATT_EXPORT_ROOTS:
        dest_dir = ATT_EXPORT_ROOTS[0]
    params = {"entry_id": entry_id, "dest_dir": dest_dir, "filename": filename,
              "overwrite": overwrite, "skip_inline": skip_inline}
    with timer() as t:
        try:
            _guard_rate()
            entry_id = validate_entry_id(entry_id, SECURITY)
            if not isinstance(dest_dir, str) or not dest_dir.strip():
                raise ValidationError("dest_dir je obavezan.")
            if len(dest_dir) > 500:
                raise ValidationError("dest_dir predugacak.")
            if filename is not None:
                filename = validate_query(filename, "filename", SECURITY)
            result = attachments_mod.save_attachments_to_dir(
                entry_id, dest_dir, ATT_EXPORT_ROOTS,
                filename=filename, overwrite=bool(overwrite),
                skip_inline=bool(skip_inline),
                store_id=validate_entry_id(store_id, SECURITY) if store_id else None,
            )
            if ingest:
                import docs
                for attachment in result["attachments"]:
                    path = attachment.get("saved_path")
                    if path:
                        try:
                            attachment["ingestion"] = json.loads(docs.ingest_document(
                                path=path, project=project, family=family, origin="mail"))
                        except Exception as exc:
                            attachment["ingestion"] = {"error": type(exc).__name__}
                        ingestion = attachment["ingestion"]
                        details = ingestion.get("stored", ingestion)
                        attachment["ingestion_complete"] = bool(
                            (ingestion.get("stored") or ingestion.get("skipped") == "unchanged")
                            and details.get("extraction_quality") == "complete"
                            and not ingestion.get("recipe_changed")
                            and details.get("status") != "pending_review")
                        if not attachment["ingestion_complete"]:
                            attachment["resume_path"] = path
                result["complete"] = result["complete"] and all(
                    a.get("ingestion_complete", False)
                    for a in result["attachments"])
            total = sum((a.get("size_bytes") or 0) for a in result["attachments"])
            AUDIT.log_call("save_attachments",
                           {**params, "total_bytes": total},
                           token=token, subject=subject, client_id=client_id,
                           result_count=result["saved_count"], duration_ms=t.ms)
            return result
        except (ValidationError, RateLimitError, ValueError) as exc:
            AUDIT.log_call("save_attachments", params, token=token,
                           subject=subject, client_id=client_id,
                           status="rejected", error=str(exc), duration_ms=t.ms)
            raise
        except Exception as exc:
            AUDIT.log_call("save_attachments", params, token=token,
                           subject=subject, client_id=client_id,
                           status="error", error=str(exc), duration_ms=t.ms)
            raise


@background_tool(mcp, annotations=READONLY)
def read_thread(entry_id: str, max_messages: int = 15,
                body_chars: int = 2000, cursor: Optional[str] = None,
                store_id: Optional[str] = None) -> dict[str, Any]:
    """Vrati razgovor kronoloski uz complete i partial_reasons.

    OBAVEZNO prije pisanja nacrta odgovora: daje tko je sto rekao/obecao kroz
    lanac (ukljucivo tvoje poslane odgovore), ne samo zadnju poruku.
    Prije zakljucka o cijelom razgovoru provjeri complete; rezultat moze biti
    skracen ili djelomican zbog greske/fallbacka. Slijedi recovery_hint.

    Args:
        entry_id: EntryID bilo koje poruke iz razgovora.
        max_messages: Najvise poruka (default 15, limit 50); kod ogranicenog
            skeniranja nije zajamceno da su to najnovije poruke cijelog lanca.
        body_chars: Max znakova po poruci (default 2000, limit 10000; 0 = cijelo).
        cursor: Nastavi s next_cursor i istim argumentima; stranice su iz zivog mailboxa.
    """
    token, subject, client_id = _identity()
    params = {"entry_id": entry_id, "max_messages": max_messages,
              "body_chars": body_chars}
    with timer() as t:
        try:
            _guard_rate()
            entry_id = validate_entry_id(entry_id, SECURITY)
            max_messages = max(1, min(int(max_messages), 50))
            body_chars = 0 if body_chars == 0 else max(200, min(int(body_chars), 10000))
            result = threads_mod.get_thread(entry_id, max_messages, body_chars,
                                            cursor=cursor, cursor_owner=repr((subject, client_id)),
                                            **({'store_id': validate_entry_id(store_id, SECURITY)} if store_id else {}))
            AUDIT.log_call("read_thread", params, token=token, subject=subject,
                           client_id=client_id,
                           result_count=result.get("message_count"),
                           duration_ms=t.ms)
            return result
        except (ValidationError, RateLimitError) as exc:
            AUDIT.log_call("read_thread", params, token=token, subject=subject,
                           client_id=client_id, status="rejected",
                           error=str(exc), duration_ms=t.ms)
            raise
        except Exception as exc:
            AUDIT.log_call("read_thread", params, token=token, subject=subject,
                           client_id=client_id, status="error",
                           error=str(exc), duration_ms=t.ms)
            raise


@background_tool(mcp, annotations=READONLY)
def contact_profile(email: str, name_hint: str = "") -> dict[str, Any]:
    """Dosje osobe: statistika dopisivanja (Inbox+Sent) + memorije o osobi.

    Pozovi prije pisanja odgovora nekome: koliko cesto se dopisujete, zadnje
    teme u oba smjera, te sto trajna memorija zna o osobi/instituciji —
    za tocno pogodenu razinu formalnosti i povijesni kontekst.

    Args:
        email: E-mail adresa osobe (ili dio, npr. domena).
        name_hint: Opcionalno ime za bolju identifikaciju posiljatelja.
    """
    token, subject, client_id = _identity()
    params = {"email": email, "name_hint": name_hint}
    with timer() as t:
        try:
            _guard_rate()
            email = validate_query(email, "email", SECURITY) or ""
            if not email.strip():
                raise ValidationError("email je obavezan.")
            if name_hint:
                name_hint = validate_query(name_hint, "name_hint", SECURITY) or ""
            result = threads_mod.get_contact_stats(email, name_hint)
            if ENRICH_ENABLED:
                q = f"{email} {name_hint}".strip()
                mems = enrichment_mod.related_memories(q, limit=6)
                if mems:
                    result["related_memories"] = mems
            AUDIT.log_call("contact_profile", params, token=token, subject=subject,
                           client_id=client_id,
                           result_count=(result.get("received_from", {}).get("count", 0)
                                         + result.get("sent_to", {}).get("count", 0)),
                           duration_ms=t.ms)
            return result
        except (ValidationError, RateLimitError) as exc:
            AUDIT.log_call("contact_profile", params, token=token, subject=subject,
                           client_id=client_id, status="rejected",
                           error=str(exc), duration_ms=t.ms)
            raise
        except Exception as exc:
            AUDIT.log_call("contact_profile", params, token=token, subject=subject,
                           client_id=client_id, status="error",
                           error=str(exc), duration_ms=t.ms)
            raise


# ---------------------------------------------------------------------------
# MCP PROMPTS — gotovi workflow-i konektora
# ---------------------------------------------------------------------------
@mcp.prompt(title="Jutarnja trijaža pošte")
def jutarnja_trijaza(razdoblje: str = "danas") -> str:
    """Kompletan workflow trijaze: novo u posti -> nacrti odgovora u Skice."""
    return (
        f"Napravi trijazu moje poste ({razdoblje}). Redoslijed:\n"
        "1. get_briefing(topic='trijaza poste', task_id=<ID zadatka>) — sacuvaj "
        "session_id; rules_for('mail_search') prije pretrage.\n"
        "2. draft_outcomes(days=7) — sto se dogodilo s proslim nacrtima; ako ima "
        "review_candidates, procitaj stvarnu razliku i review_draft_outcome "
        "oznaci kao style/factual/both/other uz dokaz. Nepoznat ishod nije greska.\n"
        "3. search_mail za nove poruke u Inboxu (date_from = danasnji/juceranji "
        "datum), procijeni koje traze moj odgovor ili spadaju u moj posao.\n"
        "4. Za svaku takvu: read_thread (cijeli razgovor), po potrebi "
        "contact_profile posiljatelja i read_attachment privitaka.\n"
        "5. rules_for('drafting'); sastavi nacrt mojim stilom i spremi ga s create_draft_reply "
        "(NE salji nista). Za tvrdnje provjeri recall pa search_docs i citiraj.\n"
        "6. Na kraju: sazeti pregled — sto je u Skicama, sto trazi moju odluku, "
        "sto je preskoceno i zasto. Zavrsi s log_session(session_id=...)."
    )


@mcp.prompt(title="Priprema odgovora na mail")
def priprema_odgovora(tema_ili_posiljatelj: str) -> str:
    """Pronadi mail i pripremi nacrt odgovora s punim kontekstom."""
    return (
        f"Pripremi odgovor na mail: {tema_ili_posiljatelj}\n"
        "Pocni s get_briefing(task_id=<ID zadatka>), sacuvaj session_id i pozovi "
        "rules_for('mail_search').\n"
        "1. search_mail da ga nades; read_thread za CIJELI razgovor.\n"
        "2. contact_profile posiljatelja (ton + povijest); read_attachment ako "
        "ima privitaka.\n"
        "3. recall/search_docs za relevantno znanje i propise (citiraj izvore).\n"
        "4. rules_for('drafting') i draft_outcomes prije nacrta; "
        "nacrt mojim stilom -> create_draft_reply (u Skice, bez slanja).\n"
        "5. Prikazi mi nacrt i navedi na sto da obratim paznju prije slanja. "
        "Na prirodnom kraju zatvori log_session(session_id=...)."
    )


@mcp.prompt(title="Tjedni pregled kvalitete nacrta")
def tjedni_pregled_kvalitete() -> str:
    """Pregled pouzdano povezanih ishoda i provjerenih ispravaka nacrta."""
    return (
        "Napravi tjedni pregled kvalitete mojih AI nacrta:\n"
        "1. get_briefing(task_id=<ID zadatka>), sacuvaj session_id; "
        "rules_for('drafting'); draft_outcomes(days=14) — verified_quality i velicina uzorka.\n"
        "2. Procitaj review_candidates i stvarni style_diff; review_draft_outcome "
        "oznaci kao style/factual/both/other uz biljesku. Povijesni ili nepoznati "
        "ishodi ne dokazuju kvalitetu niti korisnikovu preferenciju.\n"
        "3. Samo iz provjerenih ispravaka izvedi trajno znanje, provjeri duplikate "
        "i spremi remember s izvorom i session_id. Promjene skilla prvo predlozi; "
        "primjena trazi izricito odobrenje.\n"
        "4. Povezi stvarne ishode i evaluacije s lekcijama; ne zatvaraj ih samo "
        "zato sto je nacrt pregledan.\n"
        "5. Sazmi dokazive rezultate i ogranicenja uzorka; log_session(session_id=...)."
    )


# ---------------------------------------------------------------------------
# NACRTI (Skice) — jedina sposobnost pisanja; NIKAD slanje (vidi drafts.py)
# ---------------------------------------------------------------------------
WRITE_DRAFT = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,   # spremanje nacrta ili dodavanje odabranih privitaka u Skice
    idempotentHint=False,
    openWorldHint=False,
)

_EMAIL_LIST_RE = re.compile(
    r"^[^<>@\s;,]+@[^<>@\s;,]+\.[^<>@\s;,]+([;,]\s*[^<>@\s;,]+@[^<>@\s;,]+\.[^<>@\s;,]+)*$"
)


def _validate_draft_body(body: str) -> str:
    if not isinstance(body, str) or not body.strip():
        raise ValidationError("body je obavezan i ne smije biti prazan.")
    if len(body) > DRAFTS_MAX_BODY:
        raise ValidationError(f"body predugacak (max {DRAFTS_MAX_BODY} znakova).")
    return body


def _validate_recipients(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field_name} je obavezan.")
    v = value.strip()
    if len(v) > 2000:
        raise ValidationError(f"{field_name} predugacak.")
    if not _EMAIL_LIST_RE.match(v):
        raise ValidationError(
            f"{field_name} mora biti e-mail adresa ili lista adresa "
            "odvojenih znakom ';'."
        )
    return v


if DRAFTS_ENABLED:

    @background_tool(mcp, annotations=WRITE_DRAFT)
    def create_draft_reply(
        entry_id: str,
        body: str,
        reply_all: bool = False,
        include_original: bool = True,
        attachments: Optional[list[str]] = None,
        store_id: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Kreiraj NACRT ODGOVORA na postojecu poruku i spremi ga u Skice.

        NIKAD ne salje — nacrt ostaje u Skicama dok ga korisnik ne pregleda i
        rucno posalje iz Outlooka. Naslov dobiva prefiks '[AI nacrt] ' koji
        korisnik uklanja prije slanja. Original se NE mijenja.

        Args:
            entry_id: EntryID poruke na koju se odgovara (iz search_mail/read_mail).
            body: Tekst odgovora (plain text). Napisi CIJELI odgovor, ukljucivo
                pozdrav i potpis korisnika ako ga znas.
            reply_all: True = odgovori svima (Reply All).
            include_original: Ukljuci citat izvorne poruke ispod odgovora.
            store_id: Sandučić iz rezultata pretrage.
            attachments: Apsolutne putanje odabranih datoteka u dopuštenim mapama.
            request_id: Stabilna oznaka za nastavak istog zahtjeva nakon prekida.

        Returns:
            draft_entry_id, to, subject, folder, draft_db_id, note.
        """
        token, subject_id, client_id = _identity()
        params = {"entry_id": entry_id, "reply_all": reply_all,
                  "include_original": include_original, "body_len": len(body or "")}
        with timer() as t:
            try:
                _guard_rate()
                entry_id = validate_entry_id(entry_id, SECURITY)
                body = _validate_draft_body(body)
                result = drafts_mod.create_reply_draft(
                    entry_id, body, reply_all=bool(reply_all),
                    include_original=bool(include_original), attachments=attachments,
                    store_id=validate_entry_id(store_id, SECURITY) if store_id else None,
                    attachment_roots=DRAFT_ATTACHMENT_ROOTS, request_id=request_id,
                    marker=DRAFTS_MARKER, db_path=DRAFTS_DB,
                )
                # Audit BEZ sadrzaja: primatelj + duljina, nikad tekst nacrta.
                AUDIT.log_call("create_draft_reply",
                               {**params, "to": result.get("to")},
                               token=token, subject=subject_id, client_id=client_id,
                               result_count=1, duration_ms=t.ms)
                return result
            except (ValidationError, RateLimitError) as exc:
                AUDIT.log_call("create_draft_reply", params, token=token,
                               subject=subject_id, client_id=client_id,
                               status="rejected", error=str(exc), duration_ms=t.ms)
                raise
            except Exception as exc:
                AUDIT.log_call("create_draft_reply", params, token=token,
                               subject=subject_id, client_id=client_id,
                               status="error", error=str(exc), duration_ms=t.ms)
                raise

    @background_tool(mcp, annotations=WRITE_DRAFT)
    def create_draft(
        to: str,
        subject: str,
        body: str,
        cc: Optional[str] = None,
        attachments: Optional[list[str]] = None,
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Kreiraj NACRT NOVE poruke i spremi ga u Skice. NIKAD ne salje.

        Nacrt ostaje u Skicama dok ga korisnik ne pregleda i rucno posalje iz
        Outlooka. Naslov dobiva prefiks '[AI nacrt] '.

        Args:
            to: Primatelj(i) — e-mail adrese odvojene s ';'.
            subject: Predmet poruke (bez prefiksa; prefiks se dodaje sam).
            body: Tekst poruke (plain text).
            cc: Opcionalno CC — e-mail adrese odvojene s ';'.
            attachments: Apsolutne putanje datoteka u dopuštenim projektnim mapama.
            request_id: Ponovi istu oznaku pri ponovnom pokušaju. Rezultat donosi
                draft_db_id te attachment_status i popis provjerenih privitaka.
        """
        token, subject_id, client_id = _identity()
        params = {"to": to, "cc": cc, "subject_len": len(subject or ""),
                  "body_len": len(body or "")}
        with timer() as t:
            try:
                _guard_rate()
                to = _validate_recipients(to, "to")
                if cc is not None and cc.strip():
                    cc = _validate_recipients(cc, "cc")
                else:
                    cc = None
                if not isinstance(subject, str) or not subject.strip():
                    raise ValidationError("subject je obavezan.")
                if len(subject) > 500:
                    raise ValidationError("subject predugacak (max 500 znakova).")
                body = _validate_draft_body(body)
                result = drafts_mod.create_new_draft(
                    to, subject.strip(), body, cc=cc, attachments=attachments,
                    attachment_roots=DRAFT_ATTACHMENT_ROOTS, request_id=request_id,
                    marker=DRAFTS_MARKER, db_path=DRAFTS_DB,
                )
                AUDIT.log_call("create_draft", params, token=token,
                               subject=subject_id, client_id=client_id,
                               result_count=1, duration_ms=t.ms)
                return result
            except (ValidationError, RateLimitError) as exc:
                AUDIT.log_call("create_draft", params, token=token,
                               subject=subject_id, client_id=client_id,
                               status="rejected", error=str(exc), duration_ms=t.ms)
                raise
            except Exception as exc:
                AUDIT.log_call("create_draft", params, token=token,
                               subject=subject_id, client_id=client_id,
                               status="error", error=str(exc), duration_ms=t.ms)
                raise

    @background_tool(mcp, annotations=WRITE_DRAFT)
    def add_draft_attachments(draft_db_id: int, attachments: list[str]) -> dict[str, Any]:
        """Dodaj odabrane datoteke u neposlani MCP nacrt. Vraća provjereni popis privitaka."""
        token, subject_id, client_id = _identity()
        with timer() as t:
            try:
                _guard_rate()
                result = drafts_mod.add_draft_attachments(draft_db_id, attachments, DRAFT_ATTACHMENT_ROOTS,
                                                         DRAFTS_DB, DRAFTS_MARKER)
                AUDIT.log_call("add_draft_attachments", {"draft_db_id": draft_db_id, "files": len(attachments)},
                               token=token, subject=subject_id, client_id=client_id,
                               status=result.get("attachment_status", "ok"), duration_ms=t.ms)
                return result
            except Exception as exc:
                AUDIT.log_call("add_draft_attachments", {"draft_db_id": draft_db_id}, status="error",
                               error=type(exc).__name__, duration_ms=t.ms)
                raise

    @background_tool(mcp, annotations=WRITE_DRAFT)
    def draft_outcomes(days: int = 30, draft_db_id: Optional[int] = None, refresh: bool = False) -> dict[str, Any]:
        """Provjereni ishodi nacrta i kandidati za pregled izmjena.

        Za svaki nacrt iz zadnjih `days` dana utvrdi ishod: pending (jos u
        Skicama), sent_unchanged (poslan bez izmjena), sent_edited (ureden pa
        poslan), deleted (potvrđeno obrisan), unknown/retry_error/ambiguous.
        Mailbox se SAMO CITA. quality_score je udio neizmijenjenih među
        pouzdano povezanim slanjima; povijesni ishodi i nepoznati statusi
        nisu dokaz kvalitete. review_draft_outcome bilježi stvarnu procjenu
        činjenične ili stilske izmjene; ne zaključuj samo po sličnosti teksta.

        Korisno na pocetku sesije trijaze: pogledaj proslu kvalitetu i lekcije
        (learning-loop) prije pisanja novih nacrta.
        """
        token, subject_id, client_id = _identity()
        with timer() as t:
            try:
                _guard_rate()
                days = max(1, min(int(days), 365))
                result = drafts_mod.check_outcomes(days=days, db_path=DRAFTS_DB, draft_db_id=draft_db_id, refresh=refresh)
                AUDIT.log_call("draft_outcomes", {"days": days, "stats": result.get("stats")},
                               token=token, subject=subject_id, client_id=client_id,
                               result_count=len(result.get("drafts", [])),
                               duration_ms=t.ms)
                return result
            except (ValidationError, RateLimitError) as exc:
                AUDIT.log_call("draft_outcomes", {"days": days}, token=token,
                               subject=subject_id, client_id=client_id,
                               status="rejected", error=str(exc), duration_ms=t.ms)
                raise
            except Exception as exc:
                AUDIT.log_call("draft_outcomes", {"days": days}, token=token,
                               subject=subject_id, client_id=client_id,
                               status="error", error=str(exc), duration_ms=t.ms)
                raise
