"""Write-target safeguard: only ever write to removable SD / microSD media.

Before the tool writes to a card it identifies the underlying device (bus type, removable flag,
filesystem, size, system/boot status) and applies these rules:

* HARD block (cannot be overridden): the system / boot drive.
* Overridable block (needs the user to type the drive name shown, e.g. "G:"):
    - the device is not SD/MMC and not removable USB media (internal SATA/NVMe disk, USB hard disk, ...),
    - the device type could not be determined,
    - the filesystem is not FAT/FAT32/exFAT (Miyoo firmware needs FAT32),
    - the target is not the root of a volume,
    - the volume is larger than any microSD card (> 2 TiB).
* Warnings (no block): connected via USB (a card reader looks the same as a USB stick, so the device
  name and size are shown for the user to confirm), exFAT, unusually large (> 512 GiB).

Windows' GetDriveType is unreliable (USB readers can be reported as fixed disks), so the device is
queried with IOCTL_STORAGE_QUERY_PROPERTY instead. Linux uses /sys and /proc/mounts. Other platforms
cannot be identified and always require the typed override.
"""
from __future__ import annotations

import os
import shutil
import struct
import sys
from dataclasses import dataclass, field
from pathlib import Path

TIB = 1024**4
GIB = 1024**3
OK_FILESYSTEMS = {"FAT", "FAT32", "EXFAT", "VFAT", "MSDOS"}

# Windows STORAGE_BUS_TYPE values we care about
_WIN_BUS = {7: "usb", 0xC: "sd", 0xD: "mmc", 3: "ata", 0xB: "sata", 0x11: "nvme", 1: "scsi", 8: "raid", 0xA: "sas", 0xE: "virtual", 0xF: "virtual"}


@dataclass
class DriveInfo:
    path: Path
    phrase: str  # what the user must type to override, e.g. "G:" or "/media/me/MIYOO"
    bus: str = "unknown"  # sd | mmc | usb | sata | ata | nvme | scsi | ... | unknown
    removable: bool | None = None
    fs: str = ""
    size: int = 0
    label: str = ""
    model: str = ""
    is_system: bool = False
    is_root: bool = True

    def describe(self) -> str:
        bits = [self.phrase]
        if self.label:
            bits.append(f'"{self.label}"')
        if self.model:
            bits.append(self.model)
        bits.append(f"bus={self.bus}")
        if self.size:
            bits.append(f"{self.size / GIB:.1f} GB")
        if self.fs:
            bits.append(self.fs)
        return "  ".join(bits)


@dataclass
class TargetCheck:
    info: DriveInfo
    hard: list[str] = field(default_factory=list)
    blocks: list[str] = field(default_factory=list)  # overridable
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.hard and not self.blocks

    @property
    def phrase(self) -> str:
        return self.info.phrase


class UnsafeTargetError(Exception):
    def __init__(self, check: TargetCheck, overridable: bool) -> None:
        self.check = check
        self.overridable = overridable
        reasons = check.hard + check.blocks
        hint = f" Type {check.phrase} to override (--confirm-drive {check.phrase})." if overridable else " This cannot be overridden."
        super().__init__(f"Refusing to write to {check.info.describe()}: " + "; ".join(reasons) + "." + hint)


# --------------------------------------------------------------------------- evaluation
def evaluate(info: DriveInfo) -> TargetCheck:
    c = TargetCheck(info)
    if info.is_system:
        c.hard.append("it is the system/boot drive")
    sd_like = info.bus in ("sd", "mmc")
    usb_removable = info.bus == "usb" and info.removable is True
    if info.bus == "unknown" and info.removable is not True:
        c.blocks.append("the device type could not be identified")
    elif not (sd_like or usb_removable):
        c.blocks.append(f"it is not SD/microSD or removable USB media (bus: {info.bus}, removable: {info.removable})")
    if info.fs and info.fs.upper() not in OK_FILESYSTEMS:
        c.blocks.append(f"it is formatted as {info.fs}, not FAT32 (Miyoo needs FAT32)")
    if not info.is_root:
        c.blocks.append("the target is not the root of the card")
    if info.size > 2 * TIB:
        c.blocks.append(f"it is {info.size / TIB:.1f} TB, larger than any microSD card")
    if usb_removable:
        c.warnings.append("connected via USB: make sure this is your SD card reader, not another USB drive")
    if info.fs.upper() == "EXFAT":
        c.warnings.append("exFAT: Miyoo firmware expects FAT32")
    if info.size > 512 * GIB:
        c.warnings.append(f"unusually large for a microSD card ({info.size / GIB:.0f} GB)")
    return c


def check_target(path: Path) -> TargetCheck:
    return evaluate(inspect_target(Path(path)))


def ensure_writable(path: Path, override: str | None = None) -> TargetCheck:
    """Raise UnsafeTargetError unless `path` is safe to write to (or `override` matches the drive name)."""
    c = check_target(path)
    if c.hard:
        raise UnsafeTargetError(c, overridable=False)
    if c.blocks and (override or "").strip().rstrip("\\/").lower() != c.phrase.strip().rstrip("\\/").lower():
        raise UnsafeTargetError(c, overridable=True)
    return c


# --------------------------------------------------------------------------- inspection
def inspect_target(path: Path) -> DriveInfo:
    """Identify the device behind `path`. Platform specific; tests monkeypatch this function."""
    path = Path(path)
    try:
        if sys.platform == "win32":
            return _inspect_windows(path)
        if sys.platform.startswith("linux"):
            return _inspect_linux(path)
    except Exception:  # unidentifiable -> treated as unknown (needs typed override), never as safe
        pass
    return DriveInfo(path, phrase=str(path), is_root=False)


def parse_storage_descriptor(buf: bytes) -> tuple[bool, str, str]:
    """(removable, bus, 'vendor product') from a STORAGE_DEVICE_DESCRIPTOR buffer."""
    (_ver, _size, _dt, _dtm, removable, _cq, vendor_off, prod_off, _rev, _ser, bus, _raw) = struct.unpack_from("<IIBBBBIIIIII", buf)

    def s(off: int) -> str:
        if not off or off >= len(buf):
            return ""
        end = buf.find(b"\x00", off)
        return buf[off:end if end != -1 else len(buf)].decode("ascii", "replace").strip()

    return bool(removable), _WIN_BUS.get(bus, f"bus{bus}"), f"{s(vendor_off)} {s(prod_off)}".strip()


def _inspect_windows(path: Path) -> DriveInfo:
    import ctypes
    from ctypes import wintypes

    resolved = path.resolve()
    drive = resolved.drive  # "G:"
    if not drive or drive.startswith("\\\\"):
        return DriveInfo(path, phrase=str(path), is_root=False)  # UNC / no drive letter
    info = DriveInfo(path, phrase=drive, is_root=resolved == Path(drive + "\\"))
    info.is_system = drive.upper() == os.environ.get("SystemDrive", "C:").upper()
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    label, fsn = ctypes.create_unicode_buffer(261), ctypes.create_unicode_buffer(261)
    if k32.GetVolumeInformationW(drive + "\\", label, 261, None, None, None, fsn, 261):
        info.label, info.fs = label.value, fsn.value
    try:
        info.size = shutil.disk_usage(drive + "\\").total
    except OSError:
        pass

    k32.CreateFileW.restype = wintypes.HANDLE
    h = k32.CreateFileW(f"\\\\.\\{drive}", 0, 3, None, 3, 0, None)  # query-only handle: no admin needed
    if h in (None, wintypes.HANDLE(-1).value):
        return info
    try:
        class Query(ctypes.Structure):
            _fields_ = [("PropertyId", wintypes.DWORD), ("QueryType", wintypes.DWORD), ("Extra", ctypes.c_ubyte * 1)]

        q = Query(0, 0)  # StorageDeviceProperty, PropertyStandardQuery
        out = ctypes.create_string_buffer(1024)
        ret = wintypes.DWORD()
        if k32.DeviceIoControl(h, 0x002D1400, ctypes.byref(q), ctypes.sizeof(q), out, 1024, ctypes.byref(ret), None):
            info.removable, info.bus, info.model = parse_storage_descriptor(out.raw[: ret.value])
    finally:
        k32.CloseHandle(h)
    return info


def _linux_disk_name(part: str) -> str:
    """mmcblk0p1 -> mmcblk0, nvme0n1p2 -> nvme0n1, sdb1 -> sdb."""
    import re
    for pat in (r"^(mmcblk\d+)p\d+$", r"^(nvme\d+n\d+)p\d+$", r"^((?:sd|hd|vd)[a-z]+)\d+$"):
        m = re.match(pat, part)
        if m:
            return m.group(1)
    return part


def _inspect_linux(path: Path, proc_mounts: str = "/proc/mounts", sys_root: str = "/sys") -> DriveInfo:
    return linux_info(path.resolve().as_posix(), path, proc_mounts, sys_root)


def linux_info(resolved: str, path: Path, proc_mounts: str, sys_root: str) -> DriveInfo:
    """Pure-string mount matching so it can be unit-tested on any OS."""
    best: tuple[str, str, str] | None = None  # (mountpoint, device, fstype)
    for line in Path(proc_mounts).read_text().splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        mnt = parts[1].replace("\\040", " ")  # /proc/mounts encodes a space as the literal text \040
        norm = mnt.rstrip("/") or "/"
        if resolved == norm or norm == "/" or resolved.startswith(norm + "/"):
            if best is None or len(norm) > len(best[0]):
                best = (norm, parts[0], parts[2])
    if not best:
        return DriveInfo(path, phrase=str(path), is_root=False)
    mnt, dev, fstype = best
    info = DriveInfo(path, phrase=mnt, fs=fstype, is_root=resolved == mnt, label=mnt.rsplit("/", 1)[-1])
    info.is_system = mnt in ("/", "/boot", "/boot/efi", "/usr", "/var", "/home", "/etc")
    base = _linux_disk_name(Path(dev).name)
    block = Path(sys_root, "block", base)
    rem = block / "removable"
    if rem.exists():
        info.removable = rem.read_text().strip() == "1"
    real_path = os.path.realpath(block) if block.exists() else ""
    if base.startswith("mmcblk") or "/mmc_host/" in real_path:
        info.bus = "sd"
    elif "/usb" in real_path:
        info.bus = "usb"
    elif base.startswith("nvme"):
        info.bus = "nvme"
    elif base.startswith(("sd", "hd", "vd")):
        info.bus = "sata"
    model = block / "device" / "model"
    if model.exists():
        info.model = model.read_text().strip()
    size = block / "size"
    if size.exists():
        info.size = int(size.read_text().strip()) * 512
    return info
