"""SD card detection and layout validation."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

from .adapters import ONIONOS, STOCK, OSAdapter, OSMode


@dataclass
class Drive:
    path: Path
    label: str = ""
    removable: bool = False


@dataclass
class Detection:
    guess: str  # "onionos" | "stock" | "unknown"
    onion_hits: list[str]
    stock_hits: list[str]


def _present(root: Path, names: tuple[str, ...]) -> list[str]:
    try:
        entries = {p.name.lower(): p.name for p in root.iterdir()}
    except OSError:
        return []
    return [n for n in names if n.lower() in entries]


def analyze(root: Path) -> Detection:
    onion = _present(root, ONIONOS.markers)
    stock = _present(root, STOCK.markers)
    if _present(root, ONIONOS.strong_markers):
        guess = "onionos"
    elif len(stock) >= 2:
        guess = "stock"
    else:
        guess = "unknown"
    return Detection(guess, onion, stock)


def validate(root: Path, adapter: OSAdapter) -> list[str]:
    """Return warnings when the card does not look like the chosen OS."""
    root = Path(root)
    if not root.is_dir():
        return [f"Target {root} is not a directory"]
    d = analyze(root)
    warns: list[str] = []
    if adapter.mode is OSMode.stock and d.guess == "onionos":
        warns.append(f"Selected {adapter.label}, but this card has OnionOS markers ({', '.join(_present(root, ONIONOS.strong_markers))}).")
    elif adapter.mode is OSMode.onionos and d.guess != "onionos":
        warns.append(f"Selected {adapter.label}, but no OnionOS markers ({', '.join(ONIONOS.strong_markers)}) were found; the card looks like '{d.guess}'.")
    elif d.guess == "unknown":
        warns.append("No recognisable Miyoo layout markers found on this card.")
    return warns


def list_candidate_drives() -> list[Drive]:
    drives = _windows_drives() if sys.platform == "win32" else _linux_mounts()
    out = []
    for d in drives:
        if d.removable or analyze(d.path).guess != "unknown":
            out.append(d)
    return out


def _windows_drives() -> list[Drive]:
    import ctypes
    from string import ascii_uppercase

    k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    mask = k32.GetLogicalDrives()
    sysdrive = os.environ.get("SystemDrive", "C:").upper()
    out = []
    for i, letter in enumerate(ascii_uppercase):
        if not mask & (1 << i):
            continue
        root = f"{letter}:\\"
        if f"{letter}:" == sysdrive:
            continue
        dtype = k32.GetDriveTypeW(root)  # 2 = removable, 3 = fixed
        if dtype not in (2, 3):
            continue
        buf = ctypes.create_unicode_buffer(261)
        k32.GetVolumeInformationW(root, buf, 261, None, None, None, None, 0)
        if os.path.isdir(root):
            out.append(Drive(Path(root), buf.value, dtype == 2))
    return out


def _linux_mounts() -> list[Drive]:
    out = []
    try:
        lines = Path("/proc/mounts").read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        mnt = parts[1].replace("\\040", " ")
        fstype = parts[2]
        if fstype in ("vfat", "exfat", "msdos", "ntfs", "fuseblk") and not mnt.startswith("/boot"):
            out.append(Drive(Path(mnt), Path(mnt).name, mnt.startswith(("/media", "/run/media"))))
    return out
