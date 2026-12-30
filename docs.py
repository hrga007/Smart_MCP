"""
docs.py — Dokumentacijski sloj (korpus projektne dokumentacije) za learning-loop MCP.

Odvojena SQLite baza (docs.db) uz loop.db:
  documents  — registar dokumenata: family (logički dokument), verzija, hash,
               status current/superseded (isti supersession model kao memories)
  doc_chunks — tekst po poglavljima/stranicama + FTS5 (chunks_fts)

docs.db je IZVEDENA baza — uvijek se može regenerirati iz izvornika na disku.
Izvornici (docx/pdf/…) na disku ostaju arhiv i podloga za isporuke; ovaj sloj
služi pretrazi, doslovnom citiranju („provjeri u izvorniku") i praćenju verzija.

Ekstrakcija teksta: isti stack kao attachments.py (pypdf, python-docx,
openpyxl, PyMuPDF+pytesseract OCR hrv+eng) — svi importi best-effort.

Registracija alata:
  - standalone learning_loop_server.py:
        from docs import register_docs_tools; register_docs_tools(mcp)
  - server_combined.py: _wrap(docs.<alat>, READONLY/WRITE) na zajedničku mcp
    instancu (docs funkcije su gole funkcije, bez vlastite FastMCP instance).

Env:
  LEARNING_LOOP_DOCS_DB    (default: <mapa od LEARNING_LOOP_DB>/docs.db)
  LEARNING_LOOP_DOCS_ROOT  (default korijen korpusa za scan_documents)
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import sqlite3
import threading
from importlib import metadata as import_metadata
from datetime import datetime, timezone
from pathlib import Path

import docs_state

# ----------------------------------------------------------------------------
# Konfiguracija
# ----------------------------------------------------------------------------

SUPPORTED_EXT = {".pdf", ".docx", ".xlsx", ".xlsm", ".pptx", ".md", ".txt", ".html"}
DEFAULT_EXCLUDE_DIRS = {
    "__pycache__", ".git", ".venv",
}
CHUNK_TARGET = 3500   # ciljna veličina chunka (znakova)
OCR_DPI = 200         # isti omjer brzina/točnost kao attachments.py


def _docs_db_path() -> Path:
    p = os.environ.get("LEARNING_LOOP_DOCS_DB", "").strip()
    if p:
        return Path(p).expanduser()
    loop = os.environ.get("LEARNING_LOOP_DB", "").strip()
    if loop:
        return Path(loop).expanduser().parent / "docs.db"
    return Path("~/.learning-loop/docs.db").expanduser()


def _default_root() -> str:
    return os.environ.get("LEARNING_LOOP_DOCS_ROOT", "").strip()


def _corpus_root() -> tuple[Path | None, str | None]:
    """Vrati kanonski dopusteni korijen ili opis konfiguracijske greske."""
    raw = _default_root()
    if not raw:
        return None, "LEARNING_LOOP_DOCS_ROOT nije postavljen"
    root = Path(raw).expanduser().resolve()
    if not root.is_dir():
        return None, f"LEARNING_LOOP_DOCS_ROOT nije postojeca mapa: {root}"
    return root, None


def _path_in_corpus(path: str, *, expect_dir: bool = False) -> tuple[Path | None, str | None]:
    """Resolve path and reject every target outside LEARNING_LOOP_DOCS_ROOT."""
    root, error = _corpus_root()
    if error:
        return None, error
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None, f"putanja je izvan dopustenog korpusa {root}: {candidate}"
    if expect_dir and not candidate.is_dir():
        return None, f"mapa ne postoji: {candidate}"
    return candidate, None


SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id            INTEGER PRIMARY KEY,
    family        TEXT NOT NULL,
    title         TEXT NOT NULL,
    version       TEXT DEFAULT '',
    doc_date      TEXT DEFAULT '',
    source_path   TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    src_size      INTEGER DEFAULT 0,
    src_mtime     TEXT DEFAULT '',
    status        TEXT DEFAULT 'current',     -- current | superseded
    superseded_by INTEGER REFERENCES documents(id),
    project       TEXT DEFAULT '',
    pages         INTEGER DEFAULT 0,
    chars         INTEGER DEFAULT 0,
    note          TEXT DEFAULT '',
    ingested_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_family ON documents(family, status);

CREATE TABLE IF NOT EXISTS doc_chunks (
    id          INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES documents(id),
    seq         INTEGER NOT NULL,
    section_ref TEXT DEFAULT '',
    content     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON doc_chunks(document_id, seq);

-- Tipizirane veze IZMEĐU dokumenata (različitih family). Unutar iste family
-- verzioniranje već pokrivaju documents.status/superseded_by; ovdje su odnosi
-- koje naziv i puni tekst ne mogu izraziti:
--   supersedes   src zamjenjuje dst (novija inačica pod drugim nazivom/mapom)
--   comments_on  src je osvrt/komentar na dst
--   implements   src provodi/razrađuje dst
--   contradicts  src je u koliziji s dst
CREATE TABLE IF NOT EXISTS doc_relations (
    id         INTEGER PRIMARY KEY,
    src        INTEGER NOT NULL REFERENCES documents(id),
    dst        INTEGER NOT NULL REFERENCES documents(id),
    tip        TEXT NOT NULL,
    izvor      TEXT DEFAULT '',       -- 'pravilo:lanac-verzija' | 'rucno' | 'sesija'
    napomena   TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(src, dst, tip)
);
CREATE INDEX IF NOT EXISTS idx_rel_src ON doc_relations(src, tip);
CREATE INDEX IF NOT EXISTS idx_rel_dst ON doc_relations(dst, tip);

-- Upiti u kojima dio termina nije nigdje pogodio. Sirovina za dopunu
-- pojmovnika: predlozi_pojmove() ovo agregira, dodaj_pojam() zatvara petlju.
CREATE TABLE IF NOT EXISTS slabi_upiti (
    id          INTEGER PRIMARY KEY,
    upit        TEXT NOT NULL,
    bez_pogotka TEXT NOT NULL,
    pokrivenost REAL DEFAULT 0,
    ts          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_slabi_ts ON slabi_upiti(ts);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    content, section_ref, content='doc_chunks', content_rowid='id'
);
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON doc_chunks BEGIN
    INSERT INTO chunks_fts(rowid, content, section_ref)
    VALUES (new.id, new.content, new.section_ref);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON doc_chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, content, section_ref)
    VALUES ('delete', old.id, old.content, old.section_ref);
END;
"""


_schema_lock = threading.Lock()


def _db() -> sqlite3.Connection:
    path = _docs_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        if not docs_state.ready(conn):
            with _schema_lock:
                if not docs_state.ready(conn):
                    conn.executescript(SCHEMA)
                    docs_state.migrate(conn)
    except Exception:
        conn.close()
        raise
    return conn


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ----------------------------------------------------------------------------
# Konstrukcija upita (FTS5)
# ----------------------------------------------------------------------------

# Riječi bez sadržajne vrijednosti. U čistom OR upitu one same povuku pola
# korpusa — mjereno: "a" (iz „plana") matcha 74% chunkova — pa ih izbacujemo
# prije nego što upit uopće dođe do FTS-a.
STOPWORDS = {
    "ako", "ali", "bez", "bih", "bio", "biti", "bilo", "bude", "cu", "da",
    "dali", "do", "dok", "ga", "god", "iako", "ih", "ili", "ima", "imati",
    "iz", "izmedu", "između", "ja", "je", "jer", "jedan", "ju", "kad", "kada",
    "kako", "kao",
    "koja", "koje", "koji", "kojih", "kojim", "koju", "kod", "koliko", "li",
    "me", "mi", "moze", "može", "mogu", "mozemo", "možemo", "mora", "moraju",
    "moramo", "morati", "imamo", "imaju", "postoji", "postoje", "vezano",
    "na", "nad", "nakon", "nam", "nas",
    "ne", "nego", "neka", "neki", "nema", "ni", "nije", "njih", "no", "od",
    "oko", "on", "ona", "onaj", "ono", "opet", "ova", "ovaj", "ove", "ovo",
    "pa", "po", "pod", "pored", "prema", "pri", "preko", "prije", "protiv",
    "radi", "sa", "sam", "samo", "se", "si", "smo", "ste", "sto", "što",
    "su", "sve", "svi", "svoj", "ta", "taj", "tako", "te", "ti", "to",
    "treba", "tu", "uz", "vec", "već", "vise", "više", "za", "zar", "zbog",
    # --- engleski: korpus je 78% na engleskom, a popis je dosad imao 11 rijeci ---
    "a", "an", "the", "and", "or", "but", "if", "then", "than", "so", "because",
    "of", "to", "in", "on", "at", "by", "for", "from", "with", "without",
    "into", "onto", "over", "under", "above", "below", "between", "among",
    "during", "before", "after", "within", "through", "across", "about",
    "is", "are", "was", "were", "be", "been", "being", "am",
    "has", "have", "had", "having", "do", "does", "did", "doing", "done",
    "will", "would", "shall", "should", "can", "could", "may", "might", "must",
    "this", "that", "these", "those", "such", "same", "other", "another",
    "it", "its", "they", "them", "their", "we", "our", "us", "you", "your",
    "he", "she", "his", "her", "who", "whom", "whose", "which", "what",
    "when", "where", "why", "how", "there", "here",
    "all", "any", "both", "each", "every", "some", "no", "not", "only",
    "more", "most", "much", "many", "less", "least", "very", "also", "however",
    "e.g", "eg", "i.e", "ie", "etc", "vs",
    # Upitne zamjenice, pomocni glagoli i prijedlozi koji su
    # nedostajali. Bez njih su ulazili u OR-upit kao ravnopravni pojmovi.
    "tko", "gdje", "zasto", "zašto", "cemu", "čemu", "kome", "koga",
    "ciji", "čiji", "jesu", "jesam", "jeste", "bila", "bile", "bili", "budu",
    "će", "cemo", "ćemo", "ces", "ćeš", "cete", "ćete", "ću",
    "nismo", "niste", "nisam", "nisi",
    "osim", "unutar", "izvan", "ispod", "iznad", "iza", "ispred",
    "tijekom", "putem", "odnosno", "tj", "npr", "itd",
    "svaki", "svaka", "svako", "ovim", "tom", "toj", "tih", "tome",
    "njemu", "njoj", "njima", "vas", "vam", "mu", "joj", "im",
}

# Akronimi i oznake koji se NE filtriraju, ma sto pisalo u STOPWORDS. Provjera
# je osjetljiva na velika slova: "IT" je informatika i Italija, "it" je engleska
# zamjenica; "CE" je oznaka sukladnosti, "ce" je pomocni glagol; "SE" je Svedska,
# "se" je hrvatska povratna zamjenica. Bez ovoga bi dodavanje engleskih i
# hrvatskih stop-rijeci pojelo dvoslovne oznake koje u ovoj domeni nose najvise
# signala — sifre drzava clanica i kratice tijela.
DRZAVE = {
    "AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES", "FI", "FR", "GR",
    "HR", "HU", "IE", "IS", "IT", "LI", "LT", "LU", "LV", "MT", "NL", "NO",
    "PL", "PT", "RO", "SE", "SI", "SK", "UK", "US", "EU", "EEA",
}
AKRONIMI = DRZAVE | {"IT", "AI", "HR", "ID", "PR", "UX", "QA", "CE", "API", "KPI"}
POPRECNI_PROJEKTI = ("shared",)
PRAVILA_PROJEKTA: tuple[tuple[str, str], ...] = ()


def pretpostavi_project(family: str) -> str:
    """Projekt iz naziva dokumenta; prazno kad nijedno pravilo ne hvata.
    Radije ništa nego krivo — kriva oznaka SKRIVA dokument iz filtrirane
    pretrage, a prazna ga samo ne grupira."""
    f = (family or "").lower()
    for uzorak, slug in PRAVILA_PROJEKTA:
        if re.search(uzorak, f):
            return slug
    return ""


def _filtar_projekta(project: str, alias: str = "") -> tuple[str, list]:
    """SQL uvjet za filtar po projektu, uz automatsko uključivanje poprečnih.

    Koristi ga PRETRAGA (search_docs): kod dohvata gradiva propis mora biti
    nađen i kad filtriraš po nekoj drugoj temi. list_documents ga NAMJERNO ne
    koristi — inventar pita što projektu pripada, a ne što mu je dostupno."""
    p = (project or "").strip().lower()
    if not p:
        return "", []
    stupac = f"{alias}.project" if alias else "project"
    slugovi = [p] if p in POPRECNI_PROJEKTI else [p, *POPRECNI_PROJEKTI]
    marks = ','.join('?' * len(slugovi))
    owner = f"{alias}.id" if alias else "documents.id"
    return (f" AND ({stupac} IN ({marks}) OR EXISTS (SELECT 1 FROM document_sources ps "
            f"WHERE ps.document_id={owner} AND ps.project IN ({marks})))", slugovi + slugovi)


# Iznad ovog udjela korpusa termin ništa ne razlikuje — tretira se kao šum.
_DF_PRAG = 0.35
# Koliko chunkova najviše povlačimo u re-rangiranje.
_MAX_KANDIDATA = 800


def _tokeni(query: str) -> list[str]:
    """Sadržajni tokeni upita: bez stop-riječi, bez jednoslovnih ostataka."""
    out: list[str] = []
    vidjeno: set[str] = set()
    for t in re.findall(r"\b(?:[A-Za-z]+\d+[A-Za-z0-9]*[/.-][A-Za-z0-9./-]+|\d{4}/\d+|[A-Z]{2,}[-.]\d+(?:\.\d+)*)\b|[\wĀ-ſ]+", query, re.UNICODE):
        n = t.lower()
        if t.upper() == t and t in AKRONIMI:      # "SE" (Svedska) da, "se" ne
            if n in vidjeno:
                continue
            vidjeno.add(n)
            out.append(t)
            continue
        if (len(t) < 2 and not t.isdigit()) or n in STOPWORDS or n in vidjeno:
            continue
        vidjeno.add(n)
        out.append(t)
    # Preserve identifiers, acronyms and quoted terms wherever they occur. Keep
    # short historical queries identical and bound long queries to 16 groups.
    if len(out) <= 10:
        return out
    quoted = {t.casefold() for phrase in re.findall(r'"([^"\n]+)"', query)
              for t in re.findall(r'\w+', phrase)}
    priority = [t for t in out if t.casefold() in quoted or t.isupper()
                or any(c.isdigit() for c in t)]
    selected = list(dict.fromkeys(priority + out))[:16]
    return [t for t in out if t in selected]


def _stem(t: str) -> str:
    """Blagi hrvatski stem. Akronimi i oznake s brojkama ostaju netaknuti —
    'KPI', 'SKU', 'API', '2048', '119' nose najviše signala i ne smiju se rezati."""
    if t.isupper() or any(c.isdigit() for c in t):
        return t
    if len(t) >= 7:
        return t[:-2]
    if len(t) >= 5:
        return t[:-1]
    return t


# Bilingual search expands stems in both directions. Users can extend this glossary.
SINONIMI: dict[str, tuple[str, ...]] = {
    "komenta": ("comment", "review", "remark"),
    "primjedb": ("comment", "remark", "objection", "review"),
    "misljen": ("opinion",), "mišljen": ("opinion",),
    "zahtjev": ("requirement", "request"),
    "shem": ("scheme",),
    "odredb": ("provision", "article"),
    "prekrsaj": ("offence", "penalty", "sanction"),
    "prekršaj": ("offence", "penalty", "sanction"),
    "nadzor": ("supervis", "oversight"),
    "tijel": ("body", "authority"),
    "kljuc": ("key",), "ključ": ("key",),
    "potpis": ("signature", "signing"),
    "izdavatelj": ("issuer", "issuing"),
    "provjer": ("verif", "validation", "check"),
    "punoljetn": ("age", "adult", "majority"),
    "nesukladn": ("conformity", "discrepanc", "deviation"),
    "verzij": ("version",),
    "promijen": ("change", "diff", "amend"),
    "promjen": ("change", "diff", "amend"),
    "arhitektur": ("architecture",),
    "sigurnos": ("security",),
    "certifikacij": ("certification",),
    "raspored": ("schedule",), "troš": ("cost",), "tros": ("cost",),
    "narudzb": ("order",), "budzet": ("budget",), "rok": ("deadline",),
    "korisni": ("user",),
    "obavijes": ("notification",), "notifikacij": ("notification",),
    "integracij": ("integration",),
    "nabav": ("procurement", "tender"),
    "ponud": ("offer", "bid", "tender"),
    "zalb": ("appeal", "complaint"), "žalb": ("appeal", "complaint"),
    "bodovanj": ("scoring", "evaluation"),
    "strucnjak": ("expert",), "stručnjak": ("expert",),
    "europsk": ("european",),
    "komisij": ("commission",),
    "ugovor": ("contract", "agreement"),
    "zapisnik": ("minutes", "record"),
    "dopis": ("letter",),
    "analiz": ("analysis", "gap"),
    "pokriven": ("coverage",),
    "uput": ("guidance", "instruction"),
    "izvjes": ("report",), "izvješ": ("report",),
    "pogres": ("error", "incident"), "pogreš": ("error", "incident"),
}
# Gornja karta je samo jezgra/fallback. Mjerodavan je vanjski pojmovnik
# (ll-data/pojmovnik.json) koji se gradi s scripts/izgradi_pojmovnik.py i
# nadopunjuje alatom dodaj_pojam() — da širenje rječnika ne traži izmjenu koda.
_KARTA_CACHE: dict = {"mtime": None, "hr_en": {}, "en_hr": {}}

# Nazivi datoteka u korpusu su preslovljeni bez dijakritike
# ("misljenje nadzornog tijela"), a upit je pisan s njom — pa svaki termin
# nosi i verziju bez dijakritike.
_DIJAKRITIKA = str.maketrans("čćžšđČĆŽŠĐ", "cczsdCCZSD")


def _bez_dijakritike(s: str) -> str:
    return s.translate(_DIJAKRITIKA)


def _pojmovnik_path() -> Path:
    return _docs_db_path().parent / "pojmovnik.json"


def _karte() -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """(hr→en, en→hr), spojeno iz jezgre i vanjskog pojmovnika. Cache po mtime."""
    p = _pojmovnik_path()
    try:
        mt = p.stat().st_mtime
    except OSError:
        mt = 0.0
    if _KARTA_CACHE["mtime"] != mt:
        hr_en = {k.lower(): tuple(v) for k, v in SINONIMI.items()}
        if mt:
            try:
                vanjski = json.loads(p.read_text("utf-8")).get("pojmovi", {})
                for k, v in vanjski.items():
                    k = k.lower()
                    hr_en[k] = tuple(dict.fromkeys(hr_en.get(k, ()) + tuple(v)))
            except (OSError, ValueError, TypeError):
                pass  # neispravan pojmovnik ne smije srušiti pretragu
        en_hr: dict[str, tuple[str, ...]] = {}
        for hr, ens in hr_en.items():
            for e in ens:
                en_hr[e] = en_hr.get(e, ()) + (hr,)
        _KARTA_CACHE.update({"mtime": mt, "hr_en": hr_en, "en_hr": en_hr})
    return _KARTA_CACHE["hr_en"], _KARTA_CACHE["en_hr"]


def _varijante(t: str) -> list[str]:
    """Stem tokena + istoznačnice iz oba smjera. Sve se traži kao prefiks."""
    s = _stem(t)
    n = s.lower()
    var = [s]
    SINONIMI_HR, _SIN_OBRNUTO = _karte()

    def _slaze(kljuc: str) -> bool:
        # Stem je već skraćen ("zahtjevi" → "zahtje"), pa ključ rječnika
        # ("zahtjev") treba pogoditi i kad je duži od stema, i obrnuto.
        return n.startswith(kljuc) or (len(n) >= 4 and kljuc.startswith(n))

    for hr, en in SINONIMI_HR.items():
        if _slaze(hr):
            var.extend(en)
    for en, hrs in _SIN_OBRNUTO.items():
        if _slaze(en):
            var.extend(hrs)
    var.extend([_bez_dijakritike(v) for v in list(var)])
    vidjeno: set[str] = set()
    return [v for v in var if not (v.lower() in vidjeno or vidjeno.add(v.lower()))]


def _izraz(t: str) -> str:
    """FTS5 izraz za jedan token: grupa (stem OR istoznačnice)."""
    s = _stem(t)
    dijelovi = [f'"{s}"*' if s != t else f'"{t}"']
    dijelovi += [f'"{v}"*' for v in _varijante(t)[1:]]
    return dijelovi[0] if len(dijelovi) == 1 else "(" + " OR ".join(dijelovi) + ")"


def _fts_escape(query: str) -> str:
    """OR nad sadržajnim terminima. Zadržano za pozive izvan search_docs."""
    return " OR ".join(_izraz(t) for t in _tokeni(query)) or '""'


def _df(conn: sqlite3.Connection, izraz: str) -> int:
    """Koliko chunkova zadovoljava izraz (document frequency)."""
    try:
        return conn.execute(
            "SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH ?", (izraz,)
        ).fetchone()[0]
    except sqlite3.OperationalError:
        return 0


def _isjecak(sadrzaj: str, stemovi: list[str], sirina: int = 300) -> str:
    """Isječak oko prvog pogotka, s » « oznakama (zamjena za FTS snippet())."""
    nisko = sadrzaj.lower()
    poz = min((nisko.find(s) for s in stemovi if s and s in nisko), default=-1)
    if poz < 0:
        isj, lijevo, desno = sadrzaj[:sirina], False, len(sadrzaj) > sirina
    else:
        a = max(0, poz - sirina // 3)
        b = min(len(sadrzaj), poz + sirina)
        isj, lijevo, desno = sadrzaj[a:b], a > 0, b < len(sadrzaj)
    isj = re.sub(r"\s+", " ", isj).strip()
    for s in sorted({x for x in stemovi if x}, key=len, reverse=True)[:6]:
        isj = re.sub(f"({re.escape(s)}[\\wĀ-ſ]*)", r"»\1«", isj, count=1, flags=re.IGNORECASE)
    return ("… " if lijevo else "") + isj + (" …" if desno else "")


def _sha256(path: Path) -> str:
    return _source_sha256(path)[:32]  # preserve historical content_hash values


def _source_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


_VER_RX = re.compile(
    r"(?i)\b(v(?:er)?\.?\s?\d+(?:[._]\d+)*[a-z]?|\d+\.\d+(?:\.\d+)*|20\d{2}-\d{2}(?:-\d{2})?)\b"
)
_NOISE_RX = re.compile(r"(?i)\b(final|draft|clean|copy|kona[cč]n[oa]?|radn[oa]|prijevod)\b")


def _auto_family_version(p: Path) -> tuple[str, str]:
    """Family = <mapa>/<ime bez verzijskih tokena>; version = prvi verzijski token.
    Time dvije verzije istog dokumenta u istoj mapi završe u istoj family."""
    stem = p.stem
    m = _VER_RX.search(stem)
    version = m.group(0).strip() if m else ""
    base = _NOISE_RX.sub(" ", _VER_RX.sub(" ", stem))
    slug = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    if not slug:
        slug = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-") or "dokument"
    parent = re.sub(r"[^a-z0-9]+", "-", p.parent.name.lower()).strip("-")
    fam = f"{parent}/{slug}" if parent else slug
    return fam[:150], version


# ----------------------------------------------------------------------------
# Ekstrakcija teksta (best-effort importi; stack kao attachments.py)
# ----------------------------------------------------------------------------

def _ocr_pdf(path: Path, page_limit: int,
             page_numbers: list[int] | None = None) -> list[tuple[str, str]]:
    """OCR skeniranog PDF-a: PyMuPDF render + pytesseract (hrv+eng ako postoji
    lokalni ocr_tessdata). Vraća [(section_ref, text)] za prvih page_limit str."""
    try:
        import fitz  # PyMuPDF
        import pytesseract
        from PIL import Image
        import io as _io
        import shutil as _shutil
    except Exception:
        return []
    if not _shutil.which("tesseract"):
        for cand in (r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                     r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"):
            if Path(cand).exists():
                pytesseract.pytesseract.tesseract_cmd = cand
                break
        else:
            return []
    tess = Path(__file__).resolve().parent / "ocr_tessdata"
    lang = "hrv+eng" if (tess / "hrv.traineddata").exists() else "eng"
    # pytesseract keeps quotes when splitting Windows command arguments, so a
    # quoted --tessdata-dir becomes a nonexistent path. Match attachments.py:
    # this process uses one corpus and one local language-data directory.
    if tess.exists():
        os.environ["TESSDATA_PREFIX"] = str(tess)
    config = ""
    out: list[tuple[str, str]] = []
    try:
        doc = fitz.open(str(path))
    except Exception:
        return []
    try:
        selected = page_numbers if page_numbers is not None else list(range(1, doc.page_count + 1))
        for page_number in selected[:page_limit]:
            if not 1 <= page_number <= doc.page_count:
                continue
            i = page_number - 1
            try:
                pix = doc[i].get_pixmap(dpi=OCR_DPI)
                with Image.open(_io.BytesIO(pix.tobytes("png"))) as im:
                    txt = pytesseract.image_to_string(im, lang=lang, config=config).strip()
                if txt:
                    out.append((f"str. {i + 1} (OCR)", txt))
            except Exception:
                continue
    finally:
        doc.close()
    return out


def _extract_pdf(path: Path, ocr: bool, ocr_max_pages: int) -> tuple[list[tuple[str, str]], str, int]:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    total = len(reader.pages)
    out: list[tuple[str, str]] = []
    empty: list[int] = []
    for i, page in enumerate(reader.pages, 1):
        try:
            t = (page.extract_text() or "").strip()
        except Exception:
            t = ""
        if t:
            out.append((f"str. {i}", t))
        else:
            empty.append(i)
    note = ""
    if empty and ocr:
        # Native text is preserved. OCR budget applies only to missing pages,
        # including missing pages late in a mixed text/scanned document.
        recovered = _ocr_pdf(path, max(1, ocr_max_pages), page_numbers=empty)
        out.extend(recovered)
        out.sort(key=lambda item: int(re.search(r"\d+", item[0]).group()))
        remaining = total - len(out)
        note = f"OCR: oporavljeno {len(recovered)}/{len(empty)} praznih stranica."
        if remaining:
            note += f" Nedostaje {remaining}/{total}; pregledaj pokrivenost prije reprocess=True."
    elif empty:
        note = f"{len(empty)}/{total} str. bez teksta; za ciljanu OCR obradu koristi ocr=True, reprocess=True."
    return out, note, total


def _extract_docx(path: Path) -> tuple[list[tuple[str, str]], str]:
    import word_review
    review = word_review.read(path)
    return review.corpus_sections(), review.note


def _extract_xlsx(path: Path) -> tuple[list[tuple[str, str]], str]:
    from openpyxl import load_workbook

    wb = load_workbook(str(path), read_only=True, data_only=True)
    out: list[tuple[str, str]] = []
    for ws in wb.worksheets:
        lines: list[str] = []
        for row in ws.iter_rows(values_only=True):
            if row is None:
                continue
            cells = ["" if v is None else str(v) for v in row]
            if any(c != "" for c in cells):
                lines.append("\t".join(cells))
        if lines:
            out.append((f"list: {ws.title}", "\n".join(lines)))
    try:
        wb.close()
    except Exception:
        pass
    return out, ""


def _extract_pptx(path: Path) -> tuple[list[tuple[str, str]], str]:
    try:
        from pptx import Presentation
    except Exception:
        return [], "python-pptx nije instaliran — .pptx preskočen (pip install python-pptx u .venv)."
    prs = Presentation(str(path))
    out: list[tuple[str, str]] = []
    for i, slide in enumerate(prs.slides, 1):
        texts: list[str] = []
        for shape in slide.shapes:
            try:
                if shape.has_text_frame:
                    t = shape.text_frame.text.strip()
                    if t:
                        texts.append(t)
                if getattr(shape, "has_table", False) and shape.has_table:
                    for row in shape.table.rows:
                        cells = [c.text.strip() for c in row.cells]
                        if any(cells):
                            texts.append("\t".join(cells))
            except Exception:
                continue
        try:
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                nt = slide.notes_slide.notes_text_frame.text.strip()
                if nt:
                    texts.append("[bilješke] " + nt)
        except Exception:
            pass
        if texts:
            out.append((f"slajd {i}", "\n".join(texts)))
    return out, ""


def _extract_textfile(path: Path) -> tuple[list[tuple[str, str]], str]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix.lower() == ".html":
        raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
        raw = re.sub(r"(?s)<[^>]+>", " ", raw)
        raw = re.sub(r"[ \t]{2,}", " ", raw)
    sections: list[tuple[str, list[str]]] = [("", [])]
    for ln in raw.splitlines():
        m = re.match(r"^(#{1,2})\s+(.+)", ln)
        if m:
            sections.append((m.group(2).strip()[:150], [ln]))
        else:
            sections[-1][1].append(ln)
    chunks = [(ref, "\n".join(ls).strip()) for ref, ls in sections
              if any(s.strip() for s in ls)]
    return chunks, ""


def _postprocess(chunks: list[tuple[str, str]], merge_small: bool) -> list[tuple[str, str]]:
    """Velike sekcije podijeli (~CHUNK_TARGET), male (osim PDF str.) zalijepi."""
    split: list[tuple[str, str]] = []
    for ref, text in chunks:
        text = text.strip()
        if not text:
            continue
        if len(text) <= CHUNK_TARGET * 1.7:
            split.append((ref, text))
            continue
        paras = text.split("\n")
        buf: list[str] = []
        size = 0
        pieces: list[str] = []
        for para in paras:
            if size + len(para) > CHUNK_TARGET and buf:
                pieces.append("\n".join(buf))
                buf, size = [], 0
            buf.append(para)
            size += len(para) + 1
        if buf:
            pieces.append("\n".join(buf))
        for i, piece in enumerate(pieces, 1):
            r = f"{ref} ({i}/{len(pieces)})" if len(pieces) > 1 and ref else ref
            split.append((r, piece))
    if not merge_small:
        return split
    # Lijepi SAMO bezimene nastavke (ref == "") na prethodni chunk — sekcije s
    # naslovom ostaju zasebne bez obzira na veličinu (čuva section-level diff).
    merged: list[list] = []
    for ref, text in split:
        if merged and not ref and len(merged[-1][1]) + len(text) <= CHUNK_TARGET * 2:
            merged[-1][1] = merged[-1][1] + "\n\n" + text
        else:
            merged.append([ref or "", text])
    return [(r, t) for r, t in merged]


def _extract(path: Path, ocr: bool, ocr_max_pages: int) -> tuple[list[tuple[str, str]], str, int]:
    ext = path.suffix.lower()
    if ext == ".pdf":
        raw, note, pages = _extract_pdf(path, ocr, ocr_max_pages)
        return _postprocess(raw, merge_small=False), note, pages
    if ext == ".docx":
        raw, note = _extract_docx(path)
    elif ext in (".xlsx", ".xlsm"):
        raw, note = _extract_xlsx(path)
    elif ext == ".pptx":
        raw, note = _extract_pptx(path)
    else:
        raw, note = _extract_textfile(path)
    return _postprocess(raw, merge_small=True), note, 0


# ----------------------------------------------------------------------------
# MCP alati (gole funkcije; registracija na dnu)
# ----------------------------------------------------------------------------

def _extraction_recipe(ext: str, ocr: bool, page_limit: int) -> tuple[str, str]:
    packages = {".pdf": ("pypdf", "PyMuPDF", "pytesseract"), ".docx": ("lxml",),
                ".xlsx": ("openpyxl",), ".xlsm": ("openpyxl",), ".pptx": ("python-pptx",)}
    versions = {}
    for package in packages.get(ext, ()):
        try:
            versions[package] = import_metadata.version(package)
        except import_metadata.PackageNotFoundError:
            versions[package] = "unavailable"
    recipe = {"extractor": docs_state.EXTRACTOR_VERSION, "extension": ext,
              "chunk_target": CHUNK_TARGET, "packages": versions}
    if ext == ".docx":
        recipe["word_review"] = 1
    if ext == ".pdf":
        recipe.update(ocr=ocr, ocr_max_pages=page_limit, ocr_dpi=OCR_DPI)
    raw = json.dumps(recipe, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(raw.encode()).hexdigest(), raw


def _page_coverage(chunks, pages: int, ext: str, note: str = "") -> dict:
    if ext == '.docx' and note:
        return {'applicable': True, 'sections': len(chunks), 'quality': 'partial', 'issue': note}
    if ext != ".pdf":
        return {"applicable": False, "sections": len(chunks), "quality": "complete" if chunks else "failed"}
    covered, ocr_pages = set(), set()
    for ref, _ in chunks:
        match = re.match(r"str\.\s*(\d+)", ref or "")
        if match:
            number = int(match[1])
            covered.add(number)
            if "OCR" in ref:
                ocr_pages.add(number)
    missing = sorted(set(range(1, pages + 1)) - covered)
    return {"applicable": True, "total_pages": pages, "covered_pages": len(covered),
            "missing_pages": missing, "missing_count": len(missing),
            "ocr_pages": sorted(ocr_pages), "quality": "complete" if pages and not missing else "partial"}


def _activation_decision(candidate: dict, current: list, activation: str,
                         reprocessed_id: int | None) -> tuple[str, int | None, str]:
    if activation == "archive":
        return "archived", None, "explicit_archive"
    if candidate["extraction_quality"] != "complete":
        return "pending_review", None, "incomplete_extraction"
    if not current:
        return "current", None, "first_complete_edition"
    if len(current) != 1:
        return "pending_review", None, "multiple_current_editions_require_review"
    old = current[0]
    if (reprocessed_id == old["id"] and candidate["content_hash"] == old["content_hash"]
            and candidate["version"] == old["version"] and candidate["doc_date"] == old["doc_date"]):
        return "current", None, "same_edition_complete_reprocessing"
    ordering, reason = docs_state.chronology(candidate, old)
    if ordering == "newer":
        return "current", None, reason
    if ordering == "older":
        return "superseded", old["id"], reason
    return "pending_review", None, reason


def _ingest_rejection(path: Path, reason: str, message: str, origin: str, state: str = "failed") -> str:
    """Record failures only for paths already validated inside the corpus."""
    conn = _db()
    try:
        attempt_id = docs_state.attempt(conn, str(path), "", "", None, state, reason,
                                        {"error": message}, origin)
        conn.commit()
        return json.dumps({"error": message, "review_id": attempt_id}, ensure_ascii=False)
    finally:
        conn.close()


def ingest_document(path: str, family: str = "", version: str = "", title: str = "",
                    project: str = "", doc_date: str = "", ocr: bool = False,
                    ocr_max_pages: int = 20, reprocess: bool = False,
                    force: bool = False, activation: str = "auto",
                    date_verified: bool = False, version_verified: bool = False,
                    origin: str = "user", retry_reason: str = "") -> str:
    """Indeksiraj izvor unutar korpusa i očuvaj sve prethodne inačice/odjeljke.

    activation=auto aktivira prvi potpuni dokument ili dokazano noviju inačicu;
    archive samo pohranjuje, activate također zahtijeva provjerljivu kronologiju.
    doc_date/version potvrdi date_verified/version_verified samo nakon provjere
    izvora. Datum datoteke nikad nije dokaz aktualnosti. Nepotpuni/nejasni unosi
    idu u ingestion_queue. reprocess=True (force je alias) izričito ponovno
    obrađuje isti sadržaj novim OCR parametrima/ekstraktorom; stari odjeljci ostaju.
    ocr=True obrađuje samo stranice bez teksta, do ocr_max_pages. Nema automatskog
    ponavljanja neuspjelih unosa. retry_reason bilježi zašto se obrada ponavlja.
    """
    activation = activation.strip().lower()
    if activation not in {"auto", "archive", "activate"}:
        return json.dumps({"error": "activation mora biti auto, archive ili activate"}, ensure_ascii=False)
    if date_verified and not doc_date.strip():
        return json.dumps({"error": "date_verified zahtijeva izričit doc_date"}, ensure_ascii=False)
    if version_verified and not version.strip():
        return json.dumps({"error": "version_verified zahtijeva izričit version"}, ensure_ascii=False)
    if doc_date.strip():
        canonical_date = docs_state.normalize_date(doc_date)
        if not canonical_date:
            return json.dumps({"error": "doc_date mora biti datum YYYY-MM-DD"}, ensure_ascii=False)
        doc_date = canonical_date
    p, path_error = _path_in_corpus(path)
    if path_error:
        return json.dumps({"error": path_error}, ensure_ascii=False)
    assert p is not None
    if not p.exists() or not p.is_file():
        return _ingest_rejection(p, "missing_source", f"datoteka ne postoji: {p}", origin)
    if p.name.startswith("~$"):
        return _ingest_rejection(p, "temporary_office_file", "privremena Office datoteka (~$) — preskoči", origin, "skipped")
    ext = p.suffix.lower()
    if ext not in SUPPORTED_EXT:
        return _ingest_rejection(p, "unsupported_format", f"nepodržan tip {ext}; podržano: {sorted(SUPPORTED_EXT)}", origin, "skipped")
    reprocess = bool(reprocess or force)
    ocr_max_pages = max(1, min(int(ocr_max_pages), 2000))
    try:
        digest_full = _source_sha256(p)
        st = p.stat()
    except OSError as exc:
        return _ingest_rejection(p, "unreadable_source", str(exc), origin)
    digest = digest_full[:32]
    norm = str(p.resolve())
    recipe_hash, recipe_json = _extraction_recipe(ext, ocr, ocr_max_pages)
    conn = _db()
    try:
        dup = conn.execute("SELECT * FROM documents WHERE content_hash=? ORDER BY status='current' DESC,id DESC LIMIT 1",
                           (digest,)).fetchone()
        auto_fam, auto_ver = _auto_family_version(p)
        fam = (family.strip() or (dup["family"] if dup else auto_fam)).lower()
        ver = version.strip() or (dup["version"] if dup else auto_ver)
        ttl = title.strip() or (dup["title"] if dup else p.stem)
        proj = project.strip().lower() or (dup["project"] if dup else pretpostavi_project(fam))
        if dup and not reprocess:
            docs_state.source_alias(conn, dup["id"], norm, digest, st,
                                    family.strip().lower() or auto_fam, title.strip() or p.stem, proj, origin)
            recipe_changed = dup["extraction_recipe_hash"] != recipe_hash
            needs_review = dup["extraction_quality"] == "partial" or dup["status"] == "pending_review"
            # A new parser alone is not a command to retry everything. Record
            # the recipe difference and require an explicit targeted reprocess.
            attempt_id = docs_state.attempt(conn, norm, digest, recipe_hash, dup["id"],
                "skipped" if needs_review else "unchanged", "identical_content",
                {"recipe_changed": recipe_changed, "reprocess_required": recipe_changed or needs_review},
                origin, "open" if needs_review else "resolved")
            conn.commit()
            return json.dumps({"skipped": "unchanged", "id": dup["id"], "family": dup["family"],
                "version": dup["version"], "status": dup["status"], "source_alias_recorded": True,
                "recipe_changed": recipe_changed, "extraction_quality": dup["extraction_quality"], "review_id": attempt_id,
                "hint": "za ciljanu novu ekstrakciju koristi reprocess=True; izvorni odjeljci ostaju"},
                ensure_ascii=False, indent=2)
        previous_failure = conn.execute("""SELECT id,state FROM ingestion_attempts WHERE path_key=?
            AND content_hash=? AND recipe_hash=? AND state IN ('failed','partial')
            AND review_status='open' ORDER BY id DESC LIMIT 1""", (norm.lower(), digest, recipe_hash)).fetchone()
        if previous_failure and not reprocess:
            return json.dumps({"skipped": "retry_requires_review", "review_id": previous_failure["id"],
                "hint": "pregledaj ingestion_queue; izmijeni recept ili izričito zadaj reprocess i retry_reason"}, ensure_ascii=False)
        try:
            chunks, note, pages = _extract(p, ocr, ocr_max_pages)
        except Exception as exc:
            attempt_id = docs_state.attempt(conn, norm, digest, recipe_hash, None, "failed", "extraction_error",
                                           {"error": str(exc)[:1000], "retry_reason": retry_reason}, origin)
            conn.commit()
            return json.dumps({"error": f"ekstrakcija nije uspjela: {exc}", "review_id": attempt_id}, ensure_ascii=False)
        coverage = _page_coverage(chunks, pages, ext, note)
        if not chunks:
            attempt_id = docs_state.attempt(conn, norm, digest, recipe_hash, None, "failed", "no_extracted_text",
                                           {"note": note, "coverage": coverage, "retry_reason": retry_reason}, origin)
            conn.commit()
            return json.dumps({"error": f"nije izvučen tekst ({note or ext})", "note": note,
                               "review_id": attempt_id, "page_coverage": coverage}, ensure_ascii=False)
        # Refuse to label a concurrently changed source with a stale hash.
        if _source_sha256(p) != digest_full:
            attempt_id = docs_state.attempt(conn, norm, digest, recipe_hash, None, "failed", "source_changed_during_extraction", {}, origin)
            conn.commit()
            return json.dumps({"error": "izvor se promijenio tijekom ekstrakcije", "review_id": attempt_id}, ensure_ascii=False)
        candidate = {"family": fam, "title": ttl, "version": ver,
            "doc_date": doc_date.strip() or (dup["doc_date"] if dup else datetime.fromtimestamp(st.st_mtime).date().isoformat()),
            "date_provenance": "verified_source" if date_verified else ("supplied_unverified" if doc_date.strip() else (dup["date_provenance"] if dup else "file_mtime_unverified")),
            "date_verified": int(date_verified or (bool(dup["date_verified"]) if dup and not doc_date.strip() else False)),
            "version_provenance": "verified_source" if version_verified else ("supplied_unverified" if version.strip() else (dup["version_provenance"] if dup else "filename_unverified")),
            "version_verified": int(version_verified or (bool(dup["version_verified"]) if dup and not version.strip() else False)),
            "source_path": norm, "content_hash": digest, "source_sha256": digest_full,
            "src_size": st.st_size, "src_mtime": str(int(st.st_mtime)), "project": proj,
            "pages": pages, "chars": sum(len(t) for _, t in chunks), "note": note, "ingested_at": _now(),
            "extraction_recipe_hash": recipe_hash, "extraction_recipe_json": recipe_json,
            "extraction_quality": coverage["quality"], "page_coverage_json": json.dumps(coverage),
            "extraction_parent_id": dup["id"] if dup else None}
        # Decide inside the write transaction, after slow extraction, so a
        # concurrent ingest cannot race the current-edition check.
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT * FROM documents WHERE family=? AND status='current'", (fam,)).fetchall()
        if not old and dup and dup["status"] in {"superseded", "archived"}:
            status, replacement, reason = dup["status"], dup["superseded_by"], "historical_reprocessing_preserves_status"
        else:
            status, replacement, reason = _activation_decision(candidate, old, activation, dup["id"] if dup else None)
        candidate.update(status=status, superseded_by=replacement, activation_reason=reason)
        keys = list(candidate)
        cur = conn.execute(f"INSERT INTO documents({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})",
                           [candidate[k] for k in keys])
        new_id = cur.lastrowid
        conn.executemany("INSERT INTO doc_chunks(document_id,seq,section_ref,content) VALUES (?,?,?,?)",
                         [(new_id, i, (ref or "")[:200], text) for i, (ref, text) in enumerate(chunks, 1)])
        superseded = []
        if status == "current":
            for previous in old:
                conn.execute("UPDATE documents SET status='superseded',superseded_by=? WHERE id=?", (new_id, previous["id"]))
                superseded.append({"id": previous["id"], "version": previous["version"]})
        docs_state.source_alias(conn, new_id, norm, digest, st, fam, ttl, proj, origin)
        if dup:
            # Reprocessing preserves every historical source alias as well as
            # the old chunks, so renamed/copy paths do not become 'new' again.
            conn.execute("""INSERT OR IGNORE INTO document_sources
                (document_id,source_path,path_key,content_hash,src_size,src_mtime,family,title,project,origin,first_seen,last_seen)
                SELECT ?,source_path,path_key,content_hash,src_size,src_mtime,family,title,project,origin,first_seen,last_seen
                FROM document_sources WHERE document_id=?""", (new_id, dup["id"]))
        state = "partial" if coverage["quality"] == "partial" else ("stored" if status == "current" else "archived" if status in {"archived", "superseded"} else "pending_review")
        attempt_id = docs_state.attempt(conn, norm, digest, recipe_hash, new_id, state, reason,
            {"coverage": coverage, "activation": activation, "retry_reason": retry_reason}, origin)
        if coverage["quality"] == "complete":
            resolving = conn.execute("""SELECT id FROM ingestion_attempts
                WHERE path_key=? AND content_hash=? AND id<>? AND review_status='open'
                AND state IN ('failed','partial','skipped')""", (norm.lower(), digest, attempt_id)).fetchall()
            prior_reviews = {r["id"]: docs_state.review_state(conn, r["id"]) for r in resolving}
            conn.execute("""UPDATE ingestion_attempts SET review_status='resolved',reviewed_at=?,review_note=?
                WHERE path_key=? AND content_hash=? AND id<>? AND review_status='open'
                AND state IN ('failed','partial','skipped')""",
                (_now(), f"complete_reprocess_document:{new_id}", norm.lower(), digest, attempt_id))
            for reviewed_id, before in prior_reviews.items():
                docs_state.record_review(conn, reviewed_id, "reprocess_resolved", "completed targeted reprocessing",
                    f"document:{new_id};sha256:{digest_full};recipe:{recipe_hash}", before,
                    docs_state.review_state(conn, reviewed_id, [int(x) for x in before["documents"]]))
        refresh = _docs_db_path().with_name("semantic.db").is_file()
        if refresh:
            conn.execute("""INSERT INTO semantic_refresh(id,requested) VALUES(1,1)
                         ON CONFLICT(id) DO UPDATE SET requested=requested+1""")
        conn.commit()
        if refresh:
            import semantic_search
            semantic_search.schedule_refresh(_docs_db_path())
        return json.dumps({"stored": {"id": new_id, "family": fam, "version": ver, "title": ttl,
            "chunks": len(chunks), "pages": pages, "status": status, "extraction_quality": coverage["quality"]},
            "note": note, "activation_reason": reason, "superseded": superseded,
            "page_coverage": coverage, "review_id": attempt_id,
            "hint": "ingestion_queue za nepotpune/nejasne unose; diff_doc_versions za razlike"}, ensure_ascii=False, indent=2)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def ingestion_queue(status: str = "open", limit: int = 30, attempt_id: int = 0) -> str:
    """Pregled pokušaja unosa: failed, partial, pending_review i skipped.

    status=open/resolved/dismissed/all. Ne obrađuje niti ponovno pokušava izvore;
    details navodi nedostajuće stranice, recept i razlog zadržavanja inačice.
    attempt_id dohvaća konkretan unos neovisno o statusu, s nepromjenjivom
    review_history koja čuva izvorne dokaze i stanje prije/poslije odluke.
    """
    if status not in {"open", "resolved", "dismissed", "all"}:
        return json.dumps({"error": "status mora biti open, resolved, dismissed ili all"})
    conn = _db()
    try:
        where, params = ("", []) if status == "all" else (" WHERE review_status=?", [status])
        if attempt_id:
            where, params = " WHERE id=?", [attempt_id]
        count = conn.execute("SELECT count(*) FROM ingestion_attempts" + where, params).fetchone()[0]
        rows = conn.execute("SELECT * FROM ingestion_attempts" + where + " ORDER BY id DESC LIMIT ?",
                            params + [max(1, min(limit, 100))]).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["details"] = json.loads(item.pop("details_json"))
            item["review_history"] = docs_state.review_history(conn, row["id"])
            items.append(item)
        summary = [dict(r) for r in conn.execute("SELECT state,review_status,count(*) AS count FROM ingestion_attempts GROUP BY state,review_status")]
        return json.dumps({"attempts": items, "count": count, "summary": summary,
            "hint": "review_ingestion za odluku; ingest_document(reprocess=True,retry_reason=...) samo za ciljanu novu obradu"},
            ensure_ascii=False, indent=2)
    finally:
        conn.close()


def review_ingestion(attempt_id: int, action: str, reason: str, evidence: str = "",
                     doc_date: str = "", version: str = "",
                     supersedes_document_id: int = 0) -> str:
    """Odluči o konkretnom pokušaju: review, dismiss, archive ili activate.

    Nikad ne ponavlja ekstrakciju. activate zahtijeva izvorni citation u evidence,
    potpuni tekst i provjerljivu kronologiju. doc_date/version ovim se potvrđuju
    prema evidence. Ako stara inačica nema provjerene metapodatke, izvor mora
    izričito potvrđivati zamjenu supersedes_document_id. Dokazano starija inačica
    ne može postati aktualna. review samo bilježi pregled, bez promjene statusa.
    """
    action = action.strip().lower()
    if action not in {"review", "dismiss", "archive", "activate"} or not reason.strip():
        return json.dumps({"ok": False, "error": "zadaj review/dismiss/archive/activate i konkretan reason"}, ensure_ascii=False)
    if action == "activate" and not evidence.strip():
        return json.dumps({"ok": False, "error": "aktivacija zahtijeva sljediv evidence/citation"}, ensure_ascii=False)
    if doc_date:
        canonical_date = docs_state.normalize_date(doc_date)
        if not canonical_date:
            return json.dumps({"ok": False, "error": "doc_date mora biti YYYY-MM-DD"})
        doc_date = canonical_date
    conn = _db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        attempt = conn.execute("SELECT * FROM ingestion_attempts WHERE id=?", (attempt_id,)).fetchone()
        if not attempt:
            return json.dumps({"ok": False, "error": "pokušaj ne postoji"}, ensure_ascii=False)
        document = conn.execute("SELECT * FROM documents WHERE id=?", (attempt["document_id"],)).fetchone()
        before_review = docs_state.review_state(conn, attempt_id)
        review_status = attempt["review_status"]
        if action in {"archive", "activate"} and not document:
            return json.dumps({"ok": False, "error": "pokušaj nema izvučen dokument; pregledaj grešku i ciljano ponovi obradu"}, ensure_ascii=False)
        if action == "activate":
            candidate = dict(document)
            if doc_date:
                candidate.update(doc_date=doc_date, date_verified=1, date_provenance="verified_source")
            if version:
                candidate.update(version=version, version_verified=1, version_provenance="verified_source")
            if candidate["extraction_quality"] != "complete":
                return json.dumps({"ok": False, "error": "nepotpuna/neprovjerena ekstrakcija ne može se aktivirati; prvo reprocess"}, ensure_ascii=False)
            current = conn.execute("SELECT * FROM documents WHERE family=? AND status='current' AND id<>?",
                                   (document["family"], document["id"])).fetchall()
            if not current and document["superseded_by"]:
                # A different-family replacement also blocks resurrecting an
                # old edition through the review queue.
                successor = conn.execute("SELECT * FROM documents WHERE id=?", (document["superseded_by"],)).fetchone()
                if successor:
                    current = [successor]
            status, _, decision = _activation_decision(candidate, current, "activate", document["extraction_parent_id"])
            if status != "current":
                # An explicit source statement of replacement is accepted only
                # for the exact current edition and never against older evidence.
                exact_replacement = (len(current) == 1 and current[0]["id"] == supersedes_document_id
                                     and docs_state.chronology(candidate, current[0])[0] == "uncertain"
                                     and decision == "equal_or_unverified_chronology")
                if not exact_replacement:
                    return json.dumps({"ok": False, "error": "aktivacija nije potkrijepljena ili je inačica starija", "reason": decision}, ensure_ascii=False)
                decision = "verified_explicit_replacement"
            conn.execute("""UPDATE documents SET status='current',superseded_by=NULL,
                doc_date=?,date_verified=?,date_provenance=?,version=?,version_verified=?,version_provenance=?,activation_reason=?
                WHERE id=?""", (candidate["doc_date"], candidate["date_verified"], candidate["date_provenance"],
                    candidate["version"], candidate["version_verified"], candidate["version_provenance"], decision, document["id"]))
            for old in current:
                conn.execute("UPDATE documents SET status='superseded',superseded_by=? WHERE id=?", (document["id"], old["id"]))
            review_status = "resolved"
        elif action == "archive":
            if document["status"] == "current":
                return json.dumps({"ok": False, "error": "red pregleda ne arhivira aktualnu inačicu; najprije aktiviraj provjerenu zamjenu"}, ensure_ascii=False)
            conn.execute("UPDATE documents SET status='archived',activation_reason='reviewed_archive' WHERE id=?", (document["id"],))
            review_status = "resolved"
        elif action == "dismiss":
            review_status = "dismissed"
        details = {"action": action, "reason": reason, "evidence": evidence,
                   "doc_date": doc_date, "version": version, "supersedes_document_id": supersedes_document_id}
        conn.execute("UPDATE ingestion_attempts SET review_status=?,reviewed_at=?,review_note=? WHERE id=?",
                     (review_status, _now(), json.dumps(details, ensure_ascii=False), attempt_id))
        history_id = docs_state.record_review(conn, attempt_id, action, reason, evidence, before_review,
            docs_state.review_state(conn, attempt_id, [int(x) for x in before_review["documents"]]), details)
        conn.commit()
        return json.dumps({"ok": True, "attempt_id": attempt_id, "action": action,
                           "review_status": review_status, "review_history_id": history_id}, ensure_ascii=False)
    finally:
        conn.rollback()  # closes any transaction from an early validation return
        conn.close()


def document_feedback(search_id: str, document_id: int, outcome: str = "used",
                      chunk_id: int = 0, note: str = "", memory_id: int = 0,
                      citation: str = "", session_id: str | int = "", task_id: str = "",
                      response_ref: str = "") -> str:
    """Zabilježi izričit ishod konkretnog dohvata: used/helpful/corrected.

    retrieved bilježi search_docs; nikad ga ne pretvaraj u helpful bez dokaza.
    Dokument/odjeljak mora biti među rezultatima search_id. corrected zahtijeva
    note i citation. memory_id je neobvezna referenca u loop.db, bez upisa u nju.
    Evaluacijski i sintetički dohvat nema search_id i ne može postati lekcija.
    response_ref povezuje izvor s konkretnim odgovorom/nacrtom; koristi istu
    oznaku pri kasnijoj potvrdi ili ispravku. Bez potvrde ostaje samo used.
    """
    outcome = outcome.strip().lower()
    session_id = str(session_id) if session_id != "" else ""
    if outcome not in {"used", "helpful", "corrected"}:
        return json.dumps({"ok": False, "error": "outcome mora biti used, helpful ili corrected"})
    if outcome == "helpful" and not note.strip():
        return json.dumps({"ok": False, "error": "helpful zahtijeva note s opaženim korisnim ishodom"}, ensure_ascii=False)
    if outcome == "corrected" and (not note.strip() or not citation.strip()):
        return json.dumps({"ok": False, "error": "corrected zahtijeva note i citation"})
    if memory_id < 0:
        return json.dumps({"ok": False, "error": "memory_id mora biti nenegativan"})
    if os.environ.get("MCP_EVALUATION_ORIGIN", "").strip():
        return json.dumps({"ok": False, "excluded": "evaluation_or_synthetic_runtime"})
    conn = _db()
    try:
        event = conn.execute("SELECT * FROM docs_search_events WHERE id=?", (search_id,)).fetchone()
        if not event or not docs_state.telemetry_allowed(True, event["source"]):
            return json.dumps({"ok": False, "error": "nema stvarnog korisničkog dohvata za search_id"}, ensure_ascii=False)
        if task_id and event['task_id'] and task_id != event['task_id']:
            return json.dumps({"ok": False, "error": "task_id does not match retrieval"})
        if len(response_ref) > 500:
            return json.dumps({"ok": False, "error": "response_ref exceeds 500 characters"})
        results = json.loads(event["results_json"])
        if not any(r["doc_id"] == document_id and (not chunk_id or r["chunk_id"] == chunk_id) for r in results):
            return json.dumps({"ok": False, "error": "dokument/odjeljak nije u rezultatima tog dohvata"}, ensure_ascii=False)
        previous = conn.execute('SELECT response_ref FROM docs_search_feedback WHERE search_id=? AND document_id=? AND chunk_id=? AND outcome=? AND memory_id=?',
                                (search_id,document_id,chunk_id,outcome,memory_id)).fetchone()
        if previous and previous['response_ref'] != response_ref:
            return json.dumps({'ok': False, 'error': 'feedback retry has a different response_ref'})
        cur = conn.execute("""INSERT OR IGNORE INTO docs_search_feedback
            (search_id,document_id,chunk_id,outcome,note,memory_id,citation,session_id,task_id,created_at,response_ref)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (search_id, document_id, chunk_id, outcome, note[:4000], memory_id,
                citation[:2000], session_id or event["session_id"], task_id or event["task_id"], _now(),response_ref))
        conn.commit()
        return json.dumps({"ok": True, "recorded": bool(cur.rowcount), "outcome": outcome,
                           "search_id": search_id, "document_id": document_id, "memory_id": memory_id,
                           "response_ref": response_ref})
    finally:
        conn.close()


def list_documents(family: str = "", project: str = "", include_superseded: bool = False) -> str:
    """ŽIVI INVENTAR korpusa — zamjenjuje ručni knowledge-base-index. Bez
    argumenata: pregled svih family (aktualna verzija, datum, broj verzija).
    family='...' (substring): sve verzije i detalji tih dokumenata."""
    conn = _db()
    if family.strip():
        sql = "SELECT * FROM documents WHERE lower(family) LIKE ?"
        params: list = [f"%{family.strip().lower()}%"]
        if not include_superseded:
            sql += " AND status='current'"
        if project.strip():   # inventar pita PRIPADNOST -> bez poprecnih
            sql += " AND project=?"
            params.append(project.strip().lower())
        sql += " ORDER BY family, ingested_at DESC"
        rows = conn.execute(sql, params).fetchall()
        conn.close()
        docs_ = [{"id": r["id"], "family": r["family"], "title": r["title"],
                  "version": r["version"], "doc_date": r["doc_date"], "status": r["status"],
                  "pages": r["pages"], "chars": r["chars"], "source_path": r["source_path"],
                  "note": r["note"], "date_provenance": r["date_provenance"],
                  "date_verified": bool(r["date_verified"]), "version_verified": bool(r["version_verified"]),
                  "extraction_quality": r["extraction_quality"],
                  "activation_reason": r["activation_reason"]} for r in rows]
        return json.dumps({"documents": docs_, "count": len(docs_)}, ensure_ascii=False, indent=2)

    fams = conn.execute(
        """SELECT family, COUNT(*) AS versions FROM documents GROUP BY family ORDER BY family"""
    ).fetchall()
    cur_rows = conn.execute(
        "SELECT id, family, title, version, doc_date, project FROM documents WHERE status='current'"
    ).fetchall()
    conn.close()
    curmap = {r["family"]: r for r in cur_rows}
    items = []
    proj = project.strip().lower()
    for f in fams[:600]:
        c = curmap.get(f["family"])
        if proj and (not c or c["project"] != proj):
            continue
        items.append({
            "family": f["family"], "versions": f["versions"],
            "doc_id": c["id"] if c else None,
            "title": c["title"] if c else "(nema aktualne verzije)",
            "current_version": c["version"] if c else "",
            "doc_date": c["doc_date"] if c else "",
        })
    return json.dumps({"families": items, "families_count": len(items),
                       "hint": "detalji i sve verzije: list_documents(family='<substring>')"},
                      ensure_ascii=False, indent=2)


def search_docs(query: str, family: str = "", project: str = "", limit: int = 8,
                include_superseded: bool = False,
                record_weak_query: bool = True, telemetry_source: str = "user",
                session_id: str | int = "", task_id: str = "", compact: bool = False,
                search_mode: str = "auto") -> str:
    """Pretraži KORPUS dokumenata (FTS5) i vrati DOSLOVNE pasuse s citatom
    (naslov, verzija, poglavlje/stranica). Koristi PRIJE otvaranja izvornika s
    diska — podrška pravilu „provjeri u izvorniku". Za cijeli odjeljak:
    get_doc_section(chunk_id=...). search_id povezuje dohvat s document_feedback
    (used/helpful/corrected). retrieved sam po sebi ne znači uspjeh. Za evaluacije,
    sintetičke upite i održavanje zadaj telemetry_source='evaluation'/'synthetic'/
    'maintenance'. record_weak_query=False isključuje SVU telemetriju. Povezani
    dokumenti vraćaju se uz rezultate bez promjene postojećeg rangiranja.
    compact=True izdvaja zajednicke metapodatke u documents (kljuc je doc_id);
    results zadrzava citat, doslovni isjecak i status izvora.
    search_mode: auto (zadano), lexical ili hybrid.
    auto cuva leksicku pretragu za oznake,
    akronime i citirane fraze; ostalo dopunjuje lokalnim semantickim indeksom.
    Bez lokalnog modela/indeksa vraca leksicke rezultate i retrieval dijagnostiku.
    Semanticka slicnost nije dokaz tvrdnje; uvijek procitaj citirani odjeljak."""
    if search_mode not in {'auto', 'lexical', 'hybrid'}:
        return json.dumps({'error': 'search_mode must be auto, lexical or hybrid'})
    retrieval = {'mode': 'lexical', 'state': 'requested'}
    limit = max(1, min(limit, 25))
    session_id = str(session_id) if session_id != "" else ""
    effective_source = os.environ.get("MCP_EVALUATION_ORIGIN", "").strip() or telemetry_source.strip().lower()
    record_telemetry = docs_state.telemetry_allowed(record_weak_query, effective_source)
    search_id = None
    conn = _db()
    try:
        tokeni = _tokeni(query)
        phrases = [p.strip() for p in re.findall(r'"([^"\n]{2,80})"', query)][:3]
        if not tokeni:
            if record_telemetry:
                search_id = docs_state.search_event(conn, query, project, family, effective_source, [], session_id, task_id)
                conn.commit()
            return json.dumps(
                {"results": [], "kandidata": 0, "search_id": search_id,
                 "hint": "upit nema sadržajnih riječi — dodaj naziv, oznaku ili akronim"},
                ensure_ascii=False, indent=2)

        n_chunks = conn.execute("SELECT count(*) FROM doc_chunks").fetchone()[0] or 1
        # Jedna grupa po tokenu: token je pokriven ako se nađe BILO KOJA
        # njegova varijanta (hrvatski stem ili engleska istoznačnica).
        grupe = [[v.lower() for v in _varijante(t)] for t in tokeni]
        stemovi = [v for g in grupe for v in g]

        # Zajednički filtri (isti za FTS granu i granu po nazivu).
        uvjet, par = "", []
        if not include_superseded:
            uvjet += " AND d.status='current'"
        if family.strip():
            uvjet += " AND (lower(d.family) LIKE ? OR EXISTS (SELECT 1 FROM document_sources fs WHERE fs.document_id=d.id AND lower(fs.family) LIKE ?))"
            par.extend([f"%{family.strip().lower()}%"] * 2)
        uv_p, par_p = _filtar_projekta(project, "d")
        uvjet += uv_p
        par.extend(par_p)

        # 1) Rijetkost termina: rijedak termin nosi signal, čest je šum.
        rang = sorted((_df(conn, _izraz(t)), t, _izraz(t)) for t in tokeni)
        korisni = [x for x in rang if 0 < x[0] <= _DF_PRAG * n_chunks]
        if not korisni:
            korisni = [x for x in rang if x[0]][:3]

        # 2) Kandidati: AND nad najrjeđima, uz popuštanje do OR-a.
        #    Svaki sljedeći pokušaj je nadskup prethodnog, pa se ništa ne gubi.
        pokusaji = []
        if phrases:
            pokusaji.append(' OR '.join('"' + p + '"' for p in phrases))
        if len(korisni) >= 2:
            pokusaji.append(" AND ".join(x[2] for x in korisni[:4]))
            pokusaji.append(" AND ".join(x[2] for x in korisni[:2]))
        pokusaji.append(" OR ".join(x[2] for x in korisni) or '""')

        sql = ("""SELECT c.id AS chunk_id, c.section_ref, c.content, d.id AS doc_id,
                         d.family, d.title, d.version, d.status,
                         bm25(chunks_fts) AS rank
                  FROM chunks_fts
                  JOIN doc_chunks c ON c.id = chunks_fts.rowid
                  JOIN documents d ON d.id = c.document_id
                  WHERE chunks_fts MATCH ?""" + uvjet + " ORDER BY rank LIMIT ?")

        # Kandidati se GOMILAJU, ne zamjenjuju. Širi pokušaj se dohvaća s
        # LIMIT po bm25, pa bi precizan pogodak iz užeg pokušaja inače mogao
        # ispasti iz bazena — a upravo je on onaj pravi.
        rows: list = []
        vidjeni: set[int] = set()
        kandidata = 0
        for m in pokusaji:
            n = _df(conn, m)
            if not n:
                continue
            for r in conn.execute(sql, [m] + par + [_MAX_KANDIDATA]):
                if r["chunk_id"] not in vidjeni:
                    vidjeni.add(r["chunk_id"])
                    rows.append(r)
            if not kandidata:
                kandidata = n          # najuži pokušaj koji je išta dao
            if len(rows) >= max(limit, 5):
                break

        # 3) Naziv dokumenta je jak signal, a FTS indeksira samo tekst i
        #    oznaku odjeljka. Dokumente čiji naziv pokriva bar pola termina
        #    dodajemo u kandidate i kad ih tekstualni upit nije uhvatio.
        imamo = {r["doc_id"] for r in rows}
        prag_naziv = max(1, round(0.4 * len(grupe)))
        alias_names, titles = {}, {}
        for d in conn.execute(
                "SELECT d.id,d.family,d.title,coalesce((SELECT group_concat(ds.family||' '||ds.title,' ') "
                "FROM document_sources ds WHERE ds.document_id=d.id),'') AS aliases "
                "FROM documents d WHERE 1=1" + uvjet, par):
            alias_names[d["id"]] = d["aliases"]
            titles[d["id"]] = d["title"] or ""
            if d["id"] in imamo:
                continue
            naziv = f'{d["family"]} {d["title"]} {d["aliases"]}'.lower()
            if sum(1 for g in grupe if any(v in naziv for v in g)) < prag_naziv:
                continue
            rows = list(rows) + list(conn.execute(
                """SELECT c.id AS chunk_id, c.section_ref, c.content, d.id AS doc_id,
                          d.family, d.title, d.version, d.status, 0.0 AS rank
                   FROM doc_chunks c JOIN documents d ON d.id = c.document_id
                   WHERE c.document_id = ? ORDER BY c.seq LIMIT 80""", (d["id"],)))

        # 4) Re-rangiranje: pokrivenost termina ispred bm25. bm25 sam po sebi
        #    nagrađuje ponavljanje jednog čestog termina, što je i bio uzrok
        #    tome da jedan dokument poplavi cijeli rezultat.
        bodovi = []
        n_st = len(grupe) or 1
        for r in rows:
            sadrzaj = (r["content"] or "").lower()
            odjeljak = (r["section_ref"] or "").lower()
            naziv = f'{r["family"]} {r["title"]} {alias_names.get(r["doc_id"], "")}'.lower()
            cov = sum(1 for g in grupe
                      if any(v in sadrzaj or v in odjeljak for v in g)) / n_st
            tcov = sum(1 for g in grupe if any(v in naziv for v in g)) / n_st
            bm = min(1.0, abs(r["rank"] or 0.0) / 30.0)
            # Zastarjelost više ne pogađamo iz putanje: dolazi iz statusa,
            # koji izvode supersedes veze (scripts/izvedi_veze.py).
            zastario = 0.0 if r["status"] == "current" else 1.0
            phrase_match = sum(p.casefold() in sadrzaj or p.casefold() in odjeljak or p.casefold() in naziv
                               for p in phrases) / max(1, len(phrases))
            bodovi.append((4.0 * cov + 3.0 * tcov + bm + 1.5 * phrase_match - 2.5 * zastario, r))
        bodovi.sort(key=lambda x: -x[0])

        semantic_spans = {}
        exact_query = bool(phrases or re.search(
            r'\d+[/-]\d+|\b[A-ZČĆŽŠĐ]{2,}\b|\b(?=\w*[A-Z])(?=\w*\d)\w+\b', query))
        routes = {}
        if search_mode != 'lexical' and (not exact_query or (search_mode == 'hybrid' and bodovi)):
            import semantic_search
            semantic, retrieval = semantic_search.search(conn, _docs_db_path(), query, uvjet, par)
            if semantic:
                # Avoid filling an otherwise empty response with arbitrary nearest neighbours.
                semantic = [hit for hit in semantic if hit[0] >= 0.4]
                heads = semantic_search.heading_hits(conn, semantic_search.concepts(query), titles, uvjet, par)
                retrieval.update(vector_hits=len(semantic), heading_hits=len(heads))
                known = {r["chunk_id"] for r in rows}
                if semantic or heads:
                    for cid in known:
                        routes[cid] = ['lexical']
                    for _, r, span in semantic:
                        cid = r['chunk_id']
                        routes.setdefault(cid, []).append('vector')
                        if cid not in known:
                            semantic_spans[cid] = span
                    for _, r in heads:
                        routes.setdefault(r['chunk_id'], []).append('heading')
                        semantic_spans.pop(r['chunk_id'], None)
                    bodovi = semantic_search.fuse(bodovi, semantic, heads, exact=exact_query)
                    rows.extend(r for _, r in bodovi if r['chunk_id'] not in known)
        elif search_mode != 'lexical':
            retrieval['state'] = 'exact_query'

        # 5) Najviše 2 odjeljka po dokumentu — inače jedan dokument uzme sve.
        po_dok: dict[int, int] = {}
        results = []
        source_cache, relation_cache = {}, {}
        for score, r in bodovi:
            if po_dok.get(r["doc_id"], 0) >= 2:
                continue
            po_dok[r["doc_id"]] = po_dok.get(r["doc_id"], 0) + 1
            if r["doc_id"] not in source_cache:
                source_cache[r["doc_id"]] = docs_state.provenance(conn, r["doc_id"])
                relation_cache[r["doc_id"]] = docs_state.related(conn, r["doc_id"])
            results.append({
                "chunk_id": r["chunk_id"], "doc_id": r["doc_id"], "family": r["family"],
                "title": r["title"], "version": r["version"], "status": r["status"],
                "section_ref": r["section_ref"],
                "snippet": _isjecak((r["content"] or "")[slice(*semantic_spans[r['chunk_id']])]
                                    if r['chunk_id'] in semantic_spans else r['content'] or '', stemovi),
                "rank": len(results) + 1, "score": round(score, 6),
                **({"matched_by": routes[r["chunk_id"]]} if routes else {}),
                "source": source_cache[r["doc_id"]],
                "related_documents": relation_cache[r["doc_id"]],
            })
            if len(results) >= limit:
                break

        # 6) Detektor rupa u pojmovniku: koji token nije pogodio NIŠTA ni u
        #    jednom od vraćenih odjeljaka. Bilježi se samo kad je pretraga
        #    stvarno bila slaba — inače bi log bio pun uspješnih upita.
        if results:
            selected_chunks = {r["chunk_id"] for r in results}
            spojeno = " ".join(
                f'{r["family"]} {r["title"]} {r["section_ref"]} {r["content"]}'
                for r in rows if r["chunk_id"] in selected_chunks).lower()
            promasaji = [tokeni[i] for i, g in enumerate(grupe)
                         if not any(v in spojeno for v in g)]
            pokrivenost = 1.0 - len(promasaji) / (len(grupe) or 1)
        else:
            promasaji, pokrivenost = list(tokeni), 0.0
        # Bilježi se kad je promašena prava RIJEČ (ne broj, oznaka ni akronim) —
        # to je znak rupe u pojmovniku. Prag po pokrivenosti bi u upitu od pet
        # riječi propustio upravo najčešći slučaj: jedan jedini promašaj.
        vrijedi = any(t.isalpha() and len(t) >= 5 and not t.isupper()
                      for t in promasaji)
        if record_telemetry and promasaji and vrijedi:
            conn.execute(
                "INSERT INTO slabi_upiti(upit, bez_pogotka, pokrivenost, ts) "
                "VALUES (?,?,?,?)",
                (query[:300], " ".join(promasaji), round(pokrivenost, 2), _now()))
        if record_telemetry:
            search_id = docs_state.search_event(conn, query, project, family, effective_source, results, session_id, task_id)
            conn.commit()
    finally:
        conn.close()

    documents = {}
    if compact:
        for result in results:
            documents[str(result['doc_id'])] = {
                key: result.pop(key) for key in ('source', 'related_documents')}
    return json.dumps({"results": results, "kandidata": kandidata, "search_id": search_id,
                       "retrieval": retrieval,
                       **({"documents": documents} if compact else {}),
                       "query_terms": tokeni,
                       "hint": "doslovni cijeli odjeljak: get_doc_section(chunk_id=...)"},
                      ensure_ascii=False, indent=2)


def get_doc_section(document_id: int = 0, chunk_id: int = 0, section_ref: str = "") -> str:
    """Doslovni tekst iz korpusa. chunk_id: taj odjeljak u cijelosti.
    document_id + section_ref: svi odjeljci tog poglavlja/stranice.
    Samo document_id: sadržaj (popis odjeljaka) dokumenta."""
    conn = _db()
    try:
        if chunk_id:
            r = conn.execute(
                """SELECT c.section_ref, c.content, c.seq, d.id AS doc_id, d.title, d.version,
                           d.family, d.source_path, d.status, d.superseded_by
                   FROM doc_chunks c JOIN documents d ON d.id = c.document_id
                   WHERE c.id=?""", (chunk_id,)).fetchone()
            if not r:
                return json.dumps({"error": f"chunk {chunk_id} ne postoji"}, ensure_ascii=False)
            return json.dumps({"document": {"id": r["doc_id"], "family": r["family"],
                                            "title": r["title"], "version": r["version"],
                                            "source_path": r["source_path"], "status": r["status"],
                                            "superseded_by": r["superseded_by"]},
                                "section_ref": r["section_ref"], "seq": r["seq"],
                                "source": docs_state.provenance(conn, r["doc_id"]),
                                "related_documents": docs_state.related(conn, r["doc_id"]),
                               "content": r["content"]}, ensure_ascii=False, indent=2)
        if not document_id:
            return json.dumps({"error": "zadaj document_id ili chunk_id"}, ensure_ascii=False)
        if section_ref.strip():
            rows = conn.execute(
                """SELECT seq, section_ref, content FROM doc_chunks
                   WHERE document_id=? AND section_ref LIKE ? ORDER BY seq""",
                (document_id, f"%{section_ref.strip()}%")).fetchall()
            if not rows:
                return json.dumps({"error": f"nema odjeljka '{section_ref}' u dokumentu {document_id}"},
                                  ensure_ascii=False)
            total = 0
            parts = []
            for r in rows:
                if total > 30000:
                    parts.append({"section_ref": r["section_ref"], "seq": r["seq"],
                                  "content": "[izostavljeno — prevelik odgovor; dohvati po chunk_id]"})
                    continue
                parts.append({"section_ref": r["section_ref"], "seq": r["seq"],
                              "content": r["content"]})
                total += len(r["content"])
            return json.dumps({"document_id": document_id, "sections": parts,
                               "source": docs_state.provenance(conn, document_id),
                               "related_documents": docs_state.related(conn, document_id)},
                              ensure_ascii=False, indent=2)
        rows = conn.execute(
            """SELECT c.seq, c.id AS chunk_id, c.section_ref, length(c.content) AS chars
               FROM doc_chunks c WHERE c.document_id=? ORDER BY c.seq""",
            (document_id,)).fetchall()
        d = conn.execute("SELECT family, title, version FROM documents WHERE id=?",
                         (document_id,)).fetchone()
        if not d:
            return json.dumps({"error": f"dokument {document_id} ne postoji"}, ensure_ascii=False)
        return json.dumps({"document": {"id": document_id, "family": d["family"],
                                        "title": d["title"], "version": d["version"]},
                           "toc": [dict(r) for r in rows]}, ensure_ascii=False, indent=2)
    finally:
        conn.close()


def scan_documents(root: str = "", extra_exclude: str = "", verify_hashes: bool = False,
                   offset: int = 0, limit: int = 150) -> str:
    """Usporedi mapu korpusa na disku s registrom (hash) i vrati ŠTO JE NOVO,
    PROMIJENJENO ili NESTALO — kandidati za ingest_document. Pozovi kad korisnik
    spusti nove verzije dokumenata u mapu projekta ili na izričit zahtjev.
    root prazno = LEARNING_LOOP_DOCS_ROOT. extra_exclude: dodatne mape
    (zarezom odvojene) uz zadane isključene. Svaki zadani root mora biti
    unutar LEARNING_LOOP_DOCS_ROOT. Poznate kopije/preimenovanja priznaje kao
    aliase istog izvora. verify_hashes=True provjerava i nepromijenjene vremenske
    oznake. Koristi offset/limit za stabilne stranice (limit 1–150); count
    polja ostaju ukupni brojevi. Ne ponavlja neuspjele unose; oni ostaju u
    ingestion_queue."""
    try:
        offset, limit = int(offset), int(limit)
    except (TypeError, ValueError):
        return json.dumps({"error": "offset i limit moraju biti cijeli brojevi"}, ensure_ascii=False)
    if offset < 0:
        return json.dumps({"error": "offset mora biti 0 ili veći"}, ensure_ascii=False)
    if not 1 <= limit <= 150:
        return json.dumps({"error": "limit mora biti između 1 i 150"}, ensure_ascii=False)

    base = root.strip() or _default_root()
    if not base:
        return json.dumps({"error": "root nije zadan (ni LEARNING_LOOP_DOCS_ROOT)"}, ensure_ascii=False)
    basep, path_error = _path_in_corpus(base, expect_dir=True)
    if path_error:
        return json.dumps({"error": path_error}, ensure_ascii=False)
    assert basep is not None
    excludes = {e.strip().lower() for e in DEFAULT_EXCLUDE_DIRS}
    excludes |= {e.strip().lower() for e in extra_exclude.split(",") if e.strip()}

    conn = _db()
    reg = conn.execute(
        """SELECT d.id,d.family,s.source_path,s.content_hash,s.src_size,s.src_mtime,d.status
           FROM document_sources s JOIN documents d ON d.id=s.document_id"""
    ).fetchall()
    conn.close()
    by_path: dict[str, list] = {}
    for r in reg:
        by_path.setdefault(r["source_path"].lower(), []).append(r)

    new_files: list[str] = []
    changed: list[dict] = []
    seen: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(basep):
        dirnames[:] = [d for d in dirnames if d.lower() not in excludes]
        for fn in filenames:
            p = Path(dirpath) / fn
            if p.suffix.lower() not in SUPPORTED_EXT or fn.startswith("~$"):
                continue
            resolved, path_error = _path_in_corpus(str(p))
            if path_error:
                continue
            assert resolved is not None
            key = str(resolved).lower()
            seen.add(key)
            recs = by_path.get(key)
            if not recs:
                new_files.append(str(p))
                continue
            latest = max(recs, key=lambda r: r["id"])
            st = p.stat()
            if (not verify_hashes and latest["src_size"] == st.st_size
                    and latest["src_mtime"] in {str(int(st.st_mtime)), str(st.st_mtime_ns)}):
                continue  # nepromijenjeno (bez hashiranja)
            if _sha256(p) != latest["content_hash"]:
                changed.append({"path": str(p), "family": latest["family"],
                                "doc_id": latest["id"]})
    missing_aliases, gone, by_document = [], [], {}
    for row in reg:
        if row["status"] == "current":
            by_document.setdefault(row["id"], []).append(row)
    for doc_id, aliases in by_document.items():
        missing_here, existing = [], False
        for row in aliases:
            source, error = _path_in_corpus(row["source_path"])
            if error or source is None:
                continue
            existing = existing or source.is_file()
            try:
                source.relative_to(basep)
            except ValueError:
                continue
            if str(source).lower() not in seen:
                missing_here.append({"doc_id": doc_id, "family": row["family"], "source_path": row["source_path"]})
        missing_aliases.extend(missing_here)
        if missing_here and not existing:
            gone.append(missing_here[0])

    # Stable ordering is required so callers can fetch subsequent pages without
    # skipping or repeating entries between calls.
    new_files.sort(key=str.casefold)
    changed.sort(key=lambda item: item["path"].casefold())
    gone.sort(key=lambda item: item["source_path"].casefold())
    missing_aliases.sort(key=lambda item: item["source_path"].casefold())
    end = offset + limit
    has_more = {
        "new": end < len(new_files),
        "changed": end < len(changed),
        "gone_from_disk": end < len(gone),
        "missing_aliases": end < len(missing_aliases),
    }
    next_offset = end if any(has_more.values()) else None

    return json.dumps({
        "root": str(basep),
        "offset": offset, "limit": limit, "next_offset": next_offset,
        "has_more": has_more,
        "new": new_files[offset:end], "new_count": len(new_files),
        "changed": changed[offset:end], "changed_count": len(changed),
        "gone_from_disk": gone[offset:end], "gone_count": len(gone),
        "missing_aliases": missing_aliases[offset:end],
        "missing_alias_count": len(missing_aliases),
        "hint": "Polja *_count su ukupni brojevi; za sljedeću stranicu koristi next_offset. Za svaku novu/promijenjenu datoteku pozovi ingest_document(path=...).",
    }, ensure_ascii=False, indent=2)


def _doc_text_and_map(conn: sqlite3.Connection, doc_id: int) -> tuple[str, dict]:
    rows = conn.execute(
        "SELECT section_ref, content FROM doc_chunks WHERE document_id=? ORDER BY seq",
        (doc_id,)).fetchall()
    parts: list[str] = []
    secmap: dict[str, str] = {}
    for r in rows:
        if r["section_ref"]:
            parts.append(f"== {r['section_ref']} ==")
        parts.append(r["content"])
        base_ref = re.sub(r" \(\d+/\d+\)$", "", r["section_ref"] or "")
        h = hashlib.sha256((secmap.get(base_ref, "") + r["content"]).encode()).hexdigest()[:12]
        secmap[base_ref] = h
    return "\n".join(parts), secmap


def diff_doc_versions(family: str, old_version: str = "", new_version: str = "",
                      max_lines: int = 400) -> str:
    """Usporedi dvije verzije dokumenta iz iste family: koje su sekcije dodane/
    uklonjene/promijenjene + unified diff (ograničen na max_lines). Bez zadanih
    verzija: aktualna vs. najnovija superseded. Pozovi nakon ingesta nove
    verzije da se bitne promjene zapišu u memoriju (remember)."""
    fam = family.strip().lower()
    if not fam:
        return json.dumps({"error": "family je obavezan"}, ensure_ascii=False)
    conn = _db()
    rows = conn.execute(
        "SELECT * FROM documents WHERE lower(family)=? ORDER BY id", (fam,)).fetchall()
    if not rows:
        rows = conn.execute(
            "SELECT * FROM documents WHERE lower(family) LIKE ? ORDER BY id",
            (f"%{fam}%",)).fetchall()
        fams = sorted({r["family"] for r in rows})
        if len(fams) > 1:
            conn.close()
            return json.dumps({"error": "family nije jednoznačan", "candidates": fams[:20]},
                              ensure_ascii=False)
    if not rows:
        conn.close()
        return json.dumps({"error": f"family '{family}' nema dokumenata"}, ensure_ascii=False)

    def pick(ver: str, want_current: bool):
        if ver.strip():
            for r in rows:
                if r["version"] == ver.strip():
                    return r
            return None
        cand = [r for r in rows if (r["status"] == "current") == want_current]
        return cand[-1] if cand else None

    new_doc = pick(new_version, want_current=True)
    old_doc = pick(old_version, want_current=False)
    if not new_doc or not old_doc or new_doc["id"] == old_doc["id"]:
        conn.close()
        return json.dumps({"error": "nema para verzija za usporedbu",
                           "available": [{"id": r["id"], "version": r["version"],
                                          "status": r["status"]} for r in rows]},
                          ensure_ascii=False, indent=2)

    old_text, old_map = _doc_text_and_map(conn, old_doc["id"])
    new_text, new_map = _doc_text_and_map(conn, new_doc["id"])
    conn.close()

    added = sorted(set(new_map) - set(old_map))
    removed = sorted(set(old_map) - set(new_map))
    changed = sorted(k for k in set(new_map) & set(old_map) if new_map[k] != old_map[k])

    diff_lines = list(difflib.unified_diff(
        old_text.splitlines(), new_text.splitlines(),
        fromfile=f"{old_doc['title']} [{old_doc['version'] or old_doc['doc_date']}]",
        tofile=f"{new_doc['title']} [{new_doc['version'] or new_doc['doc_date']}]",
        n=2, lineterm=""))
    plus = sum(1 for l in diff_lines if l.startswith("+") and not l.startswith("+++"))
    minus = sum(1 for l in diff_lines if l.startswith("-") and not l.startswith("---"))
    truncated = len(diff_lines) > max_lines

    return json.dumps({
        "family": new_doc["family"],
        "old": {"id": old_doc["id"], "version": old_doc["version"], "doc_date": old_doc["doc_date"]},
        "new": {"id": new_doc["id"], "version": new_doc["version"], "doc_date": new_doc["doc_date"]},
        "sections_added": added[:40], "sections_removed": removed[:40],
        "sections_changed": changed[:80],
        "stats": {"lines_added": plus, "lines_removed": minus,
                  "chars_old": len(old_text), "chars_new": len(new_text)},
        "unified_diff": "\n".join(diff_lines[:max_lines]),
        "diff_truncated": truncated,
    }, ensure_ascii=False, indent=2)


# ----------------------------------------------------------------------------
# Veze između dokumenata
# ----------------------------------------------------------------------------

TIPOVI_VEZE = ("supersedes", "comments_on", "implements", "contradicts")


def _nadji_dokument(conn: sqlite3.Connection, oznaka: str) -> list[sqlite3.Row]:
    """Dokument po id-u ili po dijelu naziva family."""
    o = (oznaka or "").strip()
    if o.isdigit():
        r = conn.execute("SELECT id, family, title, status FROM documents WHERE id=?",
                         (int(o),)).fetchone()
        return [r] if r else []
    pogodci = conn.execute(
        "SELECT id, family, title, status FROM documents WHERE lower(family) LIKE ? "
        "ORDER BY status='current' DESC, doc_date DESC LIMIT 8",
        (f"%{o.lower()}%",)).fetchall()
    # Naziv označava DOKUMENT, a ne njegovu inačicu: ako je među pogotcima
    # točno jedan aktualan, on je odgovor. Starije se dohvaćaju preko id-a.
    aktualni = [r for r in pogodci if r["status"] == "current"]
    return aktualni if len(aktualni) == 1 else pogodci


def veze_dokumenta(oznaka: str) -> str:
    """Tipizirane veze jednog dokumenta u oba smjera: što zamjenjuje ili je
    zamijenjeno, tko ga komentira, što provodi, s čime je u koliziji.
    oznaka = id dokumenta ili dio naziva (family)."""
    conn = _db()
    try:
        pogodci = _nadji_dokument(conn, oznaka)
        if not pogodci:
            return json.dumps({"error": f"nema dokumenta za '{oznaka}'"},
                              ensure_ascii=False, indent=2)
        if len(pogodci) > 1:
            return json.dumps({"vise_pogodaka": [
                {"id": r["id"], "family": r["family"], "status": r["status"]}
                for r in pogodci], "hint": "pozovi ponovno s id-om"},
                ensure_ascii=False, indent=2)
        d = pogodci[0]
        izlazne = conn.execute(
            """SELECT r.tip, r.izvor, r.napomena, x.id, x.family, x.status
               FROM doc_relations r JOIN documents x ON x.id = r.dst
               WHERE r.src = ? ORDER BY r.tip, x.family""", (d["id"],)).fetchall()
        ulazne = conn.execute(
            """SELECT r.tip, r.izvor, r.napomena, x.id, x.family, x.status
               FROM doc_relations r JOIN documents x ON x.id = r.src
               WHERE r.dst = ? ORDER BY r.tip, x.family""", (d["id"],)).fetchall()
        zamjena = conn.execute(
            "SELECT id, family FROM documents WHERE id = "
            "(SELECT superseded_by FROM documents WHERE id=?)", (d["id"],)).fetchone()
    finally:
        conn.close()
    op = lambda rs: [{"tip": r["tip"], "doc_id": r["id"], "family": r["family"],
                      "status": r["status"], "izvor": r["izvor"],
                      "napomena": r["napomena"]} for r in rs]
    return json.dumps({
        "dokument": {"id": d["id"], "family": d["family"], "title": d["title"],
                     "status": d["status"]},
        "zamijenjen_s": ({"doc_id": zamjena["id"], "family": zamjena["family"]}
                         if zamjena else None),
        "ovaj_dokument_→": op(izlazne),
        "→_na_ovaj_dokument": op(ulazne),
    }, ensure_ascii=False, indent=2)


def povezi_dokumente(src: str, dst: str, tip: str, napomena: str = "") -> str:
    """Zabilježi vezu između dva dokumenta korpusa. src/dst = id ili dio naziva.
    tip: supersedes (src zamjenjuje dst) | comments_on (src je osvrt na dst) |
    implements (src provodi dst) | contradicts (src je u koliziji s dst).
    Pozovi kad u radu utvrdiš odnos koji se iz naziva ne vidi — npr. da je
    mišljenje u koliziji s normom. Uz supersedes se dst označava superseded."""
    tip = (tip or "").strip().lower()
    if tip not in TIPOVI_VEZE:
        return json.dumps({"ok": False, "razlog": f"tip mora biti jedan od {list(TIPOVI_VEZE)}"},
                          ensure_ascii=False, indent=2)
    conn = _db()
    try:
        a, b = _nadji_dokument(conn, src), _nadji_dokument(conn, dst)
        for ime, pog in (("src", a), ("dst", b)):
            if not pog:
                return json.dumps({"ok": False, "razlog": f"{ime}: nema dokumenta"},
                                  ensure_ascii=False, indent=2)
            if len(pog) > 1:
                return json.dumps({"ok": False, "razlog": f"{ime}: više pogodaka",
                                   "kandidati": [{"id": r["id"], "family": r["family"]}
                                                 for r in pog]},
                                  ensure_ascii=False, indent=2)
        if a[0]["id"] == b[0]["id"]:
            return json.dumps({"ok": False, "razlog": "src i dst su isti dokument"},
                              ensure_ascii=False, indent=2)
        if tip == "supersedes":
            src_doc = conn.execute("SELECT * FROM documents WHERE id=?", (a[0]["id"],)).fetchone()
            dst_doc = conn.execute("SELECT * FROM documents WHERE id=?", (b[0]["id"],)).fetchone()
            if src_doc["status"] != "current":
                return json.dumps({"ok": False, "razlog": "zamjena mora biti aktualan dokument"}, ensure_ascii=False)
            if docs_state.chronology(dict(src_doc), dst_doc)[0] == "older":
                return json.dumps({"ok": False, "razlog": "dokazano starija inačica ne može zamijeniti noviju"}, ensure_ascii=False)
            if not napomena.strip():
                return json.dumps({"ok": False, "razlog": "supersedes zahtijeva napomenu s dokazom zamjene"}, ensure_ascii=False)
            cycle = conn.execute("""WITH RECURSIVE follows(id) AS (
                SELECT dst FROM doc_relations WHERE src=? AND tip='supersedes'
                UNION SELECT r.dst FROM doc_relations r JOIN follows f ON r.src=f.id WHERE r.tip='supersedes'
                ) SELECT 1 FROM follows WHERE id=? LIMIT 1""", (b[0]["id"], a[0]["id"])).fetchone()
            if cycle:
                return json.dumps({"ok": False, "razlog": "veza bi stvorila ciklus zamjena"}, ensure_ascii=False)
        conn.execute(
            "INSERT OR IGNORE INTO doc_relations(src,dst,tip,izvor,napomena,created_at) "
            "VALUES (?,?,?,'rucno',?,?)",
            (a[0]["id"], b[0]["id"], tip, napomena.strip(), _now()))
        if tip == "supersedes":
            conn.execute("UPDATE documents SET status='superseded', superseded_by=? "
                         "WHERE id=?", (a[0]["id"], b[0]["id"]))
        conn.commit()
    finally:
        conn.close()
    return json.dumps({"ok": True, "veza": f'{a[0]["family"]} —{tip}→ {b[0]["family"]}',
                       "dst_oznacen_superseded": tip == "supersedes"},
                      ensure_ascii=False, indent=2)


# ----------------------------------------------------------------------------
# Pojmovnik — održavanje
# ----------------------------------------------------------------------------

def predlozi_pojmove(limit: int = 15, dana: int = 120) -> str:
    """Termini koji su u pretragama redovito ostajali BEZ POGOTKA — kandidati
    za dopunu dvojezičnog pojmovnika. Za svaki pokaži i primjer upita. Kad je
    kandidat opravdan, dodaj ga s dodaj_pojam(hr=..., en=...)."""
    conn = _db()
    try:
        od = datetime.now(timezone.utc).timestamp() - dana * 86400
        od_iso = datetime.fromtimestamp(od, timezone.utc).isoformat(timespec="seconds")
        rows = conn.execute(
            "SELECT upit, bez_pogotka FROM slabi_upiti WHERE ts >= ?", (od_iso,)
        ).fetchall()
    finally:
        conn.close()

    hr_en, _ = _karte()
    broj: dict[str, int] = {}
    primjer: dict[str, str] = {}
    for r in rows:
        for t in (r["bez_pogotka"] or "").split():
            n = _stem(t).lower()
            if any(n.startswith(k) or k.startswith(n) for k in hr_en):
                continue  # već pokriven pojmovnikom
            broj[t] = broj.get(t, 0) + 1
            primjer.setdefault(t, r["upit"])
    poredak = sorted(broj.items(), key=lambda x: -x[1])[:max(1, min(limit, 50))]
    return json.dumps({
        "kandidati": [{"termin": t, "promasaja": n, "stem": _stem(t),
                       "primjer_upita": primjer[t]} for t, n in poredak],
        "pregledano_upita": len(rows), "prozor_dana": dana,
        "hint": "dodaj_pojam(hr='<prefiks>', en='<eng.prefiks[,drugi]>')",
    }, ensure_ascii=False, indent=2)


def dodaj_pojam(hr: str, en: str, napomena: str = "") -> str:
    """Dodaj hrvatsko-engleski par u pojmovnik za pretragu korpusa.

    hr/en su PREFIKSI, ne cijele riječi ('zahtjev', 'requirement'). en može biti
    više prefiksa odvojenih zarezom. Unos se odbija ako je HR strana stop-riječ
    ili prekratka, odnosno ako se EN strana u korpusu ne pojavljuje ili pokriva
    previše korpusa — inače bi rječnik trajno zagadio svaku pretragu."""
    hr = (hr or "").strip().lower()
    kandidati = [x.strip().lower() for x in (en or "").split(",") if x.strip()]
    if len(hr) < 3 or hr in STOPWORDS:
        return json.dumps({"ok": False, "razlog": "HR strana je prekratka ili stop-riječ"},
                          ensure_ascii=False, indent=2)
    if not kandidati:
        return json.dumps({"ok": False, "razlog": "EN strana je prazna"},
                          ensure_ascii=False, indent=2)

    conn = _db()
    try:
        n_chunks = conn.execute("SELECT count(*) FROM doc_chunks").fetchone()[0] or 1
        prag = _DF_PRAG * n_chunks
        prihvaceni, odbijeni = [], {}
        for e in kandidati:
            n = _df(conn, f'"{e}"*')
            if n == 0:
                odbijeni[e] = "ne pojavljuje se u korpusu"
            elif n > prag:
                odbijeni[e] = f"preopćenito ({n} od {n_chunks} chunkova)"
            else:
                prihvaceni.append(e)
    finally:
        conn.close()
    if not prihvaceni:
        return json.dumps({"ok": False, "razlog": "nijedna EN strana nije prošla provjeru",
                           "odbijeno": odbijeni}, ensure_ascii=False, indent=2)

    p = _pojmovnik_path()
    try:
        podaci = json.loads(p.read_text("utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        podaci = {}
    pojmovi = podaci.setdefault("pojmovi", {})
    pojmovi[hr] = list(dict.fromkeys(list(pojmovi.get(hr, [])) + prihvaceni))
    rucno = podaci.setdefault("_rucno", [])
    if hr not in rucno:
        rucno.append(hr)
        rucno.sort()
    podaci.setdefault("_biljeske", {})[hr] = napomena or ""
    podaci["pojmovi"] = dict(sorted(pojmovi.items()))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(podaci, ensure_ascii=False, indent=2), "utf-8")
    _KARTA_CACHE["mtime"] = None  # sljedeća pretraga ponovno učitava

    return json.dumps({"ok": True, "hr": hr, "en": pojmovi[hr],
                       "odbijeno": odbijeni, "pojmovnik": str(p),
                       "ukupno_pojmova": len(pojmovi)}, ensure_ascii=False, indent=2)


# ----------------------------------------------------------------------------
# Registracija (standalone learning_loop_server)
# ----------------------------------------------------------------------------

READONLY_TOOLS = (list_documents, get_doc_section, scan_documents,
                  diff_doc_versions, predlozi_pojmove, veze_dokumenta, ingestion_queue)
WRITE_TOOLS = (ingest_document, search_docs, dodaj_pojam, povezi_dokumente,
               review_ingestion, document_feedback)
# search_docs records retrieval/weak-query telemetry. Tool annotations describe
# every supported call; an optional telemetry opt-out does not make it read-only.


def register_docs_tools(mcp) -> None:
    """Registriraj docs alate na FastMCP instancu (za standalone server)."""
    for fn in (*READONLY_TOOLS, *WRITE_TOOLS):
        mcp.tool()(fn)
