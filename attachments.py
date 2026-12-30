"""
Citanje SADRZAJA privitaka iz Outlook poruka (read-only prema mailboxu).

Ovaj modul NE mijenja `outlook_client.py`. Reuse-a njegovu postojecu namjensku
COM nit (`_get_worker`) da privitak izvede na disk (`Attachment.SaveAsFile`) u
privremenu mapu, pa iz te kopije izvuce TEKST i odmah obrise privremene datoteke.

SIGURNOST / read-only: `SaveAsFile` izvozi KOPIJU privitka na lokalni disk i NE
mijenja postojecu poruku ni mailbox (ne poziva Send/Delete/Move/Save/MarkAsRead
nad porukom, ne postavlja nijedan property). Time read-only jamstvo prema
mailboxu ostaje na snazi. Privremena mapa se brise nakon citanja.

Podrzani tipovi (izvlacenje teksta):
  - txt/csv/tsv/log/md/json/xml/html/yml/ini/kod  -> dekodirani tekst
  - pdf                                            -> pypdf (tekstualni sloj)
  - docx                                           -> Word XML (tekst, tablice, revizije i komentari)
  - xlsx/xlsm                                      -> openpyxl (sve celije, po listu)
Ostali binarni (slike i sl.) vracaju se kao base64 (+ napomena). Stari formati
.doc/.xls nemaju pouzdano cisto-pythonsko izvlacenje -> vraca se napomena + base64.
"""

from __future__ import annotations

import base64
import hashlib
import io
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Optional

from mail_identity import find_item

import outlook_client  # reuse COM niti; NE mijenjamo taj modul

# --- OCR konfiguracija (Tesseract) -----------------------------------------
# OCR je za skenirane PDF-ove i slike (dokumenti bez tekstualnog sloja). Sve je
# best-effort: ako Tesseract nije dostupan, izvlacenje teksta se preskoce uz
# jasnu napomenu, a ostali tipovi rade normalno.
_HERE = Path(__file__).resolve().parent
_LOCAL_TESSDATA = _HERE / "ocr_tessdata"   # hrv+eng+osd (skinuto pri postavljanju)
# 200 DPI je dobar omjer brzine i tocnosti za tipkane dokumente; 300 je tocnije
# ali ~2x sporije (rizik timeouta na dugim skenovima).
_OCR_DPI = 200
# Tvrdi limit: koliko stranica OCR-a se NAJVISE u JEDNOM pozivu (i za auto i za
# eksplicitni `pages`). Drzi pojedini poziv kratkim (izbjegava timeout); ostatak
# se javi pa klijent/korisnik nastavi sljedecim pozivom. Vidi brief o timeoutu.
OCR_PAGES_PER_CALL = 5


def _ocr_setup() -> Optional[dict]:
    """Vrati {'lang','config'} ako je OCR dostupan, inace None. Cache-a se."""
    cached = getattr(_ocr_setup, "_cache", "unset")
    if cached != "unset":
        return cached

    setup: Optional[dict] = None
    try:
        import pytesseract  # noqa: F401

        cmd = None
        for c in (
            r"C:\Program Files\Tesseract-OCR\tesseract.exe",
            r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
            shutil.which("tesseract"),
        ):
            if c and Path(c).exists():
                cmd = c
                break
        if cmd:
            pytesseract.pytesseract.tesseract_cmd = cmd
            # Jezik + (po potrebi) lokalna tessdata mapa s hrvatskim.
            # VAZNO: tessdata mapu zadajemo preko TESSDATA_PREFIX env varijable, NE
            # preko --tessdata-dir, jer pytesseract naivno dijeli config po razmaku
            # pa bi se putanja s razmakom (npr. "MCP OUTLOOK") raspala.
            if (_LOCAL_TESSDATA / "hrv.traineddata").exists():
                os.environ["TESSDATA_PREFIX"] = str(_LOCAL_TESSDATA)
                setup = {"lang": "hrv+eng", "config": "--oem 1 --psm 3"}
            else:
                setup = {"lang": "eng", "config": "--oem 1 --psm 3"}
    except Exception:
        setup = None

    _ocr_setup._cache = setup  # type: ignore[attr-defined]
    return setup


def _ocr_image_bytes(png_bytes: bytes) -> str:
    setup = _ocr_setup()
    if not setup:
        return ""
    import pytesseract
    from PIL import Image

    with Image.open(io.BytesIO(png_bytes)) as im:
        return pytesseract.image_to_string(im, lang=setup["lang"], config=setup["config"])


def _ocr_image_file(path: str) -> str:
    try:
        return _ocr_image_bytes(Path(path).read_bytes()).strip()
    except Exception:
        return ""


def _ocr_pdf_file(path: str, page_indices: Optional[list[int]] = None) -> str:
    """Renderiraj odabrane (ili sve) stranice PDF-a u slike i OCR-aj ih.

    page_indices: 0-based indeksi stranica; None = sve stranice.
    """
    if not _ocr_setup():
        return ""
    try:
        import fitz  # PyMuPDF
    except Exception:
        return ""
    parts: list[str] = []
    try:
        doc = fitz.open(path)
    except Exception:
        return ""
    try:
        idxs = page_indices if page_indices is not None else list(range(doc.page_count))
        for i in idxs:
            try:
                pix = doc[i].get_pixmap(dpi=_OCR_DPI)
                txt = _ocr_image_bytes(pix.tobytes("png"))
                if txt:
                    parts.append(txt)
            except Exception:
                continue
    finally:
        doc.close()
    return "\n".join(parts).strip()

# Skupovi ekstenzija po nacinu obrade
_TEXT_EXT = {
    ".txt", ".csv", ".tsv", ".log", ".md", ".markdown", ".json", ".xml",
    ".html", ".htm", ".yaml", ".yml", ".ini", ".cfg", ".conf", ".rtf",
    ".py", ".js", ".ts", ".java", ".c", ".cpp", ".h", ".hpp", ".cs", ".go",
    ".rb", ".php", ".sh", ".ps1", ".sql", ".css", ".tex",
}
_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".svg"}
_PDF_EXT = {".pdf"}
_DOCX_EXT = {".docx"}
_XLSX_EXT = {".xlsx", ".xlsm"}
_LEGACY_OFFICE = {".doc", ".xls", ".ppt"}


# ---------------------------------------------------------------------------
# COM dio: izvedi privitke na disk (izvrsava se U COM niti, prima `ns`)
# ---------------------------------------------------------------------------
def _save_attachments_job(ns: Any, entry_id: str, wanted: Optional[set], tmpdir: str, store_id=None) -> list:
    """U COM niti: spremi (sve ili odabrane) privitke u tmpdir. Vrati metapodatke.

    Disk-ime gradimo SAMI (att_<i><ext>) da ne vjerujemo imenu privitka kao
    putanji (zastita od path-traversal). Originalno ime cuvamo u metapodacima.
    """
    item = find_item(ns, entry_id, store_id)
    out: list = []
    try:
        attachments = item.Attachments
        count = int(attachments.Count)
    except Exception as exc:
        raise RuntimeError("Outlook nije mogao pročitati popis privitaka.") from exc

    for i in range(1, count + 1):
        rec: dict[str, Any] = {"index": i, "filename": "", "path": None, "error": None}
        try:
            att = attachments.Item(i)
        except Exception as exc:  # noqa: BLE001
            rec["error"] = f"ne mogu dohvatiti privitak {i}: {exc}"
            out.append(rec)
            continue

        name = ""
        for prop in ("FileName", "DisplayName"):
            try:
                v = getattr(att, prop, "")
                if v:
                    name = str(v)
                    break
            except Exception:
                continue
        if not name:
            name = f"attachment_{i}"
        rec["filename"] = name

        if wanted is not None and name.lower() not in wanted:
            continue  # preskoci nezeljene (ne dodajemo ih u izlaz)

        ext = Path(name).suffix.lower()
        safe_path = str(Path(tmpdir) / f"att_{i}{ext}")
        try:
            att.SaveAsFile(safe_path)  # izvoz KOPIJE; ne mijenja mailbox
            rec["path"] = safe_path
        except Exception as exc:  # noqa: BLE001 - npr. linkani (by-reference) privici
            rec["error"] = f"ne mogu izvesti privitak (mozda je link/inline): {exc}"
        out.append(rec)

    return out


# ---------------------------------------------------------------------------
# Izvlacenje teksta (izvan COM niti, iz privremenih datoteka)
# ---------------------------------------------------------------------------
def _decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "utf-16", "cp1250", "latin-1"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def _fmt_pages(indices: list[int]) -> str:
    """0-based indekse -> kompaktan 1-based zapis, npr. [0,1,2,3,4] -> '1-5'."""
    if not indices:
        return ""
    pages = sorted({i + 1 for i in indices})
    runs: list[tuple[int, int]] = []
    start = prev = pages[0]
    for n in pages[1:]:
        if n == prev + 1:
            prev = n
        else:
            runs.append((start, prev)); start = prev = n
    runs.append((start, prev))
    return ",".join(f"{a}-{b}" if a != b else f"{a}" for a, b in runs)


def _parse_pages(spec: Optional[str], total: int) -> Optional[list[int]]:
    """'1-5,8' -> sortirani 0-based indeksi unutar [0,total). None ako je spec None."""
    if spec is None:
        return None
    idxs: set[int] = set()
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a_str, _, b_str = part.partition("-")
            a, b = int(a_str), int(b_str)
        else:
            a = b = int(part)
        if a > b:
            a, b = b, a
        for n in range(a, b + 1):
            if 1 <= n <= total:
                idxs.add(n - 1)
    if not idxs:
        raise ValueError(f"Raspon stranica je izvan dokumenta (dokument ima {total} str.).")
    return sorted(idxs)


def _extract_pdf(path: str, pages_spec: Optional[str] = None) -> dict:
    """Izvuci tekst PDF-a (tekstualni sloj ili OCR), s podrskom za raspon stranica.

    Pravilo za SKENIRANE PDF-ove bez eksplicitnog `pages`:
      - do OCR_AUTO_PAGE_LIMIT stranica  -> OCR sve,
      - vise od toga                     -> OCR prvih OCR_AUTO_PAGE_LIMIT i javi
                                            koliko je preostalo (+ kako dohvatiti).
    Ako je `pages` zadan (npr. '6-150'), OCR-aju se tocno te stranice.
    """
    from pypdf import PdfReader

    info: dict[str, Any] = {
        "text": "", "note": None, "pages_total": None,
        "pages_processed": None, "pages_remaining": None, "ocr_used": False,
    }
    reader = PdfReader(path)
    total = len(reader.pages)
    info["pages_total"] = total
    if total == 0:
        return info

    sel = _parse_pages(pages_spec, total)          # None = sve
    explicit = sel is not None
    sel_idx = sel if explicit else list(range(total))

    # 1) Tekstualni sloj za odabrane stranice (brzo).
    parts: list[str] = []
    for i in sel_idx:
        try:
            parts.append(reader.pages[i].extract_text() or "")
        except Exception:
            parts.append("")
    text = "\n".join(parts).strip()
    if text:
        info.update(text=text, ocr_used=False,
                    pages_processed=_fmt_pages(sel_idx),
                    pages_remaining=(total - len(sel_idx)))
        if explicit and info["pages_remaining"] > 0:
            info["note"] = f"Tekstualni PDF: vracene stranice {info['pages_processed']} od {total}."
        return info

    # 2) Skeniran -> OCR. U JEDNOM pozivu OCR-amo najvise OCR_PAGES_PER_CALL
    #    stranica (i za auto i za eksplicitni raspon) da poziv ostane kratak.
    if not _ocr_setup():
        info["note"] = ("PDF nema tekstualni sloj (skeniran), a OCR nije dostupan. "
                        "Instaliraj Tesseract (vidi README-remote.md / vodic Dio 1.4).")
        return info

    requested = sel_idx if explicit else list(range(total))  # auto = cijeli dok.
    processed = requested[:OCR_PAGES_PER_CALL]
    leftover = requested[len(processed):]                    # zatrazeno, a neobradeno
    ocr_text = _ocr_pdf_file(path, processed)

    next_pages = _fmt_pages(leftover) if leftover else None
    info.update(text=ocr_text, ocr_used=True,
                pages_processed=_fmt_pages(processed),
                pages_remaining=len(leftover))

    if not ocr_text:
        info["note"] = "PDF je skeniran, ali OCR nije uspio izvuci tekst."
    elif next_pages:
        info["note"] = (
            f"NAPOMENA: skenirani PDF ima {total} stranica. U ovom pozivu OCR-ane su "
            f"stranice {info['pages_processed']}. PREOSTALO je {len(leftover)} stranica "
            f"({next_pages}) koje NISU procitane. Pitaj korisnika zeli li nastavak; za "
            f"dohvat sljedeceg komada pozovi read_attachment ponovno s pages=\"{next_pages}\"."
        )
    else:
        info["note"] = f"Tekst dobiven OCR-om (stranice {info['pages_processed']} od {total})."
    return info


def _extract_xlsx(path: str) -> tuple[str, Optional[str]]:
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    parts: list[str] = []
    for ws in wb.worksheets:
        parts.append(f"# List: {ws.title}")
        for row in ws.iter_rows(values_only=True):
            if row is None:
                continue
            cells = ["" if v is None else str(v) for v in row]
            if any(c != "" for c in cells):
                parts.append("\t".join(cells))
        parts.append("")
    try:
        wb.close()
    except Exception:
        pass
    return "\n".join(parts).strip(), None


def _extract_one(rec: dict, max_chars: Optional[int], pages_spec: Optional[str] = None,
                 review_offset: int = 0, review_limit: int = 50) -> dict:
    """Iz spremljene datoteke izvuci tekst (ili base64) ovisno o tipu."""
    name = rec.get("filename") or ""
    path = rec.get("path")
    result: dict[str, Any] = {
        "filename": name,
        "size_bytes": None,
        "kind": None,
        "text": None,
        "text_truncated": False,
        "base64": None,
        "note": rec.get("error"),
        # PDF-specificna polja (None za ostale tipove):
        "pages_total": None,
        "pages_processed": None,
        "pages_remaining": None,
        "ocr_used": None,
    }
    if not path:
        result["kind"] = "neizvezeno"
        return result

    p = Path(path)
    try:
        result["size_bytes"] = p.stat().st_size
    except Exception:
        pass
    ext = p.suffix.lower()

    text: Optional[str] = None
    note: Optional[str] = None
    kind = "binarno"
    try:
        if ext in _PDF_EXT:
            kind = "pdf"
            pdf = _extract_pdf(path, pages_spec)
            text = pdf["text"] or None
            note = pdf["note"]
            result["pages_total"] = pdf["pages_total"]
            result["pages_processed"] = pdf["pages_processed"]
            result["pages_remaining"] = pdf["pages_remaining"]
            result["ocr_used"] = pdf["ocr_used"]
        elif ext in _DOCX_EXT:
            import word_review
            kind = "docx"
            review = word_review.read(path)
            text = "\n".join(t for _, t in review.sections)
            note = review.note or None
            end = review_offset + review_limit
            result["review_count"] = len(review.records)
            result["review_offset"] = review_offset
            result["next_review_offset"] = end if end < len(review.records) else None
            result["review_records"] = review.records[review_offset:end]
            result["review_complete"] = not review.issues
            result["review_issues"] = sorted(review.issues)
            if max_chars:
                remaining = max_chars
                for record in result["review_records"]:
                    value = record["text"]
                    record["text"] = value[:remaining]
                    if len(record["text"]) < len(value):
                        result["text_truncated"] = True
                        result["review_complete"] = False
                        if "max_chars" not in result["review_issues"]:
                            result["review_issues"].append("max_chars")
                    remaining -= len(record["text"])
        elif ext in _XLSX_EXT:
            kind = "xlsx"; text, note = _extract_xlsx(path)
        elif ext in _TEXT_EXT:
            kind = "tekst"; text = _decode_text(p.read_bytes())
        elif ext in _IMAGE_EXT:
            kind = "slika"
            ocr = _ocr_image_file(path) if ext != ".svg" else ""
            if ocr:
                text = ocr
                note = "Tekst dobiven OCR-om iz slike."
            else:
                result["base64"] = base64.b64encode(p.read_bytes()).decode("ascii")
                note = ("Slika bez prepoznatog teksta — vracena kao base64."
                        if _ocr_setup() else "Slika vracena kao base64 (OCR nedostupan).")
        elif ext in _LEGACY_OFFICE:
            kind = "stari-office"
            result["base64"] = base64.b64encode(p.read_bytes()).decode("ascii")
            note = (f"Stari Office format ({ext}) — bez pouzdanog izvlacenja teksta. "
                    "Vracen base64; preporuka: presnimi kao .docx/.xlsx.")
        else:
            # Nepoznata ekstenzija: probaj kao tekst; ako ne ide, base64.
            raw = p.read_bytes()
            try:
                decoded = raw.decode("utf-8")
                # heuristika: ako ima previse NUL bajtova, tretiraj kao binarno
                if decoded.count("\x00") == 0:
                    kind = "tekst"; text = decoded
                else:
                    raise ValueError("binarno")
            except Exception:
                kind = "binarno"
                result["base64"] = base64.b64encode(raw).decode("ascii")
                note = "Nepoznat/binarni tip — vracen base64."
    except Exception as exc:  # noqa: BLE001
        note = f"Greska pri izvlacenju ({ext}): {exc}"
        if ext in _DOCX_EXT:
            result.update(review_complete=False, review_issues=[note], review_records=[])

    if text is not None and max_chars is not None and max_chars > 0 and len(text) > max_chars:
        text = text[:max_chars]
        result["text_truncated"] = True

    result["kind"] = kind
    result["text"] = text
    result["note"] = note or result["note"]
    return result


# ---------------------------------------------------------------------------
# Izvoz ORIGINALNIH privitaka na disk (za ingest_document i arhivu)
# ---------------------------------------------------------------------------
_INLINE_IMG_RE = None  # lijena inicijalizacija regexa (vidi _is_inline_name)


def _is_inline_name(name: str) -> bool:
    """Tipicne inline slike iz potpisa/tijela: image001.png, image002.jpg ..."""
    global _INLINE_IMG_RE
    if _INLINE_IMG_RE is None:
        import re as _re
        _INLINE_IMG_RE = _re.compile(r"^image\d{2,4}\.(png|jpe?g|gif|bmp)$", _re.IGNORECASE)
    return bool(_INLINE_IMG_RE.match((name or "").strip()))


def _sanitize_filename(name: str) -> str:
    """Ime datoteke bez putanja/trikova: makni separatore, '..', kontrolne i
    Windows-zabranjene znakove. Nikad ne vracaj prazno ime."""
    base = (name or "").replace("\\", "/").split("/")[-1]
    # Only the basename survives. Keep a date's final dot before .docx.
    cleaned = "".join(c if (c.isprintable() and c not in '<>:"|?*') else "_" for c in base)
    cleaned = cleaned.strip(" .")
    return cleaned or "privitak.bin"


def _save_original(attachment, dest, filename, overwrite):
    with tempfile.TemporaryDirectory(dir=dest, prefix=".incoming-") as directory:
        staged = Path(directory) / "original"
        attachment.SaveAsFile(str(staged))
        with staged.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        base = dest / filename
        for index in range(1000):
            target = base if index == 0 else base.with_name(f"{base.stem} ({index}){base.suffix}")
            if target.is_symlink() or target.resolve().parent != dest:
                raise ValueError("Odredište privitka nije obična projektna datoteka.")
            if target.is_file():
                with target.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() == digest:
                        return target, digest, True
                if overwrite:
                    staged.replace(target)
                    return target, digest, False
                continue
            try:
                if os.name == "nt":
                    staged.rename(target)  # fails on an existing file
                else:
                    os.link(staged, target)
                return target, digest, False
            except FileExistsError:
                continue
        raise ValueError("Previše različitih datoteka s istim imenom.")


def _export_job(ns: Any, entry_id: str, wanted: Optional[set], dest_dir: str,
                overwrite: bool, skip_inline: bool, store_id=None) -> list:
    """U COM niti: spremi originalne bajte privitaka u dest_dir.

    SaveAsFile izvozi KOPIJU — mailbox se ne mijenja (read-only jamstvo vrijedi).
    Imena na disku su sanitizirana originalna imena (+ ' (n)' sufiks po potrebi).
    """
    item = find_item(ns, entry_id, store_id)
    dest = Path(dest_dir)
    out: list = []
    try:
        attachments = item.Attachments
        count = int(attachments.Count)
    except Exception as exc:
        raise RuntimeError("Outlook nije mogao pročitati popis privitaka.") from exc

    for i in range(1, count + 1):
        try:
            att = attachments.Item(i)
        except Exception as exc:  # noqa: BLE001
            out.append({"filename": f"attachment_{i}", "saved_path": None,
                        "size_bytes": None, "error": f"dohvat: {exc}"})
            continue
        name = ""
        for prop in ("FileName", "DisplayName"):
            try:
                v = getattr(att, prop, "")
                if v:
                    name = str(v)
                    break
            except Exception:
                continue
        if not name:
            name = f"attachment_{i}"

        if wanted is not None and name.lower() not in wanted:
            continue
        if wanted is None and skip_inline and _is_inline_name(name):
            continue

        safe = _sanitize_filename(name)
        try:
            target, digest, reused = _save_original(att, dest, safe, overwrite)
            out.append({
                "filename": name,
                "saved_path": str(target),
                "size_bytes": target.stat().st_size, "sha256": digest, "reused": reused,
            })
        except Exception as exc:  # noqa: BLE001
            out.append({"filename": name, "saved_path": None,
                        "size_bytes": None, "error": str(exc)})
    return out


def save_attachments_to_dir(
    entry_id: str,
    dest_dir: str,
    allowed_roots: list[str],
    filename: Optional[str] = None,
    overwrite: bool = False,
    skip_inline: bool = True,
    store_id: str | None = None,
) -> dict:
    """Spremi ORIGINALNE privitke poruke u dest_dir (unutar allowlist korijena).

    dest_dir mora biti unutar jednog od allowed_roots (zastita od pisanja bilo
    gdje po disku); mapa se kreira ako ne postoji. filename=None -> svi privici
    (uz preskakanje inline slika ako je skip_inline). overwrite=False -> ' (n)'
    sufiks umjesto prepisivanja.
    """
    if not allowed_roots:
        raise ValueError(
            "Izvoz privitaka nije konfiguriran: postavi [attachments_export] "
            "allowed_roots u config.toml."
        )
    dest = Path(dest_dir).expanduser()
    if not dest.is_absolute():
        raise ValueError("dest_dir mora biti apsolutna putanja.")
    dest = dest.resolve()
    ok_root = None
    for root in allowed_roots:
        try:
            r = Path(root).expanduser().resolve()
            if dest == r or r in dest.parents:
                ok_root = str(r)
                break
        except OSError:
            continue
    if ok_root is None:
        raise ValueError(
            f"dest_dir nije unutar dopustenih korijena za izvoz: {allowed_roots}"
        )
    dest.mkdir(parents=True, exist_ok=True)

    wanted = {filename.lower()} if filename else None
    saved = outlook_client._get_worker().call(
        _export_job, entry_id, wanted, str(dest), bool(overwrite), bool(skip_inline), store_id
    )
    if filename and not saved:
        raise ValueError(
            f"Privitak '{filename}' nije pronaden u poruci (provjeri ime preko "
            "read_mail: attachment_names)."
        )
    return {
        "entry_id": entry_id,
        "dest_dir": str(dest), "store_id": store_id,
        "complete": all(s.get("saved_path") for s in saved),
        "saved_count": sum(1 for s in saved if s.get("saved_path")),
        "attachments": saved,
        "note": ("Spremljeni su ORIGINALNI bajtovi privitaka (vjerni izvornici). "
                 "Za korpus: ingest_document(path=saved_path)."),
    }


# ---------------------------------------------------------------------------
# Javni API
# ---------------------------------------------------------------------------
def _snapshot_for_reading(ns, entry_id, wanted, store_id):
    root = _HERE / "ll-data" / ".attachment-read"
    root.mkdir(parents=True, exist_ok=True)
    work = tempfile.TemporaryDirectory(dir=root)
    try:
        return work, _save_attachments_job(ns, entry_id, wanted, work.name, store_id)
    except BaseException:
        work.cleanup()
        raise


def extract_attachments(
    entry_id: str,
    filename: Optional[str] = None,
    max_chars: Optional[int] = None,
    pages: Optional[str] = None,
    store_id: str | None = None,
    review_offset: int = 0,
    review_limit: int = 50,
) -> dict:
    """Procitaj sadrzaj privitaka poruke.

    Args:
        entry_id: EntryID poruke (iz search_mail/read_mail).
        filename: Ako je zadan, obradi samo privitak s tim imenom (case-insensitive);
            ako je None, obradi SVE privitke.
        max_chars: Opcionalno ogranicenje duljine izvucenog teksta po privitku
            (None = bez ogranicenja).
        pages: Raspon stranica za PDF (npr. '6-150', '1-5,8', '3'). None =
            automatika: skenirani PDF do OCR_AUTO_PAGE_LIMIT str. cijeli, veci
            samo prvih OCR_AUTO_PAGE_LIMIT uz napomenu o ostatku.

    Returns:
        {"entry_id", "attachment_count", "attachments": [ {filename, size_bytes,
        kind, text, text_truncated, base64, note, pages_total, pages_processed,
        pages_remaining, ocr_used}, ... ]}
    """
    wanted = {filename.lower()} if filename else None
    if review_offset < 0 or not 1 <= review_limit <= 200:
        raise ValueError("review_offset mora biti nenegativan, a review_limit između 1 i 200.")
    # The COM job owns its temporary files until it finishes, even on timeout.
    work, saved = outlook_client._get_worker().call(_snapshot_for_reading, entry_id, wanted, store_id)
    with work:
        attachments = [_extract_one(rec, max_chars, pages, review_offset, review_limit) for rec in saved]

    if filename and not attachments:
        raise ValueError(
            f"Privitak '{filename}' nije pronaden u poruci. Provjeri ime preko "
            "read_mail (polje attachment_names)."
        )

    return {
        "entry_id": entry_id,
        "attachment_count": len(attachments),
        "attachments": attachments,
    }
