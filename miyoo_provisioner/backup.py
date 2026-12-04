"""Selective snapshot backup and restore (dir / zip / tar.zst)."""
from __future__ import annotations

import io
import json
import tarfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import zstandard
from rich.console import Console
from rich.progress import BarColumn, Progress, TextColumn, TransferSpeedColumn

from . import __version__
from .adapters import BACKUP_CATEGORIES, OSAdapter, OSMode, get_adapter
from .fsops import Executor, human, is_junk

MANIFEST = "manifest.json"
DATA = "data/"


class BackupError(Exception):
    pass


class NothingToBackup(BackupError):
    pass


@dataclass
class BackupSpec:
    categories: list[str] = field(default_factory=lambda: ["saves"])
    platforms: list[str] = field(default_factory=list)  # Roms subfolders; [] = all
    emus: list[str] = field(default_factory=list)  # Emu subfolders; [] = all


def plan_paths(root: Path, adapter: OSAdapter, spec: BackupSpec) -> list[str]:
    """SD-relative paths (files or dirs) that exist on the card and are selected by `spec`."""
    paths: list[str] = []
    for cat in spec.categories:
        if cat not in BACKUP_CATEGORIES:
            raise BackupError(f"Unknown category '{cat}'")
        for rel in adapter.backup_map[cat]:
            if cat == "roms" and spec.platforms:
                rels = [f"{rel}/{p}" for p in spec.platforms]
            elif cat == "emus" and spec.emus:
                rels = [f"{rel}/{e}" for e in spec.emus]
            else:
                rels = [rel]
            paths.extend(r for r in rels if adapter.abs(root, r).exists())
    paths = list(dict.fromkeys(paths))
    # Drop paths already covered by a selected parent (e.g. Saves/CurrentProfile/config inside Saves).
    return [p for p in paths if not any(p != q and p.lower().startswith(q.lower() + "/") for q in paths)]


def _files(root: Path, rels: list[str]):
    seen: set[str] = set()  # categories may overlap (e.g. saves + configs under Saves/)
    for rel in rels:
        p = root.joinpath(*rel.split("/"))
        if p.is_file():
            candidates = [(rel, p)]
        else:
            candidates = [(f.relative_to(root).as_posix(), f) for f in sorted(p.rglob("*")) if f.is_file() and not is_junk(f.name)]
        for r, f in candidates:
            if r not in seen:
                seen.add(r)
                yield r, f


def _manifest(adapter: OSAdapter, spec: BackupSpec, rels: list[str], count: int, size: int) -> dict:
    return {
        "tool_version": __version__,
        "os_mode": adapter.mode.value,
        "created": datetime.now().isoformat(timespec="seconds"),
        "categories": spec.categories,
        "platforms": spec.platforms,
        "emus": spec.emus,
        "paths": rels,
        "files": count,
        "bytes": size,
    }


def create_backup(
    root: Path,
    adapter: OSAdapter,
    spec: BackupSpec,
    dest_root: Path,
    fmt: str = "dir",
    dry_run: bool = False,
    console: Console | None = None,
) -> Path | None:
    """Create a timestamped snapshot under `dest_root`. Returns its path (None in dry-run)."""
    console = console or Console()
    rels = plan_paths(root, adapter, spec)
    files = list(_files(root, rels))
    total = sum(f.stat().st_size for _, f in files)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    name = {"dir": stamp, "zip": f"{stamp}.zip", "tar.zst": f"{stamp}.tar.zst"}[fmt]
    dest = Path(dest_root) / name
    n = 1
    while dest.exists():  # two snapshots in the same second: stamp_2, stamp_3, ...
        n += 1
        name = {"dir": f"{stamp}_{n}", "zip": f"{stamp}_{n}.zip", "tar.zst": f"{stamp}_{n}.tar.zst"}[fmt]
        dest = Path(dest_root) / name
    console.print(f"Backup [{adapter.label}] categories={','.join(spec.categories)} -> {dest}")
    console.print(f"  {len(files)} files, {human(total)} from: {', '.join(rels) or '(nothing found)'}")
    if dry_run:
        for rel, f in files[:50]:
            console.print(f"[green][dry-run] + {DATA}{rel} ({human(f.stat().st_size)})[/]", highlight=False)
        if len(files) > 50:
            console.print(f"[dim][dry-run] ... and {len(files) - 50} more files[/]")
        return None
    if not files:
        raise NothingToBackup("Nothing to back up: none of the selected paths exist on the card")

    manifest = json.dumps(_manifest(adapter, spec, rels, len(files), total), indent=2).encode()
    Path(dest_root).mkdir(parents=True, exist_ok=True)
    with Progress(TextColumn("{task.description}"), BarColumn(), TransferSpeedColumn(), console=console) as prog:
        task = prog.add_task("backing up", total=total)
        if fmt == "dir":
            import shutil

            dest.mkdir(parents=True)
            (dest / MANIFEST).write_bytes(manifest)
            for rel, f in files:
                out = dest / "data" / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, out)
                prog.advance(task, f.stat().st_size)
        elif fmt == "zip":
            with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr(MANIFEST, manifest)
                for rel, f in files:
                    z.write(f, DATA + rel)
                    prog.advance(task, f.stat().st_size)
        else:
            with open(dest, "wb") as fh, zstandard.ZstdCompressor(level=10).stream_writer(fh) as zw:
                with tarfile.open(fileobj=zw, mode="w|") as t:
                    info = tarfile.TarInfo(MANIFEST)
                    info.size = len(manifest)
                    t.addfile(info, io.BytesIO(manifest))
                    for rel, f in files:
                        t.add(f, DATA + rel, recursive=False)
                        prog.advance(task, f.stat().st_size)
    return dest


def list_snapshots(dest_root: Path) -> list[Path]:
    d = Path(dest_root)
    if not d.is_dir():
        return []
    return sorted(p for p in d.iterdir() if (p.is_dir() and (p / MANIFEST).exists()) or p.name.endswith((".zip", ".tar.zst")))


def read_manifest(snapshot: Path) -> dict:
    snapshot = Path(snapshot)
    if snapshot.is_dir():
        return json.loads((snapshot / MANIFEST).read_text())
    if snapshot.suffix == ".zip":
        with zipfile.ZipFile(snapshot) as z:
            return json.loads(z.read(MANIFEST))
    with open(snapshot, "rb") as fh, zstandard.ZstdDecompressor().stream_reader(fh) as zr:
        with tarfile.open(fileobj=zr, mode="r|") as t:
            for m in t:
                if m.name == MANIFEST:
                    return json.loads(t.extractfile(m).read())  # type: ignore[union-attr]
    raise BackupError(f"No manifest found in {snapshot}")


def _iter_snapshot(snapshot: Path):
    """Yield (relative path, size, binary file object)."""
    snapshot = Path(snapshot)
    if snapshot.is_dir():
        base = snapshot / "data"
        for f in sorted(base.rglob("*")):
            if f.is_file():
                with open(f, "rb") as fh:
                    yield f.relative_to(base).as_posix(), f.stat().st_size, fh
    elif snapshot.suffix == ".zip":
        with zipfile.ZipFile(snapshot) as z:
            for info in z.infolist():
                if info.filename.startswith(DATA) and not info.is_dir():
                    with z.open(info) as fh:
                        yield info.filename[len(DATA):], info.file_size, fh
    else:
        with open(snapshot, "rb") as raw, zstandard.ZstdDecompressor().stream_reader(raw) as zr:
            with tarfile.open(fileobj=zr, mode="r|") as t:
                for m in t:
                    if m.isfile() and m.name.startswith(DATA):
                        yield m.name[len(DATA):], m.size, t.extractfile(m)


def restore(
    snapshot: Path,
    ex: Executor,
    categories: list[str] | None = None,
    force: bool = False,
) -> None:
    """Restore selected categories from a snapshot via the (possibly dry-run) executor."""
    manifest = read_manifest(snapshot)
    snap_os = OSMode(manifest["os_mode"])
    if snap_os != ex.adapter.mode and not force:
        raise BackupError(
            f"Snapshot was taken on {get_adapter(snap_os).label} but the target is set to {ex.adapter.label}. "
            "Use --force to restore anyway."
        )
    allowed: list[str] | None = None
    if categories:
        allowed = [p.lower() for c in categories for p in ex.adapter.backup_map[c]]

    def selected(rel: str) -> bool:
        low = rel.lower()
        return allowed is None or any(low == a or low.startswith(a + "/") for a in allowed)

    # Preflight (dry-run: warn; real run: abort before writing anything).
    ex.ensure_space([size for rel, size, _ in _iter_snapshot(snapshot) if selected(rel)], "restore")
    count = 0
    for rel, size, fh in _iter_snapshot(snapshot):
        if not selected(rel):
            continue
        if ".." in rel.split("/") or rel.startswith("/"):
            raise BackupError(f"Unsafe path in snapshot: {rel}")
        ex.write_stream(ex.root.joinpath(*rel.split("/")), fh, size)
        count += 1
    if count == 0:
        raise BackupError("Snapshot contained nothing matching the selected categories")
