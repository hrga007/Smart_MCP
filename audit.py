"""
Append-only audit log (brief sec.4.8) — odgovornost i forenzika.

Za svaki poziv alata biljezi: vrijeme, alat, (sanirane) parametre, identitet
(token-id hash, subject, client_id), rezultat (SAMO broj stavki), trajanje, status.

STROGO: u log NIKAD ne ide tijelo poruke, naslovi konkretnih poruka, imena
privitaka ni bilo kakav sadrzaj mailboxa. Logiraju se samo ulazni parametri
poziva (npr. 'subject_contains' upit) i broj vracenih stavki.

Implementacija: thread-safe, JSON Lines, rotacija po velicini. Datoteka se
otvara u append modu; ne brise se i ne prepisuje postojeci sadrzaj.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _token_id(token: Optional[str]) -> Optional[str]:
    if not token:
        return None
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _sanitize_params(params: dict[str, Any]) -> dict[str, Any]:
    """Skrati duge stringove; nikad ne propusti potencijalni sadrzaj poruke."""
    out: dict[str, Any] = {}
    for k, v in params.items():
        if isinstance(v, str):
            out[k] = v if len(v) <= 120 else (v[:120] + "…")
        elif isinstance(v, (int, float, bool)) or v is None:
            out[k] = v
        else:
            out[k] = str(type(v).__name__)
    return out


class AuditLog:
    def __init__(
        self,
        path: str | Path,
        rotate_max_bytes: int = 5 * 1024 * 1024,
        rotate_backups: int = 5,
    ) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._max = rotate_max_bytes
        self._backups = rotate_backups
        self._lock = threading.Lock()

    def _rotate_if_needed(self) -> None:
        try:
            if self._path.exists() and self._path.stat().st_size >= self._max:
                for i in range(self._backups - 1, 0, -1):
                    src = self._path.with_suffix(self._path.suffix + f".{i}")
                    dst = self._path.with_suffix(self._path.suffix + f".{i + 1}")
                    if src.exists():
                        src.replace(dst)
                self._path.replace(self._path.with_suffix(self._path.suffix + ".1"))
        except OSError:
            # Audit ne smije srusiti posluzivanje; tiho nastavi.
            pass

    def _write(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False)
        with self._lock:
            self._rotate_if_needed()
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    def log_call(
        self,
        tool: str,
        params: dict[str, Any],
        *,
        token: Optional[str] = None,
        subject: Optional[str] = None,
        client_id: Optional[str] = None,
        status: str = "ok",
        result_count: Optional[int] = None,
        duration_ms: Optional[float] = None,
        error: Optional[str] = None,
        peer: Optional[str] = None,
    ) -> None:
        record = {
            "ts": _now_iso(),
            "tool": tool,
            "params": _sanitize_params(params),
            "identity": {
                "token_id": _token_id(token),
                "subject": subject,
                "client_id": client_id,
            },
            "peer": peer,
            "status": status,
            "result_count": result_count,
            "duration_ms": round(duration_ms, 1) if duration_ms is not None else None,
            "error": (error[:200] if error else None),
        }
        self._write(record)

    def log_event(self, event: str, **fields: Any) -> None:
        """Genericki sigurnosni dogadaj (npr. consent_fail, revoke_all)."""
        record = {"ts": _now_iso(), "event": event}
        record.update({k: (v[:200] if isinstance(v, str) else v) for k, v in fields.items()})
        self._write(record)


class _Timer:
    """Mjeri proteklo vrijeme. `.ms` je ZIVA vrijednost (proteklo do trenutka
    citanja), pa ispravno radi i kad se cita UNUTAR `with` bloka (npr. u
    audit zapisu prije izlaska iz bloka)."""

    def __init__(self) -> None:
        self._t0 = time.perf_counter()

    def __enter__(self) -> "_Timer":
        self._t0 = time.perf_counter()
        return self

    @property
    def ms(self) -> float:
        return (time.perf_counter() - self._t0) * 1000.0

    def __exit__(self, *exc: Any) -> None:
        pass


def timer() -> _Timer:
    return _Timer()
