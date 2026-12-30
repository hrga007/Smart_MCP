"""
Sigurnosni sloj na razini servera (NEOVISNO o Cloudflareu) — brief sec.4.11/4.9/4.14.

Sadrzi:
  - RateLimiter        : token-bucket ogranicavanje broja poziva po identitetu.
  - validacija ulaza   : clamp max_results, format datuma, duljina upita, putanje.
  - FolderAllowlist    : opcionalni allowlist mapa (default iskljucen — "cijeli
                         mailbox", odluka iz briefa sec.12).

Parametri alata tretiraju se ISKLJUCIVO kao podaci: nista se ne evaluira niti
izvrsava. Validacija odbija nevaljan ulaz urednom greskom (server ne pada).
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Optional


class ValidationError(ValueError):
    """Ulaz nije prosao validaciju (vraca se klijentu kao greska alata)."""


class RateLimitError(RuntimeError):
    """Prekoracen rate limit."""


# ---------------------------------------------------------------------------
@dataclass
class SecurityConfig:
    max_results_cap: int = 200
    max_query_len: int = 256
    max_folder_path_len: int = 512
    rate_limit_per_min: int = 60
    rate_limit_burst: int = 20
    allowlist_enabled: bool = False
    allow: list[str] = field(default_factory=list)


# --- Rate limiting (token bucket) ------------------------------------------
class RateLimiter:
    """Token-bucket po kljucu (identitet tokena / client_id / IP).

    Kapacitet = burst; punjenje = per_min/60 tokena/s.
    """

    def __init__(self, per_min: int, burst: int) -> None:
        self._rate = max(per_min, 1) / 60.0
        self._capacity = float(max(burst, 1))
        self._buckets: dict[str, tuple[float, float]] = {}  # key -> (tokens, ts)
        self._lock = threading.Lock()

    def check(self, key: str) -> None:
        """Potrosi jedan token za `key` ili podigni RateLimitError."""
        now = time.monotonic()
        with self._lock:
            tokens, ts = self._buckets.get(key, (self._capacity, now))
            tokens = min(self._capacity, tokens + (now - ts) * self._rate)
            if tokens < 1.0:
                self._buckets[key] = (tokens, now)
                raise RateLimitError("Prekoracen rate limit. Pokusaj ponovno kasnije.")
            self._buckets[key] = (tokens - 1.0, now)


# --- Validacija ulaza ------------------------------------------------------
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Dozvoljeni znakovi u putanji mape: slova/brojke/razmak i  / \ _ - . @ ' ( )
_FOLDER_RE = re.compile(r"^[\w \-./\\@'()&+]+$", re.UNICODE)


def validate_max_results(value: Optional[int], cfg: SecurityConfig) -> int:
    if value is None:
        return min(100, cfg.max_results_cap)
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise ValidationError("max_results mora biti cijeli broj.")
    if v < 1:
        raise ValidationError("max_results mora biti >= 1.")
    return min(v, cfg.max_results_cap)


def validate_date(value: Optional[str], field_name: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise ValidationError(f"{field_name} mora biti u formatu YYYY-MM-DD.")
    return value


def validate_query(value: Optional[str], field_name: str, cfg: SecurityConfig) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} mora biti tekst.")
    if len(value) > cfg.max_query_len:
        raise ValidationError(
            f"{field_name} predugacak (max {cfg.max_query_len} znakova)."
        )
    return value


def validate_folder_path(value: Optional[str], cfg: SecurityConfig) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError("folder_path mora biti tekst.")
    if len(value) > cfg.max_folder_path_len:
        raise ValidationError("folder_path predugacak.")
    if not _FOLDER_RE.match(value):
        raise ValidationError("folder_path sadrzi nedozvoljene znakove.")
    if ".." in value:
        raise ValidationError("folder_path ne smije sadrzavati '..'.")
    return value


def validate_entry_id(value: str, cfg: SecurityConfig) -> str:
    if not isinstance(value, str) or not value:
        raise ValidationError("entry_id je obavezan.")
    # EntryID je hex string; budi velikodusan ali ogranici duljinu i znakove.
    if len(value) > 512:
        raise ValidationError("entry_id predugacak.")
    if not re.match(r"^[A-Za-z0-9+/=._-]+$", value):
        raise ValidationError("entry_id sadrzi nedozvoljene znakove.")
    return value


# --- Folder allowlist (opcionalno) -----------------------------------------
class FolderAllowlist:
    """Filtrira vidljivost mapa kad je allowlist ukljucen (brief sec.4.9).

    Default: iskljuceno (cijeli mailbox). Kad je ukljuceno, `allow` je lista
    prefiksa putanja (npr. ['Inbox', 'Inbox/Projekti']); mapa je dopustena ako
    je jednaka prefiksu ili pocinje s 'prefix/'.
    """

    def __init__(self, cfg: SecurityConfig) -> None:
        self._enabled = cfg.allowlist_enabled
        self._allow = [a.strip().strip("/").lower() for a in cfg.allow if a.strip()]

    @property
    def enabled(self) -> bool:
        return self._enabled

    def is_allowed(self, folder_path: Optional[str]) -> bool:
        if not self._enabled:
            return True
        if not folder_path:
            return False
        fp = folder_path.strip().strip("/").lower()
        for pref in self._allow:
            if fp == pref or fp.startswith(pref + "/"):
                return True
        return False

    def filter_folders(self, folders: list[dict]) -> list[dict]:
        if not self._enabled:
            return folders
        return [f for f in folders if self.is_allowed(f.get("folder_path"))]

    def filter_results(self, results: list[dict]) -> list[dict]:
        if not self._enabled:
            return results
        return [r for r in results if self.is_allowed(r.get("folder_path"))]

    def require_search_scope(self, folder_path: Optional[str]) -> None:
        """Kad je allowlist aktivan, search MORA imati dopusteni folder_path."""
        if not self._enabled:
            return
        if folder_path is None:
            raise ValidationError(
                "Allowlist mapa je aktivan: navedi folder_path unutar dopustenih mapa."
            )
        if not self.is_allowed(folder_path):
            raise ValidationError("folder_path nije unutar dopustenih mapa (allowlist).")
