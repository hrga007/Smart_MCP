from __future__ import annotations

import functools
import os
import sys
from typing import Any, Callable

# Storage learning-loop core-a MORA biti postavljen PRIJE importa core modula
# (core cita ove env varijable pri importu). Drzimo ga UNUTAR ove mape, pa je
# server samodostatan u JEDNOM folderu (ne treba zasebna MCP_AUTO-LEARNING mapa).
_HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("LEARNING_LOOP_DB", os.path.join(_HERE, "ll-data", "loop.db"))
os.environ.setdefault("LEARNING_LOOP_SKILLS", os.path.join(_HERE, "skills"))
# Dokumentacijski sloj (docs.py): docs.db zavrsava uz loop.db (sibling), a ovo
# je zadani korijen korpusa za scan_documents (nadjacaj env varijablom po zelji).
os.environ.setdefault("LEARNING_LOOP_DOCS_ROOT", os.path.join(_HERE, "knowledge", "corpus"))
os.environ.setdefault("LEARNING_LOOP_DOCS_DB", os.path.join(_HERE, "ll-data", "docs.db"))
os.environ.setdefault("LEARNING_LOOP_EXPORT_ROOT", os.path.join(_HERE, "exports"))

import mail_tools as base
import learning_loop_server as core

# Complete or compensate interrupted, already-authorized skill writes before
# accepting new proposals. Conflicting external edits remain visible for review.
_skill_recovery = core.recover_skill_writes()
if _skill_recovery:
    print(f"[smart_mcp] Skill write recovery: {len(_skill_recovery)} operations", file=sys.stderr)

from mcp.types import ToolAnnotations
from tool_runtime import background_tool
from audit import timer
from security import RateLimitError

mcp = base.mcp
AUDIT = base.AUDIT
RATE = base.RATE

# Polja koja mogu nositi SADRZAJ memorije/skilla — u audit ide samo duljina,
# nikad vrijednost (identifikatori, vrste, idjevi, projekti ostaju radi forenzike).
_REDACT = {
    "content", "context", "citation", "full_content", "old_str", "new_str",
    "case_info", "sweep_report",
    "summary", "lessons", "lesson_targets", "note", "detail", "reason", "changelog",
    "evidence", "observation", "change_ref", "test_case", "review_reason",
    "query", "quote", "source_ref", "source_uri", "assertion", "expected", "actual",
    "due_source_ref", "lesson_metadata", "response_ref", "new_title", "changes", "aliases", "reviewed_pairs",
}


def _audit_params(kwargs: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in kwargs.items():
        if v is None:
            continue
        if k in _REDACT:
            if isinstance(v, str):
                out[k] = f"<redacted:{len(v)} znakova>"
            elif isinstance(v, (list, tuple)):
                out[k] = f"<redacted:{len(v)} stavki>"
            else:
                out[k] = "<redacted>"
        else:
            out[k] = v
    return out


READONLY = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)
WRITE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False
)
DESTRUCTIVE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False
)


def _wrap(core_fn: Callable[..., Any], annotations: ToolAnnotations, **tool_options: Any) -> None:
    """Registriraj core funkciju kao MCP alat uz auth-rate-limit + audit.
    functools.wraps cuva potpis/docstring pa FastMCP generira ispravnu shemu."""

    @functools.wraps(core_fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        token, subject, client_id = base._identity()
        name = core_fn.__name__
        with timer() as t:
            try:
                RATE.check(base._rate_key(subject, client_id))
                result = core_fn(*args, **kwargs)
                AUDIT.log_call(name, _audit_params(kwargs), token=token,
                               subject=subject, client_id=client_id, duration_ms=t.ms)
                return result
            except RateLimitError as exc:
                AUDIT.log_call(name, _audit_params(kwargs), token=token,
                               subject=subject, client_id=client_id, status="rejected",
                               error=str(exc), duration_ms=t.ms)
                raise
            except Exception as exc:
                AUDIT.log_call(name, _audit_params(kwargs), token=token,
                               subject=subject, client_id=client_id, status="error",
                               error=str(exc), duration_ms=t.ms)
                raise

    background_tool(mcp, annotations=annotations, **tool_options)(wrapper)


# --- Registracija learning-loop i docs alata na Outlookovu mcp instancu -----
# Popis se ovdje NE prepisuje rucno: svaki modul sam deklarira svoje alate po
# razini rizika (core.READONLY_TOOLS, docs.WRITE_TOOLS, ...), a ovdje se te
# skupine samo iteriraju. Razvrstavanje po riziku ostaje eksplicitno i rucno,
# ali se mijenja u modulu uz sam alat, pa alat ne moze ispasti iz konektora.
# Docs alati pisu ISKLJUCIVO u docs.db (izvedena baza uz loop.db), nikad u
# Outlook ni u izvornike na disku (scan/ingest izvornike samo CITAJU).
import docs as docs_layer

TOOL_GROUPS = (
    (core.READONLY_TOOLS, READONLY),          # ne mijenjaju stanje
    (core.WRITE_TOOLS, WRITE),                # pisu u SQLite bazu memorije
    (core.DESTRUCTIVE_TOOLS, DESTRUCTIVE),    # pisu datoteke ili soft-brisu zapise
    (docs_layer.READONLY_TOOLS, READONLY),    # citaju docs.db / disk
    (docs_layer.WRITE_TOOLS, WRITE),          # pisu u docs.db
)

for _group, _level in TOOL_GROUPS:
    for _fn in _group:
        _wrap(_fn, _level)

if base.LOCAL_STDIO:
    import evidence_app

    mcp.resource(evidence_app.RESOURCE_URI, name="evidence-panel", title="Otvori dokaz",
                 mime_type=evidence_app.MIME_TYPE, meta=evidence_app.RESOURCE_META)(evidence_app.panel_template)
    _wrap(evidence_app.open_evidence, READONLY, title="Otvori dokaz", meta=evidence_app.TOOL_META)
    _wrap(evidence_app.export_evidence_view, WRITE, title="Spremi lokalni prikaz dokaza")


def review_draft_outcome(draft_id: int, change_kind: str, note: str,
                         memory_ids: list[int] | None = None) -> dict:
    """Record an observed style/factual/both/other correction of a verified draft.

    Inspect the actual edit first. This records local evidence only; it never
    changes Outlook or turns a text diff automatically into a factual rule.
    """
    return base.drafts_mod.review_outcome(draft_id, change_kind, note,
                                         memory_ids=memory_ids, db_path=base.DRAFTS_DB)


_wrap(review_draft_outcome, WRITE)

# Zastita od ispadanja: alat s @mcp.tool(), a bez razine rizika, rusi server pri
# startu (uz jasnu poruku) umjesto da tiho nedostaje u konektoru.
core.check_tool_groups(extra=(*docs_layer.READONLY_TOOLS, *docs_layer.WRITE_TOOLS))
_TOOL_COUNT = sum(len(g) for g, _ in TOOL_GROUPS)
