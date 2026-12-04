"""GUI wizard state and plan execution (no tkinter import, so it is unit-testable headless)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from rich.console import Console

from .adapters import PLATFORM_CODES, OSAdapter, OSMode, get_adapter
from .catalog import DEFAULT_CACHE, Port
from .engine import RunReport, run_profile
from .profile import BackupProfile, GameData, PlatformSpec, Profile, RomSource

PLATFORM_NAMES = {
    "FC": "Nintendo NES / Famicom",
    "SFC": "Super Nintendo / Super Famicom",
    "GB": "Game Boy",
    "GBC": "Game Boy Color",
    "GBA": "Game Boy Advance",
    "MD": "Sega Mega Drive / Genesis",
    "PS": "Sony PlayStation",
    "ARCADE": "Arcade (FBNeo / MAME)",
    "NEOGEO": "Neo Geo",
    "PORTS": "Homebrew ports",
}
DEFAULT_PLATFORMS = ["FC", "SFC", "GB", "GBC", "GBA", "MD", "PS"]

BACKUP_CATEGORY_HELP = {
    "saves": "Save files and save states (recommended)",
    "bios": "BIOS files",
    "configs": "Emulator / RetroArch / Onion settings",
    "emus": "Emulator folders",
    "roms": "All ROM files (can be large)",
    "apps": "Apps / ports installed in App/",
}

COLLISION_CHOICES = {
    "Skip files that already exist (safest)": "skip",
    "Replace only if my copy is newer": "overwrite-newer",
    "Replace only if the contents differ (checksum)": "checksum",
    "Always overwrite": "overwrite-all",
}

TASKS = ("backup", "restore", "platforms", "roms", "ports")


@dataclass
class WizardState:
    os_mode: OSMode | None = None
    target: Path | None = None
    # which tasks the user wants
    do_backup: bool = True
    do_restore: bool = False
    do_platforms: bool = False
    do_roms: bool = False
    do_ports: bool = False
    auto_backup: bool = True  # safety backup of Saves/ before any write
    confirm_drive: str | None = None  # typed override for the microSD-only safeguard
    # backup
    backup_categories: list[str] = field(default_factory=lambda: ["saves"])
    backup_format: str = "zip"
    backup_dest: Path = field(default_factory=lambda: Path.home() / "MiyooBackups")
    # restore
    restore_path: Path | None = None
    restore_categories: list[str] = field(default_factory=list)
    restore_force: bool = False
    # platforms / roms
    platforms: list[str] = field(default_factory=lambda: list(DEFAULT_PLATFORMS))
    rom_sources: list[Path] = field(default_factory=list)
    collision: str = "skip"
    # ports
    ports: list[str] = field(default_factory=list)
    game_data: dict[str, Path] = field(default_factory=dict)
    catalog: list[Port] | None = None
    cache_dir: Path = DEFAULT_CACHE

    @property
    def adapter(self) -> OSAdapter:
        if self.os_mode is None:
            raise ValueError("firmware not chosen")
        return get_adapter(self.os_mode)

    def active_tasks(self) -> list[str]:
        return [t for t in TASKS if getattr(self, f"do_{t}")]

    def to_profile(self) -> Profile:
        sup = [c for c in self.platforms if self.adapter.supports(c)]
        return Profile(
            os_mode=self.os_mode,
            target=self.target,
            backup=BackupProfile(categories=list(self.backup_categories), format=self.backup_format, dest=self.backup_dest),
            platforms=[PlatformSpec(code=c) for c in sup] if self.do_platforms else [],
            ports=list(self.ports) if self.do_ports else [],
            rom_sources=[RomSource(path=p) for p in self.rom_sources] if self.do_roms else [],
            collision=self.collision,
            game_data_sources={n: GameData(source=p) for n, p in self.game_data.items() if n in self.ports} if self.do_ports else {},
        )

    def describe(self) -> list[str]:
        """Plain-English plan summary for the review page."""
        a = self.adapter
        out = [f"Firmware: {a.label}", f"SD card: {self.target}", ""]
        if not a.verified:
            out += [f"NOTE: {a.label} support is experimental (layout not verified on real hardware). Preview first.", ""]
        writes = self.do_restore or self.do_platforms or self.do_roms or self.do_ports
        if self.auto_backup and writes and not (self.do_backup and "saves" in self.backup_categories):
            out.append(f"* Safety backup of Saves/ into {self.backup_dest} before anything changes")
        if self.do_backup:
            out.append(f"* Back up ({', '.join(self.backup_categories)}) as {self.backup_format} into {self.backup_dest}")
        if self.do_restore:
            out.append(f"* Restore ({', '.join(self.restore_categories) or 'everything'}) from {self.restore_path}")
        if self.do_platforms:
            out.append("* Create platform folders: " + ", ".join(c for c in self.platforms if a.supports(c)))
            skipped = [c for c in self.platforms if not a.supports(c)]
            if skipped:
                out.append(f"  (not supported on {a.label}, skipped: {', '.join(skipped)})")
        if self.do_roms:
            out.append(f"* Copy ROMs from {len(self.rom_sources)} folder(s) [{self.collision}]:")
            out += [f"    {p}" for p in self.rom_sources]
        if self.do_ports:
            out.append(f"* Install {len(self.ports)} port(s): {', '.join(self.ports)}")
            owned = [p for p in (self.catalog or []) if p.name in self.ports and p.requires_game_data]
            for p in owned:
                src = self.game_data.get(p.name)
                out.append(f"    {p.name}: " + (f"game files from {src}" if src else "you must add your own game files afterwards"))
        return out


def execute_plan(
    state: WizardState,
    dry_run: bool,
    console: Console,
    cancel: Callable[[], bool] | None = None,
) -> RunReport:
    """Run the wizard's plan through the same engine the CLI uses."""
    return run_profile(
        state.to_profile(),
        state.adapter,
        Path(state.target),  # type: ignore[arg-type]
        dry_run=dry_run,
        cache_dir=state.cache_dir,
        console=console,
        do_backup=state.do_backup,
        catalog_ports=state.catalog,
        cancel=cancel,
        restore_snapshot=state.restore_path if state.do_restore else None,
        restore_categories=state.restore_categories or None,
        restore_force=state.restore_force,
        auto_backup=state.auto_backup,
        confirm_drive=state.confirm_drive,
    )
