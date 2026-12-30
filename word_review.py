"""Read proposed Word text and keep review evidence in separate, cited records."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from zipfile import ZipFile

from lxml import etree

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
REVISION = {"ins": "umetanje", "del": "brisanje", "moveFrom": "premješteno iz", "moveTo": "premješteno u"}
REMOVED = {W + "del", W + "moveFrom"}
LABEL = "DOCX nepotpuno"


@dataclass
class Review:
    sections: list = field(default_factory=list)
    records: list = field(default_factory=list)
    issues: set = field(default_factory=set)

    @property
    def note(self):
        return LABEL + " — " + ", ".join(sorted(self.issues)) if self.issues else ""

    def corpus_sections(self):
        result = list(self.sections)
        for r in self.records:
            title = f"Word | {r['kind']} | {r['location']}"
            line = " · ".join(str(x) for x in (r["kind"], r.get("author"), r.get("date"), r["location"]) if x)
            result.append((title, f"{line}\n{r['text']}"))
        return result


def _xml(package, name):
    return etree.fromstring(package.read(name), parser=etree.XMLParser(resolve_entities=False, no_network=True))


def _visible_text(element, include_removed=False):
    parts = []
    for node in element.iter():
        if node.tag not in {W+"t", W+"delText", W+"tab", W+"br", W+"cr"}:
            continue
        if element.tag == W+"p" and next(node.iterancestors(W+"p"), None) is not element:
            continue
        if not include_removed and any(p.tag in REMOVED for p in node.iterancestors()):
            continue
        parts.append("\t" if node.tag == W+"tab" else "\n" if node.tag in {W+"br", W+"cr"} else node.text or "")
    return "".join(parts)


def _location(paragraph, part, number, heading):
    loc = f"{part}, odl. {number}"
    if heading:
        loc += f" ({heading[:80]})"
    cell = next(paragraph.iterancestors(W+"tc"), None)
    if cell is not None:
        row = cell.getparent()
        if row is not None:
            loc += f", redak {1 + sum(1 for _ in row.itersiblings(W+'tr', preceding=True))}"
            loc += f", ćelija {1 + sum(1 for _ in cell.itersiblings(W+'tc', preceding=True))}"
    return loc


def _read_part(root, part, review, anchors, styles):
    paragraphs = list(root.iter(W+"p"))
    locations = {}
    heading = "" if part == "Dokument" else part
    lines = []
    emitted_rows = set()
    for number, p in enumerate(paragraphs, 1):
        row = next(p.iterancestors(W+"tr"), None)
        text = _visible_text(p).strip()
        style = p.find("./"+W+"pPr/"+W+"pStyle")
        key = style.get(W+"val", "") if style is not None else ""
        if row is None and text and styles.get(key, key).lower().replace(" ", "").startswith(("heading1", "heading2", "naslov1", "naslov2", "title")):
            if lines:
                review.sections.append((heading, "\n".join(lines)))
            heading, lines = text[:150], []
        loc = _location(p, part, number, heading)
        locations[p] = loc
        if row is None:
            if text:
                lines.append(text)
        elif row not in emitted_rows:
            emitted_rows.add(row)
            if row.find("./"+W+"trPr/"+W+"del") is None:
                cells = []
                for cell in row.iterchildren(W+"tc"):
                    if cell.find("./"+W+"tcPr/"+W+"cellDel") is not None:
                        continue
                    values = [_visible_text(cp).strip() for cp in cell.iter(W+"p")
                              if next(cp.iterancestors(W+"tr"), None) is row]
                    cells.append("\n".join(v for v in values if v))
                if any(cells):
                    lines.append("\t".join(cells))
        for ref in p.iter():
            if ref.tag in {W+"commentRangeStart", W+"commentRangeEnd", W+"commentReference"}:
                where = anchors[ref.get(W+"id", "")]
                if loc not in where:
                    where.append(loc)
    if lines:
        review.sections.append((heading, "\n".join(lines)))

    for node in root.iter():
        if not isinstance(node.tag, str) or not node.tag.startswith(W):
            continue
        tag = node.tag[len(W):]
        if tag in REVISION:
            paragraph = next(node.iterancestors(W+"p"), None)
            if paragraph is None:
                paragraph = next(node.iter(W+"p"), None)
            parent = node.getparent()
            target = node
            if parent is not None and parent.tag == W+"trPr":
                target = parent.getparent()
                paragraph = next(target.iter(W+"p"), None)
            text = _visible_text(target, include_removed=True)
            if not text:
                review.issues.add("oznaka revizije bez tekstualnog sadržaja")
            review.records.append({"kind": REVISION[tag], "id": node.get(W+"id", ""),
                                   "author": node.get(W+"author", ""), "date": node.get(W+"date", ""),
                                   "location": locations.get(paragraph, part), "text": text})
        elif tag.endswith("Change") or tag in {"altChunk", "subDoc", "cellIns", "cellDel", "cellMerge", "txbxContent"}:
            review.issues.add(f"{part}: {tag}")


def read(path):
    review = Review()
    anchors = defaultdict(list)
    with ZipFile(path) as pkg:
        names = set(pkg.namelist())
        styles = {}
        if "word/styles.xml" in names:
            for style in _xml(pkg, "word/styles.xml").iter(W+"style"):
                name = style.find(W+"name")
                if name is not None:
                    styles[style.get(W+"styleId")] = name.get(W+"val", "")
        parts = ["word/document.xml"] + sorted(n for n in names if
            PurePosixPath(n).parent.as_posix() == "word" and n.endswith(".xml")
            and PurePosixPath(n).stem.startswith(("header", "footer", "footnotes", "endnotes")))
        for part in parts:
            _read_part(_xml(pkg, part), "Dokument" if part == parts[0] else PurePosixPath(part).stem,
                       review, anchors, styles)
        ids = set()
        if "word/comments.xml" in names:
            for comment in _xml(pkg, "word/comments.xml").iter(W+"comment"):
                ident = comment.get(W+"id", "")
                ids.add(ident)
                where = anchors.get(ident, [])
                if not where:
                    review.issues.add(f"komentar {ident} bez sidra")
                loc = " – ".join([where[0], where[-1]] if len(where) > 1 else where)
                review.records.append({"kind": "komentar", "id": ident, "author": comment.get(W+"author", ""),
                                       "date": comment.get(W+"date", ""), "location": loc or "bez sidra",
                                       "text": "\n".join(_visible_text(p) for p in comment.iter(W+"p"))})
        for ident in anchors.keys() - ids:
            review.issues.add(f"nedostaje sadržaj komentara {ident}")
    return review
