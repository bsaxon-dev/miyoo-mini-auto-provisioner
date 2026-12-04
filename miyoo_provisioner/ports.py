"""Port archive normalisation / installation and BYOD game-data handling."""
from __future__ import annotations

import tarfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .adapters import OSAdapter, OSMode
from .catalog import Port
from .fsops import Executor, ProtectedPathError, is_junk


@dataclass
class InstallResult:
    port: str
    ok: bool = True
    install_dirs: list[str] = field(default_factory=list)
    files: int = 0
    skipped: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: str = ""


@dataclass
class Member:
    name: str
    size: int
    opener: object  # callable -> binary file object


def _iter_archive(path: Path):
    """Yield Members of a zip / tar archive (opener returns a context-managed stream)."""
    p = str(path).lower()
    if p.endswith(".zip"):
        z = zipfile.ZipFile(path)
        for info in z.infolist():
            if not info.is_dir():
                yield Member(info.filename, info.file_size, lambda i=info: z.open(i))
    else:
        t = tarfile.open(path)
        for m in t.getmembers():
            if m.isfile():
                yield Member(m.name, m.size, lambda m=m: t.extractfile(m))


def _safe_parts(name: str) -> list[str] | None:
    name = name.replace("\\", "/")
    if name.startswith("/") or (len(name) > 1 and name[1] == ":"):
        return None
    parts = [p for p in PurePosixPath(name).parts if p not in ("", ".")]
    if ".." in parts or not parts:
        return None
    return parts


def map_members(names: list[str], adapter: OSAdapter, slug: str) -> tuple[dict[str, str], list[str]]:
    """Map archive member names to SD-relative destinations.

    Archives built for OnionOS usually carry SD-root-relative folders (`Roms/PORTS/...`, `App/...`).
    When such roots are found (optionally under one wrapper dir) the layout is preserved with canonical
    casing; otherwise everything is placed under `<ports_dir>/<slug>/`.
    Returns (mapping, ignored member names).
    """
    roots = adapter.archive_roots
    parsed = {n: _safe_parts(n) for n in names}
    unsafe = [n for n, p in parsed.items() if p is None]
    parsed = {n: p for n, p in parsed.items() if p is not None}

    def rooted(parts: list[str]) -> list[str] | None:
        for i in (0, 1):
            if len(parts) > i + 1 and parts[i].lower() in roots:
                return [roots[parts[i].lower()], *parts[i + 1:]]
        return None

    rooted_map = {n: rooted(p) for n, p in parsed.items()}
    mapping: dict[str, str] = {}
    ignored = list(unsafe)
    if any(v for v in rooted_map.values()):
        for n, r in rooted_map.items():
            if r:
                mapping[n] = "/".join(r)
            else:
                ignored.append(n)
    else:
        tops = {p[0] for p in parsed.values()}
        strip = 1 if len(tops) == 1 and all(len(p) > 1 for p in parsed.values()) else 0
        for n, p in parsed.items():
            mapping[n] = "/".join([*adapter.ports_dir.split("/"), slug, *p[strip:]])
    return mapping, ignored


def _install_dirs(dests: list[str], adapter: OSAdapter, slug: str) -> list[str]:
    """Directories holding the game itself (where owned game data belongs).

    Onion-style archives use `Roms/PORTS/Games/<Name>/` (plus Imgs/Manuals/Shortcuts
    helper folders); other archives use `<ports_dir>/<Name>/` or `App/<Name>/`.
    """
    out: dict[str, None] = {}
    helpers = {"imgs", "manuals", "shortcuts"}
    for d in dests:
        parts = d.split("/")
        for base in (adapter.ports_dir, adapter.apps_dir):
            bp = base.split("/")
            if parts[: len(bp)] != bp or len(parts) <= len(bp) + 1:
                continue
            depth = len(bp) + 1
            sub = parts[len(bp)].lower()
            if sub in helpers:
                continue
            if sub == "games":
                if len(parts) <= depth + 1:
                    continue
                depth += 1
            out["/".join(parts[:depth])] = None
    return list(out) or [f"{adapter.ports_dir}/{slug}"]


def install_archive(archive: Path, port: Port, ex: Executor) -> InstallResult:
    adapter = ex.adapter
    res = InstallResult(port.name)
    members = [m for m in _iter_archive(archive) if not is_junk(PurePosixPath(m.name).name)]
    mapping, ignored = map_members([m.name for m in members], adapter, port.slug)
    if ignored:
        res.notes.append(f"{len(ignored)} archive entries outside the expected layout were ignored")
    dests = list(mapping.values())
    res.install_dirs = _install_dirs(dests, adapter, port.slug)
    ex.ensure_space([m.size for m in members if m.name in mapping], f"port {port.name}")
    for m in members:
        dest_rel = mapping.get(m.name)
        if dest_rel is None:
            continue
        dst = ex.adapter.abs(ex.root, dest_rel)
        try:
            with m.opener() as fh:  # type: ignore[operator]
                if ex.write_stream(dst, fh, m.size):
                    res.files += 1
        except ProtectedPathError:
            res.skipped.append(dest_rel)
    if res.skipped:
        res.notes.append(f"{len(res.skipped)} files skipped (protected {adapter.label} paths)")
    if adapter.mode is OSMode.stock:
        res.notes.append("Launch layout is OnionOS-style (Roms/PORTS + .sh); stock firmware has no PORTS launcher - add an App/ entry or launcher manually.")
    return res


def copy_game_data(source: Path, dest_rel: str, ex: Executor) -> int:
    """Copy a legally-owned game-data tree (BYOD) into place. Existing files are kept."""
    source = Path(source)
    if not source.exists():
        raise FileNotFoundError(f"game data source not found: {source}")
    n = 0
    base = ex.adapter.abs(ex.root, dest_rel)
    files = [source] if source.is_file() else [f for f in sorted(source.rglob("*")) if f.is_file() and not is_junk(f.name)]
    plan = [(f, base / f.name if source.is_file() else base / f.relative_to(source)) for f in files]
    ex.ensure_space([f.stat().st_size for f, dst in plan if not dst.exists()], "game data")
    for f, dst in plan:
        if ex.copy_file(f, dst, overwrite=False):
            n += 1
    return n


def checklist(ports: list[Port], results: dict[str, InstallResult], provided: set[str]) -> list[str]:
    """Post-run checklist for ports that need user-supplied game files."""
    lines = []
    for p in ports:
        if not p.requires_game_data or p.name in provided:
            continue
        r = results.get(p.name)
        if r and r.install_dirs:
            lines.append(f"{p.name}: copy your own game data into  {r.install_dirs[0]}/   -- {p.notes}")
        else:
            lines.append(f"{p.name}: NOT INSTALLED; once installed, add your own game data -- {p.notes}")
    return lines
