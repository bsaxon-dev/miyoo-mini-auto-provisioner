"""miyoo-provisioner command line interface."""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import httpx
import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn
from rich.prompt import Confirm, IntPrompt, Prompt
from rich.table import Table

from . import __version__, backup as backup_mod, catalog, detect, ports as ports_mod, roms, safety
from .engine import DEFAULT_BACKUP_DIR, auto_backup_saves, install_ports, run_profile
from .adapters import BACKUP_CATEGORIES, PLATFORM_CODES, OSAdapter, OSMode, get_adapter
from .fsops import Executor, InsufficientSpaceError, human
from .profile import BackupProfile, PlatformSpec, Profile, RomSource, load_profile, save_profile

console = Console()
app = typer.Typer(help="Back up, configure and provision Miyoo Mini SD cards (OnionOS / Stock OS).", no_args_is_help=True, add_completion=False)
ports_app = typer.Typer(help="Browse and install homebrew ports from MiyooMini-Ports.", no_args_is_help=True)
app.add_typer(ports_app, name="ports")



@dataclass
class State:
    dry_run: bool = False
    cache_dir: Path = catalog.DEFAULT_CACHE
    yes: bool = False
    auto_backup: bool = True
    confirm_drive: Optional[str] = None


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _version_cb(value: bool) -> None:
    if value:
        console.print(__version__)
        raise typer.Exit()


@app.callback()
def main(
    ctx: typer.Context,
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview every change with size estimates; touch nothing."),
    cache_dir: Path = typer.Option(catalog.DEFAULT_CACHE, "--cache-dir", help="Local staging cache."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Assume yes for confirmations (non-interactive)."),
    no_auto_backup: bool = typer.Option(False, "--no-auto-backup", help="Skip the automatic Saves/ safety backup before writes."),
    confirm_drive: Optional[str] = typer.Option(None, "--confirm-drive", help="Type the drive name (e.g. G:) to override the microSD-only safeguard for an unusual card reader."),
    version: bool = typer.Option(False, "--version", callback=_version_cb, is_eager=True, help="Show version and exit."),
) -> None:
    ctx.obj = State(dry_run, cache_dir, yes, not no_auto_backup, confirm_drive)


# ---------------------------------------------------------------- context
def prompt_os() -> OSMode:
    console.print("\n[bold]Which firmware is this SD card for?[/]")
    console.print("  1. OnionOS   (custom firmware)")
    console.print("  2. Stock OS  (Miyoo stock firmware)")
    return {1: OSMode.onionos, 2: OSMode.stock}[IntPrompt.ask("Choose", choices=["1", "2"], default=1)]


def resolve_os(os_opt: Optional[OSMode], profile: Optional[Profile]) -> OSMode:
    if os_opt:
        return os_opt
    if profile and profile.os_mode:
        return profile.os_mode
    if interactive():
        return prompt_os()
    console.print("[red]Firmware not set: pass --os <stock|onionos> or set os_mode in the profile.[/]")
    raise typer.Exit(2)


def resolve_target(target: Optional[Path], profile: Optional[Profile], st: State) -> Path:
    if target:
        return target
    if profile and profile.target:
        return profile.target
    drives = detect.list_candidate_drives()
    if not drives:
        console.print("[red]No SD card found. Use --target <path>.[/]")
        raise typer.Exit(2)
    if len(drives) == 1 or not interactive():
        if len(drives) > 1:
            console.print("[red]Several candidate drives found; pass --target explicitly:[/] " + ", ".join(str(d.path) for d in drives))
            raise typer.Exit(2)
        d = drives[0]
        if interactive() and not st.yes and not Confirm.ask(f"Use detected drive {d.path} ({d.label or 'unlabelled'})?", default=True):
            raise typer.Exit(1)
        return d.path
    for i, d in enumerate(drives, 1):
        console.print(f"  {i}. {d.path}  {d.label}  {'(removable)' if d.removable else ''}")
    return drives[IntPrompt.ask("Choose drive", choices=[str(i) for i in range(1, len(drives) + 1)]) - 1].path


def header(adapter: OSAdapter, target: Path, st: State, title: str) -> None:
    mode = "[yellow]DRY RUN[/] " if st.dry_run else ""
    console.print(Panel(f"{mode}[bold]{title}[/]\nFirmware: [bold cyan]{adapter.label}[/]   Target: [bold]{target}[/]", title=f"miyoo-provisioner {__version__}"))
    if not adapter.verified:
        console.print(f"[yellow]Experimental: the {adapter.label} layout is not verified on real hardware. Use --dry-run first and keep a backup.[/]")


def check_card(st: State, target: Path, writes: bool) -> None:
    """microSD-only safeguard: identify the device and refuse unsafe write targets."""
    chk = safety.check_target(target)
    console.print(f"Card: {chk.info.describe()}")
    for w in chk.warnings:
        console.print(f"[yellow]Check:[/] {w}")
    if not writes:
        return
    try:
        safety.ensure_writable(target, st.confirm_drive)
    except safety.UnsafeTargetError as e:
        if st.dry_run:
            console.print(f"[yellow]Dry run: a real run would be refused. {e}[/]")
            return
        console.print(f"[red]{e}[/]")
        if e.overridable and interactive():
            typed = Prompt.ask(f"To write to this drive anyway, type its name exactly ({e.check.phrase})", default="")
            try:
                safety.ensure_writable(target, typed)
            except safety.UnsafeTargetError:
                console.print("[red]Confirmation did not match; nothing was written.[/]")
                raise typer.Exit(1)
            st.confirm_drive = typed
            return
        raise typer.Exit(1)


def setup(st: State, os_opt, target_opt, profile: Optional[Profile], title: str, require_target: bool = True, writes: bool = True):
    mode = resolve_os(os_opt, profile)
    adapter = get_adapter(mode)
    target = resolve_target(target_opt, profile, st)
    warns = detect.validate(target, adapter)
    header(adapter, target, st, title)
    for w in warns:
        console.print(f"[yellow]Warning:[/] {w}")
    check_card(st, target, writes)
    # Only a real conflict (card clearly belongs to the other firmware) blocks; a blank or
    # unrecognised card is normal when provisioning or restoring onto a fresh SD card.
    guess = detect.analyze(target).guess
    conflict = guess not in ("unknown", adapter.mode.value)
    if conflict and not st.dry_run and not st.yes:
        if not interactive() or not Confirm.ask("Continue anyway?", default=False):
            console.print("[red]Aborted due to layout mismatch (use --yes to override).[/]")
            raise typer.Exit(1)
    return adapter, target


def safety_backup(st: State, adapter: OSAdapter, root: Path, prof: Optional[Profile] = None) -> None:
    """Automatic Saves/ snapshot before commands that write to the card (skip with --no-auto-backup)."""
    if not st.auto_backup:
        return
    bp = prof.backup if prof else None
    try:
        auto_backup_saves(root, adapter, bp.dest if bp else None, "zip", console, st.dry_run)
    except backup_mod.BackupError as e:
        console.print(f"[red]Safety backup failed, aborting before any change: {e}[/]")
        raise typer.Exit(1)


def make_executor(st: State, adapter: OSAdapter, target: Path) -> Executor:
    return Executor(target, adapter, dry_run=st.dry_run, console=console, show_each=st.dry_run)


def load_prof(path: Optional[Path]) -> Optional[Profile]:
    if not path:
        return None
    try:
        return load_profile(path)
    except Exception as e:  # pydantic / yaml / io errors
        console.print(f"[red]Cannot load profile {path}: {e}[/]")
        raise typer.Exit(2)


def summary(ex: Executor, st: State, extra: list[str] | None = None) -> None:
    t = ex.totals()
    tbl = Table(title="Summary" + (" (dry-run: nothing was written)" if st.dry_run else ""))
    tbl.add_column("Item")
    tbl.add_column("Value", justify="right")
    tbl.add_row("Firmware", ex.adapter.label)
    tbl.add_row("Files " + ("to write" if st.dry_run else "written"), str(t["files"]))
    tbl.add_row("Data", human(t["bytes"]))
    tbl.add_row("Folders created", str(t["mkdir"]))
    tbl.add_row("Skipped", str(t["skipped"]))
    tbl.add_row("Refused (protected)", str(t["refused"]))
    console.print(tbl)
    for w in ex.warnings:
        console.print(f"[yellow]Warning:[/] {w}")
    for line in extra or []:
        console.print(line)


OS_OPT = typer.Option(None, "--os", help="Firmware: stock | onionos (otherwise ask).")
TARGET_OPT = typer.Option(None, "--target", help="SD card root (otherwise auto-detect).")
PROFILE_OPT = typer.Option(None, "--profile", "-p", help="provision-profile.yaml")


def _dry(ctx: typer.Context, local: bool) -> State:
    st: State = ctx.obj
    if local:
        st.dry_run = True
    return st


# ---------------------------------------------------------------- gui
@app.command()
def gui() -> None:
    """Open the step-by-step graphical wizard."""
    try:
        from .gui import main as gui_main
    except ImportError as e:  # tkinter missing (e.g. Linux without python3-tk)
        console.print(f"[red]The GUI needs tkinter ({e}). On Debian/Ubuntu: sudo apt install python3-tk[/]")
        raise typer.Exit(1)
    gui_main()


# ---------------------------------------------------------------- init
@app.command()
def init(
    ctx: typer.Context,
    out: Path = typer.Option(Path("provision-profile.yaml"), "--out", "-o"),
    os_mode: Optional[OSMode] = OS_OPT,
    force: bool = typer.Option(False, "--force"),
) -> None:
    """Create a starter provision-profile.yaml (asks Stock OS vs OnionOS)."""
    if out.exists() and not force:
        console.print(f"[red]{out} exists; use --force to overwrite.[/]")
        raise typer.Exit(1)
    mode = resolve_os(os_mode, None)
    adapter = get_adapter(mode)
    codes = [c for c in ("FC", "SFC", "GB", "GBC", "GBA", "MD", "PS", "PORTS") if adapter.supports(c)]
    prof = Profile(
        os_mode=mode,
        backup=BackupProfile(categories=["saves", "bios", "configs"]),
        platforms=[PlatformSpec(code=c) for c in codes],
        rom_sources=[RomSource(path=Path("D:/ROMs"))],
    )
    save_profile(prof, out)
    console.print(f"Wrote [bold]{out}[/] for {adapter.label}. Edit it, then run: miyoo-provisioner apply --profile {out} --target <SD>")


# ---------------------------------------------------------------- scan
@app.command()
def scan(
    ctx: typer.Context,
    target: Optional[Path] = TARGET_OPT,
    os_mode: Optional[OSMode] = OS_OPT,
) -> None:
    """List candidate SD cards and report which firmware layout each looks like."""
    st: State = ctx.obj
    cands = [detect.Drive(target)] if target else detect.list_candidate_drives()
    if not cands:
        console.print("[yellow]No candidate drives found.[/]")
        raise typer.Exit(1)
    tbl = Table(title="SD card candidates")
    for c in ("Path", "Label", "Detected", "OnionOS markers", "Stock markers", "Check"):
        tbl.add_column(c)
    for d in cands:
        det = detect.analyze(d.path)
        chk = ""
        if os_mode:
            w = detect.validate(d.path, get_adapter(os_mode))
            chk = "[green]OK[/]" if not w else "[yellow]" + "; ".join(w) + "[/]"
        tbl.add_row(str(d.path), d.label, det.guess, ", ".join(det.onion_hits), ", ".join(det.stock_hits), chk)
    console.print(tbl)


# ---------------------------------------------------------------- backup / restore
def parse_selection(text: str, options: list[str]) -> list[str]:
    """Parse '1,3-4', 'all' or option names into a de-duplicated list of options."""
    text = text.strip()
    if text.lower() == "all":
        return list(options)
    out: list[str] = []
    for part in (x.strip() for x in text.split(",") if x.strip()):
        lo, sep, hi = part.partition("-")
        if lo.isdigit() and (not sep or hi.isdigit()):
            picks = [options[n - 1] for n in range(int(lo), int(hi or lo) + 1) if 1 <= n <= len(options)]
        else:
            picks = [o for o in options if o.lower() == part.lower()]
        if not picks:
            raise ValueError(f"Unrecognised selection: {part}")
        out += [p for p in picks if p not in out]
    return out


def _ask_list(title: str, options: list[str], default: str) -> list[str]:
    console.print(f"\n[bold]{title}[/]")
    for i, o in enumerate(options, 1):
        console.print(f"  {i}. {o}")
    while True:
        try:
            return parse_selection(Prompt.ask("Select (numbers, ranges, names or 'all')", default=default), options)
        except ValueError as e:
            console.print(f"[red]{e}[/]")


def backup_checklist(root: Path, adapter: OSAdapter) -> backup_mod.BackupSpec:
    """Interactive category checklist, narrowing roms / emus to specific folders on request."""
    cats = _ask_list("Backup categories", list(BACKUP_CATEGORIES), "1")
    platforms: list[str] = []
    emus: list[str] = []
    for cat, attr, store in (("roms", adapter.roms_dir, platforms), ("emus", adapter.emu_dir, emus)):
        d = adapter.abs(root, attr)
        if cat in cats and d.is_dir():
            names = sorted(p.name for p in d.iterdir() if p.is_dir())
            if names and Confirm.ask(f"Limit '{cat}' to specific folders?", default=False):
                store += _ask_list(f"{cat} folders", names, "all")
    return backup_mod.BackupSpec(cats, platforms, emus)


def _spec(categories: Optional[str], platforms: Optional[str], emus: Optional[str], profile: Optional[Profile], root: Path, adapter: OSAdapter) -> tuple[backup_mod.BackupSpec, str, Optional[Path]]:
    bp = profile.backup if profile else BackupProfile()
    if categories is None and not profile and not platforms and not emus and interactive():
        return backup_checklist(root, adapter), bp.format, bp.dest
    cats = [c.strip() for c in categories.split(",")] if categories else list(bp.categories)
    bad = [c for c in cats if c not in BACKUP_CATEGORIES]
    if bad:
        console.print(f"[red]Unknown categories: {bad}. Valid: {', '.join(BACKUP_CATEGORIES)}[/]")
        raise typer.Exit(2)
    plats = [p.strip() for p in platforms.split(",")] if platforms else list(bp.platforms)
    es = [e.strip() for e in emus.split(",")] if emus else list(bp.emus)
    return backup_mod.BackupSpec(cats, plats, es), bp.format, bp.dest


@app.command()
def backup(
    ctx: typer.Context,
    target: Optional[Path] = TARGET_OPT,
    os_mode: Optional[OSMode] = OS_OPT,
    profile: Optional[Path] = PROFILE_OPT,
    categories: Optional[str] = typer.Option(None, "--categories", "-c", help="saves,bios,configs,emus,roms,apps (default: saves)"),
    platforms: Optional[str] = typer.Option(None, "--platforms", help="Limit 'roms' to these folders, e.g. GBA,PS"),
    emus: Optional[str] = typer.Option(None, "--emus", help="Limit 'emus' to these Emu folders"),
    fmt: Optional[str] = typer.Option(None, "--format", help="dir | zip | tar.zst"),
    dest: Optional[Path] = typer.Option(None, "--dest", help="Backup root (default ./backups)"),
    restore_from: Optional[Path] = typer.Option(None, "--restore", help="Restore this snapshot instead of backing up."),
    force: bool = typer.Option(False, "--force", help="Restore even if the snapshot OS differs."),
    dry: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Create a timestamped snapshot (or restore one with --restore)."""
    st = _dry(ctx, dry)
    prof = load_prof(profile)
    adapter, root = setup(st, os_mode, target, prof, "Restore" if restore_from else "Backup", writes=bool(restore_from))
    if restore_from:
        _do_restore(st, adapter, root, restore_from, categories, force)
        return
    spec, pfmt, pdest = _spec(categories, platforms, emus, prof, root, adapter)
    fmt = fmt or pfmt
    if fmt not in ("dir", "zip", "tar.zst"):
        console.print("[red]--format must be dir, zip or tar.zst[/]")
        raise typer.Exit(2)
    try:
        path = backup_mod.create_backup(root, adapter, spec, dest or pdest or DEFAULT_BACKUP_DIR, fmt, st.dry_run, console)
    except backup_mod.BackupError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1)
    console.print(f"[green]Snapshot: {path}[/]" if path else "[yellow]Dry-run only; no snapshot written.[/]")


@app.command()
def restore(
    ctx: typer.Context,
    snapshot: Path = typer.Argument(..., help="Snapshot dir / .zip / .tar.zst"),
    target: Optional[Path] = TARGET_OPT,
    os_mode: Optional[OSMode] = OS_OPT,
    categories: Optional[str] = typer.Option(None, "--categories", "-c"),
    force: bool = typer.Option(False, "--force"),
    dry: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Restore selected categories from a snapshot back to the SD card."""
    st = _dry(ctx, dry)
    adapter, root = setup(st, os_mode, target, None, "Restore")
    _do_restore(st, adapter, root, snapshot, categories, force)


def _do_restore(st: State, adapter: OSAdapter, root: Path, snapshot: Path, categories: Optional[str], force: bool) -> None:
    cats = [c.strip() for c in categories.split(",")] if categories else None
    ex = make_executor(st, adapter, root)
    if not st.dry_run and not st.yes and interactive() and not Confirm.ask(f"Restore {snapshot} onto {root}? Existing files will be overwritten.", default=False):
        raise typer.Exit(1)
    safety_backup(st, adapter, root)
    try:
        backup_mod.restore(snapshot, ex, cats, force)
    except (backup_mod.BackupError, InsufficientSpaceError, FileNotFoundError, KeyError) as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1)
    summary(ex, st)


# ---------------------------------------------------------------- ports
def _catalog(st: State, offline: bool):
    try:
        plist, src = catalog.fetch_catalog(st.cache_dir, offline=offline)
    except catalog.CatalogError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1)
    if src == "cache":
        console.print("[yellow]Using cached catalog (offline or fetch failed).[/]")
    return plist


@ports_app.command("list")
def ports_list(
    ctx: typer.Context,
    query: str = typer.Argument("", help="Search text"),
    category: Optional[str] = typer.Option(None, "--category"),
    assets: Optional[str] = typer.Option(None, "--assets", help="free | owned"),
    status: Optional[str] = typer.Option(None, "--status"),
    os_mode: OSMode = typer.Option(OSMode.onionos, "--os"),
    offline: bool = typer.Option(False, "--offline"),
) -> None:
    """Search / filter the port catalog."""
    found = catalog.search(_catalog(ctx.obj, offline), query, category, assets, status)
    _print_ports(found, os_mode)


def _print_ports(found: list[catalog.Port], mode: OSMode) -> None:
    tbl = Table(title=f"{len(found)} ports")
    for c in ("#", "Name", "Category", "Status", "Game files", "OS note", "Repository"):
        tbl.add_column(c, overflow="fold")
    for i, p in enumerate(found, 1):
        tbl.add_row(str(i), p.name, ", ".join(p.categories), p.status, "[yellow]your own[/]" if p.requires_game_data else "[green]none[/]", p.os_note(mode), p.upstream)
    console.print(tbl)


def pick_ports(plist: list[catalog.Port], mode: OSMode) -> list[catalog.Port]:
    """Interactive search + multi-select."""
    chosen: list[catalog.Port] = []
    view = plist
    while True:
        _print_ports(view, mode)
        ans = Prompt.ask("Numbers/ranges to add (e.g. 1,3-5), text to filter, 'all' to reset, empty to finish", default="")
        if not ans:
            return chosen
        if ans == "all":
            view = plist
        elif all(ch.isdigit() or ch in ", -" for ch in ans):
            for part in ans.replace(" ", "").split(","):
                lo, _, hi = part.partition("-")
                if lo.isdigit():
                    for n in range(int(lo), int(hi or lo) + 1):
                        if 1 <= n <= len(view) and view[n - 1] not in chosen:
                            chosen.append(view[n - 1])
            console.print("Selected: " + ", ".join(p.name for p in chosen))
        else:
            view = catalog.search(plist, ans) or plist


@ports_app.command("install")
def ports_install(
    ctx: typer.Context,
    names: Optional[list[str]] = typer.Argument(None, help="Port names (omit for interactive picker)"),
    target: Optional[Path] = TARGET_OPT,
    os_mode: Optional[OSMode] = OS_OPT,
    profile: Optional[Path] = PROFILE_OPT,
    offline: bool = typer.Option(False, "--offline"),
    dry: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Download and install ports onto the SD card."""
    st = _dry(ctx, dry)
    prof = load_prof(profile)
    adapter, root = setup(st, os_mode, target, prof, "Install ports")
    plist = _catalog(st, offline)
    if names:
        selected, missing = catalog.find_by_names(plist, names)
        for m in missing:
            console.print(f"[red]Unknown/ambiguous port: {m}[/]")
        if missing:
            raise typer.Exit(2)
    elif interactive():
        selected = pick_ports(plist, adapter.mode)
    else:
        console.print("[red]Give port names or run interactively.[/]")
        raise typer.Exit(2)
    if not selected:
        return
    safety_backup(st, adapter, root, prof)
    ex = make_executor(st, adapter, root)
    gd = prof.game_data_sources if prof else {}
    provided: set[str] = set()
    results, failures, manual = install_ports(ex, selected, gd, provided, st.cache_dir, console)
    summary(ex, st, ["\n[bold]Game data checklist[/]", *ports_mod.checklist(selected, results, provided)]
            + [f"[yellow]MANUAL INSTALL: {m}[/]" for m in manual] + [f"[red]FAILED: {f}[/]" for f in failures])
    if failures:
        raise typer.Exit(1)


# ---------------------------------------------------------------- roms
@app.command("roms")
def roms_cmd(
    ctx: typer.Context,
    rom_source: list[Path] = typer.Option(..., "--rom-source", help="ROM source folder (repeatable)"),
    target: Optional[Path] = TARGET_OPT,
    os_mode: Optional[OSMode] = OS_OPT,
    profile: Optional[Path] = PROFILE_OPT,
    collision: Optional[str] = typer.Option(None, "--collision", help="skip | overwrite-newer | overwrite-all | checksum"),
    algo: Optional[str] = typer.Option(None, "--checksum-algo", help="sha1 | md5"),
    dry: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Migrate ROMs from local folders into Roms/<PLATFORM>/ on the card."""
    st = _dry(ctx, dry)
    prof = load_prof(profile)
    adapter, root = setup(st, os_mode, target, prof, "ROM migration")
    collision = collision or (prof.collision if prof else "skip")
    algo = algo or (prof.checksum_algo if prof else "sha1")
    if collision not in ("skip", "overwrite-newer", "overwrite-all", "checksum") or algo not in ("sha1", "md5"):
        console.print("[red]Invalid --collision or --checksum-algo value.[/]")
        raise typer.Exit(2)
    sources = [(p, {}) for p in rom_source]
    if prof:
        sources = [(rs.path, rs.aliases) for rs in prof.rom_sources] + sources
    safety_backup(st, adapter, root, prof)
    ex = make_executor(st, adapter, root)
    enabled = {p.code for p in prof.platforms} if prof and prof.platforms else None
    try:
        rep = roms.migrate(sources, ex, collision, algo, enabled)
    except InsufficientSpaceError as e:
        console.print(f"[red]{escape(str(e))}[/]")
        raise typer.Exit(1)
    summary(ex, st, [roms.summary_line(rep, st.dry_run, adapter.label)])


# ---------------------------------------------------------------- apply
@app.command()
def apply(
    ctx: typer.Context,
    profile: Path = typer.Option(..., "--profile", "-p", help="provision-profile.yaml"),
    target: Optional[Path] = TARGET_OPT,
    os_mode: Optional[OSMode] = OS_OPT,
    rom_source: Optional[list[Path]] = typer.Option(None, "--rom-source", help="Extra ROM source folder (repeatable)"),
    do_backup: bool = typer.Option(False, "--backup", help="Take the profile's backup first"),
    offline: bool = typer.Option(False, "--offline"),
    dry: bool = typer.Option(False, "--dry-run"),
) -> None:
    """Apply a profile: optional backup, platforms, ROM migration, ports, game data."""
    st = _dry(ctx, dry)
    prof = load_prof(profile)
    adapter, root = setup(st, os_mode, target, prof, "Apply profile")
    try:
        rep = run_profile(
            prof, adapter, root, dry_run=st.dry_run, cache_dir=st.cache_dir, console=console,
            do_backup=do_backup, offline=offline, extra_rom_sources=list(rom_source or []), auto_backup=st.auto_backup,
            confirm_drive=st.confirm_drive,
        )
    except backup_mod.BackupError as e:
        console.print(f"[red]Backup failed, aborting before any change: {e}[/]")
        raise typer.Exit(1)
    except (catalog.CatalogError, InsufficientSpaceError) as e:
        console.print(f"[red]{escape(str(e))}[/]")
        raise typer.Exit(1)
    summary(rep.executor, st, rep.notes)


if __name__ == "__main__":
    app()
