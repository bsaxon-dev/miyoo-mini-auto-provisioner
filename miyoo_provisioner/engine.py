"""Frontend-independent orchestration shared by the CLI and the GUI."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import httpx
from rich.console import Console
from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn

from . import backup as backup_mod, catalog, github, ports as ports_mod, roms, safety
from .adapters import OSAdapter
from .fsops import Executor, InsufficientSpaceError, human
from .profile import Profile

DEFAULT_BACKUP_DIR = Path("backups")


class Cancelled(Exception):
    pass


@dataclass
class RunReport:
    executor: Executor
    notes: list[str] = field(default_factory=list)  # rich-markup lines
    failures: list[str] = field(default_factory=list)
    snapshot: Path | None = None
    auto_snapshot: Path | None = None
    manual: list[str] = field(default_factory=list)


def auto_backup_saves(root: Path, adapter: OSAdapter, dest: Path | None, fmt: str, console: Console, dry_run: bool) -> Path | None:
    """Safety snapshot of Saves/ taken before the tool changes the card."""
    console.print("\n[bold]Safety backup of Saves/[/]")
    try:
        return backup_mod.create_backup(root, adapter, backup_mod.BackupSpec(["saves"]), dest or DEFAULT_BACKUP_DIR, fmt, dry_run, console)
    except backup_mod.NothingToBackup:
        console.print("  No saves on the card yet; nothing to back up.")
        return None


def install_ports(
    ex: Executor,
    selected: list[catalog.Port],
    game_data: dict,
    provided: set[str],
    cache_dir: Path,
    console: Console,
    cancel: Callable[[], bool] | None = None,
) -> tuple[dict[str, ports_mod.InstallResult], list[str], list[str]]:
    """Returns (results, failures, manual-install notes)."""
    results: dict[str, ports_mod.InstallResult] = {}
    failures: list[str] = []
    manual: list[str] = []
    with httpx.Client(timeout=30, follow_redirects=True) as client:
        for p in selected:
            if cancel and cancel():
                raise Cancelled()
            console.print(f"\n[bold]{p.name}[/]  ({p.upstream})")
            if p.status == "source-only":
                manual.append(f"{p.name}: source-only, no binary release. Install manually: {p.upstream}")
                continue
            try:
                asset = github.resolve_asset(p, ex.adapter.mode, client)
                console.print(f"  asset: {asset.name} ({human(asset.size)}) from {asset.tag}")
                if console.is_terminal:
                    with Progress(TextColumn("  downloading"), BarColumn(), DownloadColumn(), console=console, transient=True) as prog:
                        t = prog.add_task("dl", total=asset.size or None)
                        arc = github.download(asset, cache_dir, client, lambda d, tot: prog.update(t, completed=d, total=tot or None))
                else:  # GUI log / pipes: Rich would print nothing, so emit periodic text lines
                    arc = github.download(asset, cache_dir, client, github.TextProgress(console, p.name))
                res = ports_mod.install_archive(arc, p, ex)
            except github.NoArchiveError:
                manual.append(f"{p.name}: its release has no .zip/.tar.gz (e.g. .ipk or .7z). Install manually: {p.upstream}")
                console.print("  [yellow]Needs manual install (see summary).[/]")
                continue
            except (github.ReleaseError, httpx.HTTPError, catalog.CatalogError, InsufficientSpaceError, OSError) as e:
                failures.append(f"{p.name}: {e}")
                console.print(f"  [red]{e}[/]")
                continue
            results[p.name] = res
            gd = game_data.get(p.name)
            if gd:
                try:
                    n = ports_mod.copy_game_data(gd.source, gd.dest or res.install_dirs[0], ex)
                    provided.add(p.name)
                    res.notes.append(f"{n} game-data files copied from {gd.source}")
                except (FileNotFoundError, InsufficientSpaceError) as e:
                    failures.append(f"{p.name}: {e}")
            for n in res.notes:
                console.print(f"  [yellow]note:[/] {n}")
    return results, failures, manual


def run_profile(
    prof: Profile,
    adapter: OSAdapter,
    root: Path,
    *,
    dry_run: bool,
    cache_dir: Path,
    console: Console,
    do_backup: bool = False,
    offline: bool = False,
    extra_rom_sources: list[Path] | None = None,
    catalog_ports: list[catalog.Port] | None = None,
    cancel: Callable[[], bool] | None = None,
    restore_snapshot: Path | None = None,
    restore_categories: list[str] | None = None,
    restore_force: bool = False,
    auto_backup: bool = True,
    confirm_drive: str | None = None,
) -> RunReport:
    """Backup (optional) -> restore (optional) -> platforms -> ROM migration -> ports -> game data.

    Raises BackupError if the backup fails (nothing else has run by then) and Cancelled on cancel.
    """
    def check() -> None:
        if cancel and cancel():
            raise Cancelled()

    # microSD-only safeguard: re-checked here so no frontend can forget it. Raises UnsafeTargetError.
    if not dry_run and (restore_snapshot or prof.platforms or prof.rom_sources or prof.ports or extra_rom_sources):
        safety.ensure_writable(root, confirm_drive)

    snapshot = None
    if do_backup:
        bp = prof.backup
        snapshot = backup_mod.create_backup(
            root, adapter, backup_mod.BackupSpec(bp.categories, bp.platforms, bp.emus),
            bp.dest or DEFAULT_BACKUP_DIR, bp.format, dry_run, console,
        )
    check()

    ex = Executor(root, adapter, dry_run=dry_run, console=console, show_each=dry_run)
    rep = RunReport(ex, snapshot=snapshot)
    writes = bool(restore_snapshot or prof.platforms or prof.rom_sources or prof.ports or extra_rom_sources)
    explicit_saves = do_backup and "saves" in prof.backup.categories
    if auto_backup and writes and not explicit_saves:
        rep.auto_snapshot = auto_backup_saves(root, adapter, prof.backup.dest, prof.backup.format, console, dry_run)
    check()
    if restore_snapshot:
        console.print(f"\n[bold]Restore[/] {restore_snapshot}")
        backup_mod.restore(Path(restore_snapshot), ex, restore_categories, restore_force)
    check()
    codes = [p.code for p in prof.platforms]
    if codes:
        console.print("\n[bold]Platforms[/]")
        cores = {p.code: p.core for p in prof.platforms if p.core}
        rep.notes += [f"[yellow]{m}[/]" for m in roms.provision_platforms(codes, ex, cores)]
    check()

    sources = [(rs.path, rs.aliases) for rs in prof.rom_sources] + [(p, {}) for p in (extra_rom_sources or [])]
    if sources:
        console.print("\n[bold]ROM migration[/]")
        r = roms.migrate(sources, ex, prof.collision, prof.checksum_algo, set(codes) or None)
        rep.notes.append(roms.summary_line(r, dry_run, adapter.label))
    check()

    if prof.ports:
        console.print("\n[bold]Ports[/]")
        plist = catalog_ports if catalog_ports is not None else catalog.fetch_catalog(cache_dir, offline=offline)[0]
        selected, missing = catalog.find_by_names(plist, prof.ports)
        rep.notes += [f"[red]Unknown/ambiguous port: {m}[/]" for m in missing]
        provided: set[str] = set()
        results, failures, manual = install_ports(ex, selected, prof.game_data_sources, provided, cache_dir, console, cancel)
        rep.failures, rep.manual = failures, manual
        rep.notes += [f"[red]FAILED: {f}[/]" for f in failures]
        rep.notes += [f"[yellow]MANUAL INSTALL: {m}[/]" for m in manual]
        cl = ports_mod.checklist(selected, results, provided)
        if cl:
            rep.notes += ["", "[bold]Game data checklist[/]", *cl]
    return rep
