"""Private working copies of explicitly selected files for Outlook drafts."""
from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path


class StagedFiles:
    """The queued COM job owns this snapshot even if its caller times out."""

    def __init__(self, paths, roots, work_dir, max_count=30, max_bytes=50 * 1024**2):
        self.entries = []
        self._work = None
        if not paths:
            return
        if not isinstance(paths, list) or len(paths) > max_count:
            raise ValueError(f"Odaberi najviše {max_count} datoteka.")
        allowed = [Path(r).resolve(strict=True) for r in roots if Path(r).is_dir()]
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        self._work = tempfile.TemporaryDirectory(dir=work_dir)
        total = 0
        seen = set()
        try:
            for i, value in enumerate(paths):
                path = Path(value)
                if not path.is_absolute() or path.drive.startswith("\\\\") or ":" in str(path)[len(path.drive):]:
                    raise ValueError("Privitak mora biti obična lokalna datoteka s apsolutnom putanjom.")
                source = path.resolve(strict=True)
                if not any(source.is_relative_to(root) for root in allowed) or not source.is_file():
                    raise ValueError(f"Izvor privitka nije u dopuštenoj projektnoj mapi: {path.name}")
                target = Path(self._work.name) / str(i) / source.name
                target.parent.mkdir()
                digest = hashlib.sha256()
                size = 0
                with source.open("rb") as src, target.open("xb") as dst:
                    initial = os.fstat(src.fileno())
                    for block in iter(lambda: src.read(1024**2), b""):
                        size += len(block)
                        if total + size > max_bytes:
                            raise ValueError(f"Odabrani privici prelaze ograničenje od {max_bytes} bajtova.")
                        dst.write(block)
                        digest.update(block)
                    final = os.fstat(src.fileno())
                if size != initial.st_size or final.st_mtime_ns != initial.st_mtime_ns:
                    raise ValueError(f"Datoteka se promijenila tijekom čitanja: {source.name}")
                total += size
                key = (source.name.casefold(), digest.hexdigest())
                if key not in seen:
                    self.entries.append((str(target), source.name, digest.hexdigest(), size))
                    seen.add(key)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self._work is not None:
            self._work.cleanup()
            self._work = None

    @property
    def manifest(self):
        return [{"name": name, "sha256": digest, "bytes": size}
                for _, name, digest, size in self.entries]

    def inspect(self, item):
        names = {name.casefold() for _, name, _, _ in self.entries}
        confirmed = set()
        actual = []
        for index in range(1, int(item.Attachments.Count) + 1):
            attachment = item.Attachments.Item(index)
            name = str(attachment.FileName)
            actual.append(name)
            if name.casefold() in names:
                temporary = Path(self._work.name) / "verify.bin"
                attachment.SaveAsFile(str(temporary))
                try:
                    with temporary.open("rb") as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                finally:
                    temporary.unlink(missing_ok=True)
                confirmed.add((name.casefold(), digest))
        return actual, confirmed
