"""Filesystem mutation layer.

All writes to the SD card go through `Executor`, which provides:
  * dry-run previews with size estimates,
  * protected-path refusal (boot / firmware safety) and warn-on prefixes,
  * LF line-ending sanitising for `.sh` launch scripts,
  * a deliberate absence of any delete operation (nothing is ever removed;
    existing files are only overwritten when a caller opts in).
"""
from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from rich.console import Console

from .adapters import OSAdapter

JUNK_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}


def is_junk(name: str) -> bool:
    low = name.lower()
    return low in JUNK_NAMES or low.startswith("._")


def sanitize_lf(data: bytes) -> bytes:
    """Convert CRLF to LF."""
    return data.replace(b"\r\n", b"\n")


def needs_lf(path: str | Path) -> bool:
    return str(path).lower().endswith(".sh")


def file_hash(path: Path, algo: str = "sha1") -> str:
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


class ProtectedPathError(Exception):
    pass


STYLES = {"add": "green", "overwrite": "yellow", "skip": "dim", "mkdir": "cyan", "warn": "bold yellow", "refuse": "bold red"}
MARKS = {"add": "+", "overwrite": "~", "skip": "=", "mkdir": "+", "warn": "!", "refuse": "x"}


@dataclass
class Action:
    kind: str
    path: str
    size: int = 0
    note: str = ""


@dataclass
class Executor:
    root: Path
    adapter: OSAdapter
    dry_run: bool = False
    console: Console = field(default_factory=Console)
    show_each: bool | None = None  # default: show every action only in dry-run
    actions: list[Action] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        if self.show_each is None:
            self.show_each = self.dry_run

    # ---- helpers -------------------------------------------------------
    def rel(self, dst: Path) -> str:
        try:
            return dst.resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError as e:
            raise ProtectedPathError(f"{dst} is outside the SD card root {self.root}") from e

    def check(self, dst: Path) -> str:
        rel = self.rel(dst)
        low = rel.lower()
        for p in self.adapter.protected:
            p = p.lower()
            if low == p or low.startswith(p + "/"):
                self._record(Action("refuse", rel, note=f"protected by {self.adapter.label} safety rules"))
                raise ProtectedPathError(f"Refusing to write protected path '{rel}' ({self.adapter.label})")
        for p in self.adapter.warn_on:
            p = p.lower()
            if low == p or low.startswith(p + "/"):
                msg = f"Modifying {self.adapter.label} configuration under '{p}/' ({rel})"
                if msg not in self.warnings and not any(w.startswith(f"Modifying {self.adapter.label} configuration under '{p}/'") for w in self.warnings):
                    self.warnings.append(msg)
        return rel

    def _record(self, a: Action) -> None:
        self.actions.append(a)
        if self.show_each:
            tag = "[dry-run] " if self.dry_run else ""
            size = f" ({human(a.size)})" if a.size else ""
            note = f"  [dim]{a.note}[/]" if a.note else ""
            self.console.print(f"[{STYLES[a.kind]}]{tag}{MARKS[a.kind]} {a.kind:<9} {a.path}{size}[/]{note}", highlight=False)

    # ---- mutations -----------------------------------------------------
    def mkdir(self, dst: Path) -> None:
        rel = self.check(dst)
        if dst.exists():
            return
        self._record(Action("mkdir", rel))
        if not self.dry_run:
            dst.mkdir(parents=True, exist_ok=True)

    def skip(self, dst: Path, reason: str, size: int = 0) -> None:
        self._record(Action("skip", self.rel(dst), size, reason))

    def write_bytes(self, dst: Path, data: bytes, overwrite: bool = True) -> bool:
        rel = self.check(dst)
        if needs_lf(dst):
            data = sanitize_lf(data)
        existed = dst.exists()
        if existed and not overwrite:
            self._record(Action("skip", rel, len(data), "exists"))
            return False
        self._record(Action("overwrite" if existed else "add", rel, len(data)))
        if not self.dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
        return True

    def write_stream(self, dst: Path, fobj: BinaryIO, size: int, overwrite: bool = True) -> bool:
        """Write from a stream (used for archive members and restores)."""
        if needs_lf(dst):
            return self.write_bytes(dst, fobj.read(), overwrite)
        rel = self.check(dst)
        existed = dst.exists()
        if existed and not overwrite:
            self._record(Action("skip", rel, size, "exists"))
            return False
        self._record(Action("overwrite" if existed else "add", rel, size))
        if not self.dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            with open(dst, "wb") as out:
                shutil.copyfileobj(fobj, out, 1 << 20)
        return True

    def copy_file(self, src: Path, dst: Path, overwrite: bool = True) -> bool:
        if needs_lf(src):
            return self.write_bytes(dst, Path(src).read_bytes(), overwrite)
        rel = self.check(dst)
        existed = dst.exists()
        size = Path(src).stat().st_size
        if existed and not overwrite:
            self._record(Action("skip", rel, size, "exists"))
            return False
        self._record(Action("overwrite" if existed else "add", rel, size))
        if not self.dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        return True

    # ---- reporting -----------------------------------------------------
    def totals(self) -> dict[str, int]:
        out: dict[str, int] = {"files": 0, "bytes": 0, "skipped": 0, "refused": 0, "mkdir": 0}
        for a in self.actions:
            if a.kind in ("add", "overwrite"):
                out["files"] += 1
                out["bytes"] += a.size
            elif a.kind == "skip":
                out["skipped"] += 1
            elif a.kind == "refuse":
                out["refused"] += 1
            elif a.kind == "mkdir":
                out["mkdir"] += 1
        return out


def dir_size(path: Path) -> tuple[int, int]:
    """(file count, total bytes) for a file or directory tree, ignoring junk files."""
    if path.is_file():
        return 1, path.stat().st_size
    n = total = 0
    for p in path.rglob("*"):
        if p.is_file() and not is_junk(p.name):
            n += 1
            total += p.stat().st_size
    return n, total
