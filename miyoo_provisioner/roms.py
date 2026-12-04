"""Multi-source ROM migration and platform folder management."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .adapters import OSAdapter
from .fsops import Executor, file_hash, is_junk

DEFAULT_ALIASES: dict[str, str] = {
    "fc": "FC", "nes": "FC", "famicom": "FC", "nintendo": "FC",
    "sfc": "SFC", "snes": "SFC", "super nintendo": "SFC", "super famicom": "SFC",
    "gb": "GB", "gameboy": "GB", "game boy": "GB",
    "gbc": "GBC", "gameboycolor": "GBC", "game boy color": "GBC",
    "gba": "GBA", "gameboyadvance": "GBA", "game boy advance": "GBA",
    "md": "MD", "megadrive": "MD", "mega drive": "MD", "genesis": "MD", "sega genesis": "MD",
    "ps": "PS", "psx": "PS", "ps1": "PS", "playstation": "PS", "sony playstation": "PS",
    "arcade": "ARCADE", "fbneo": "ARCADE", "fba": "ARCADE", "mame": "ARCADE", "cps1": "ARCADE", "cps2": "ARCADE",
    "neogeo": "NEOGEO", "neo geo": "NEOGEO", "ngp": "NEOGEO",
    "ports": "PORTS",
}

EXTENSIONS: dict[str, set[str]] = {
    "FC": {".nes", ".fds", ".unf", ".zip", ".7z"},
    "SFC": {".sfc", ".smc", ".fig", ".swc", ".zip", ".7z"},
    "GB": {".gb", ".zip", ".7z"},
    "GBC": {".gbc", ".gb", ".zip", ".7z"},
    "GBA": {".gba", ".zip", ".7z"},
    "MD": {".md", ".gen", ".smd", ".bin", ".zip", ".7z"},
    "PS": {".chd", ".pbp", ".cue", ".bin", ".iso", ".img", ".m3u", ".zip"},
    "ARCADE": {".zip", ".7z"},
    "NEOGEO": {".zip", ".7z"},
    "PORTS": {".sh", ".zip"},
}


@dataclass
class RomFile:
    src: Path
    code: str
    rel: Path  # path relative to the platform folder


def build_aliases(extra: dict[str, str] | None = None) -> dict[str, str]:
    a = dict(DEFAULT_ALIASES)
    for k, v in (extra or {}).items():
        a[k.lower()] = v.upper()
    return a


def scan_source(source: Path, aliases: dict[str, str], enabled: set[str] | None = None) -> list[RomFile]:
    """Find ROMs below `source`, mapping sub-folders (or the source itself) onto platform codes."""
    source = Path(source)
    out: list[RomFile] = []
    candidates: list[tuple[Path, str]] = []
    own = aliases.get(source.name.lower())
    if own:
        candidates.append((source, own))
    if source.is_dir():
        for d in sorted(p for p in source.iterdir() if p.is_dir()):
            code = aliases.get(d.name.lower())
            if code:
                candidates.append((d, code))
    for folder, code in candidates:
        if enabled is not None and code not in enabled:
            continue
        exts = EXTENSIONS.get(code, set())
        for f in sorted(folder.rglob("*")):
            if f.is_file() and not is_junk(f.name) and f.suffix.lower() in exts:
                out.append(RomFile(f, code, f.relative_to(folder)))
    return out


def decide(src: Path, dst: Path, collision: str, algo: str = "sha1") -> tuple[bool, str]:
    """Return (copy?, reason) according to the collision rule."""
    if not dst.exists():
        return True, "new"
    if collision == "overwrite-all":
        return True, "overwrite-all"
    if collision == "overwrite-newer":
        return (src.stat().st_mtime > dst.stat().st_mtime), "newer" if src.stat().st_mtime > dst.stat().st_mtime else "not newer"
    if collision == "checksum":
        if src.stat().st_size != dst.stat().st_size:
            return True, "size differs"
        same = file_hash(src, algo) == file_hash(dst, algo)
        return (not same), "identical" if same else f"{algo} differs"
    return False, "exists"


@dataclass
class MigrationReport:
    copied: int = 0
    skipped: int = 0
    unsupported: int = 0


def migrate(
    sources: list[tuple[Path, dict[str, str]]],
    ex: Executor,
    collision: str = "skip",
    algo: str = "sha1",
    enabled: set[str] | None = None,
) -> MigrationReport:
    adapter: OSAdapter = ex.adapter
    rep = MigrationReport()
    plan: list[tuple[RomFile, Path, bool, str]] = []
    for source, extra in sources:
        for rom in scan_source(source, build_aliases(extra), enabled):
            if not adapter.supports(rom.code):
                rep.unsupported += 1
                continue
            dst = adapter.abs(ex.root, adapter.rom_dir(rom.code)) / rom.rel
            go, reason = decide(rom.src, dst, collision, algo)
            plan.append((rom, dst, go, reason))
    # Preflight: abort (real run) or warn (dry-run) before anything is copied.
    ex.ensure_space([r.src.stat().st_size for r, _, go, _ in plan if go], "ROM migration")
    for rom, dst, go, reason in plan:
        if not go:
            ex.skip(dst, reason, rom.src.stat().st_size)
            rep.skipped += 1
        elif ex.copy_file(rom.src, dst, overwrite=True):
            rep.copied += 1
        else:
            rep.skipped += 1  # e.g. larger than the FAT32 4 GiB limit
    return rep


def summary_line(rep: MigrationReport, dry_run: bool, label: str) -> str:
    c, s = ("would copy", "would skip") if dry_run else ("copied", "skipped")
    return f"ROMs: {rep.copied} {c}, {rep.skipped} {s}, {rep.unsupported} unsupported on {label}"


def provision_platforms(codes: list[str], ex: Executor, cores: dict[str, str] | None = None) -> list[str]:
    """Ensure Roms/<CODE> folders exist for enabled platforms; return advisory messages."""
    adapter = ex.adapter
    msgs: list[str] = []
    for code in codes:
        if not adapter.supports(code):
            msgs.append(f"{code}: not supported on {adapter.label}; skipped")
            continue
        ex.mkdir(adapter.abs(ex.root, adapter.rom_dir(code)))
        if cores and cores.get(code):
            msgs.append(f"{code}: requested core '{cores[code]}' was NOT applied (core switching is not implemented; set it on the device)")
        emu = adapter.abs(ex.root, adapter.emu_dir_for(code))
        if code != "PORTS" and not emu.exists():
            msgs.append(f"{code}: no emulator folder at {adapter.emu_dir_for(code)} (install the core/emulator package for this platform)")
    return msgs
