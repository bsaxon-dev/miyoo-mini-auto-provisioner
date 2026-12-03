"""Frontend-independent orchestration shared by the CLI and the GUI."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import httpx
from rich.console import Console
from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn

from . import backup as backup_mod, catalog, github, ports as ports_mod, roms
from .adapters import OSAdapter
from .fsops import Executor, human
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


def install_ports(
    ex: Executor,
    selected: list[catalog.Port],
    game_data: dict,
    provided: set[str],
    cache_dir: Path,
    console: Console,
    cancel: Callable[[], bool] | None = None,
) -> tuple[dict[str, ports_mod.InstallResult], list[str]]:
    results: dict[str, ports_mod.InstallResult] = {}
    failures: list[str] = []
    with httpx.Client(timeout=30, follow_redirects=True) as client:
        for p in selected:
            if cancel and cancel():
                raise Cancelled()
            console.print(f"\n[bold]{p.name}[/]  ({p.upstream})")
            if p.status == "source-only":
                failures.append(f"{p.name}: source-only, no binary release")
                continue
            try:
                asset = github.resolve_asset(p, ex.adapter.mode, client)
                console.print(f"  asset: {asset.name} ({human(asset.size)}) from {asset.tag}")
                with Progress(TextColumn("  downloading"), BarColumn(), DownloadColumn(), console=console, transient=True) as prog:
                    t = prog.add_task("dl", total=asset.size or None)
                    arc = github.download(asset, cache_dir, client, lambda d, tot: prog.update(t, completed=d, total=tot or None))
                res = ports_mod.install_archive(arc, p, ex)
            except (github.ReleaseError, httpx.HTTPError, catalog.CatalogError, OSError) as e:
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
                except FileNotFoundError as e:
                    failures.append(f"{p.name}: {e}")
            for n in res.notes:
                console.print(f"  [yellow]note:[/] {n}")
    return results, failures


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
) -> RunReport:
    """Backup (optional) -> restore (optional) -> platforms -> ROM migration -> ports -> game data.

    Raises BackupError if the backup fails (nothing else has run by then) and Cancelled on cancel.
    """
    def check() -> None:
        if cancel and cancel():
            raise Cancelled()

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
        rep.notes.append(f"ROMs: {r.copied} copied, {r.skipped} skipped, {r.unsupported} unsupported on {adapter.label}")
    check()

    if prof.ports:
        console.print("\n[bold]Ports[/]")
        plist = catalog_ports if catalog_ports is not None else catalog.fetch_catalog(cache_dir, offline=offline)[0]
        selected, missing = catalog.find_by_names(plist, prof.ports)
        rep.notes += [f"[red]Unknown/ambiguous port: {m}[/]" for m in missing]
        provided: set[str] = set()
        results, failures = install_ports(ex, selected, prof.game_data_sources, provided, cache_dir, console, cancel)
        rep.failures = failures
        rep.notes += [f"[red]FAILED: {f}[/]" for f in failures]
        cl = ports_mod.checklist(selected, results, provided)
        if cl:
            rep.notes += ["", "[bold]Game data checklist[/]", *cl]
    return rep
