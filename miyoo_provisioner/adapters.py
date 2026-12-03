"""OS Path Adapter: every SD-card path decision goes through here.

Two firmware layouts are supported: OnionOS and Miyoo Stock OS. All paths are
POSIX-style and relative to the SD card root.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

PLATFORM_CODES = ("FC", "SFC", "GB", "GBC", "GBA", "MD", "PS", "ARCADE", "NEOGEO", "PORTS")
BACKUP_CATEGORIES = ("saves", "bios", "configs", "emus", "roms", "apps")


class OSMode(str, Enum):
    onionos = "onionos"
    stock = "stock"


class PlatformError(ValueError):
    pass


@dataclass(frozen=True)
class OSAdapter:
    mode: OSMode
    label: str
    # Markers used to recognise the layout on a card.
    markers: tuple[str, ...]
    # Markers that unambiguously identify this firmware (others may be shared).
    strong_markers: tuple[str, ...]
    saves_dir: str
    bios_dir: str
    roms_dir: str
    emu_dir: str
    apps_dir: str
    ports_dir: str
    # category -> relative paths (a path may be a file or a directory)
    backup_map: dict[str, tuple[str, ...]]
    # Writes below these prefixes are refused outright (boot / firmware safety).
    protected: tuple[str, ...]
    # Writes below these prefixes succeed but raise a warning.
    warn_on: tuple[str, ...]
    unsupported_platforms: frozenset[str] = frozenset()
    # Platform code -> Roms / Emu folder name (identity unless overridden).
    rom_names: dict[str, str] = field(default_factory=dict)
    emu_names: dict[str, str] = field(default_factory=dict)
    # False = layout not confirmed against a real card; UIs show an 'experimental' warning.
    verified: bool = True

    def rom_dir(self, code: str) -> str:
        code = self._check(code)
        return f"{self.roms_dir}/{self.rom_names.get(code, code)}"

    def emu_dir_for(self, code: str) -> str:
        code = self._check(code)
        return f"{self.emu_dir}/{self.emu_names.get(code, code)}"

    def _check(self, code: str) -> str:
        code = code.upper()
        if code not in PLATFORM_CODES:
            raise PlatformError(f"Unknown platform code '{code}'. Known: {', '.join(PLATFORM_CODES)}")
        if code in self.unsupported_platforms:
            raise PlatformError(f"Platform {code} is not supported on {self.label}")
        return code

    def supports(self, code: str) -> bool:
        return code.upper() in PLATFORM_CODES and code.upper() not in self.unsupported_platforms

    def abs(self, root: Path, rel: str) -> Path:
        return root.joinpath(*rel.split("/"))

    @property
    def archive_roots(self) -> dict[str, str]:
        """lower-case top-level folder -> canonical name, used to normalise port archives."""
        names = {self.saves_dir, self.bios_dir, self.roms_dir, self.emu_dir, self.apps_dir, "RetroArch", "Onion", ".tmp_update"}
        return {n.lower(): n for n in names}


ONIONOS = OSAdapter(
    mode=OSMode.onionos,
    label="OnionOS",
    # Verified against a real OnionOS card: there is no top-level Onion/ folder; .tmp_update/ is the marker.
    markers=(".tmp_update", "Emu", "Roms", "App", "Saves"),
    strong_markers=(".tmp_update",),
    saves_dir="Saves",
    bios_dir="BIOS",
    roms_dir="Roms",
    emu_dir="Emu",
    apps_dir="App",
    ports_dir="Roms/PORTS",
    backup_map={
        "saves": ("Saves",),
        "bios": ("BIOS",),
        # Onion keeps its settings in the active profile and the RetroArch config dir.
        "configs": ("RetroArch/.retroarch", "Saves/CurrentProfile/config"),
        "emus": ("Emu",),
        "roms": ("Roms",),
        "apps": ("App",),
    },
    # miyoo/ holds the stock MainUI + libs even on an Onion card; never write there.
    protected=(".tmp_update", "miyoo", "system volume information"),
    warn_on=("RetroArch/.retroarch",),
)

STOCK = OSAdapter(
    mode=OSMode.stock,
    label="Stock OS",
    # EXPERIMENTAL / unverified on hardware. Public guides document only RetroArch/.retroarch/system for
    # stock BIOS; the rest is a conservative best guess. Paths that do not exist on a card are simply skipped.
    verified=False,
    markers=("RetroArch", "Roms", "Emu", "App", "RApp"),
    strong_markers=(),
    saves_dir="Saves",
    bios_dir="BIOS",
    roms_dir="Roms",
    emu_dir="Emu",
    apps_dir="App",
    # Stock firmware has no PORTS launcher; ports live as App/ entries.
    ports_dir="App",
    backup_map={
        # Stock save location is not documented; cover the spec's Saves/ and RetroArch's defaults.
        "saves": ("Saves", "RetroArch/.retroarch/saves", "RetroArch/.retroarch/states"),
        # Documented: stock BIOS lives in RetroArch/.retroarch/system.
        "bios": ("RetroArch/.retroarch/system", "BIOS"),
        "configs": ("RetroArch/.retroarch/retroarch.cfg", "RetroArch/.retroarch/config"),
        "emus": ("Emu",),
        "roms": ("Roms",),
        "apps": ("App", "RApp"),
    },
    protected=(".tmp_update", "miyoo", "miyoo354", "system volume information"),
    warn_on=("Emu", "RetroArch", "RApp"),
    unsupported_platforms=frozenset({"NEOGEO", "PORTS"}),
)

_ADAPTERS = {OSMode.onionos: ONIONOS, OSMode.stock: STOCK}


def get_adapter(mode: OSMode | str) -> OSAdapter:
    return _ADAPTERS[OSMode(mode)]
