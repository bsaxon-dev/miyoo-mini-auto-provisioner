"""microSD-only safeguard: rule matrix, Linux/Windows inspectors, and enforcement in CLI, engine and GUI."""
import io
import struct
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from miyoo_provisioner import engine, safety
from miyoo_provisioner.adapters import ONIONOS, OSMode
from miyoo_provisioner.cli import app
from miyoo_provisioner.profile import PlatformSpec, Profile
from miyoo_provisioner.safety import DriveInfo, UnsafeTargetError, evaluate

GB = 1024**3
runner = CliRunner()


def info(**kw):
    base = dict(path=Path("G:/"), phrase="G:", bus="sd", removable=True, fs="FAT32", size=64 * GB)
    base.update(kw)
    return DriveInfo(**base)


# ---- rule matrix ---------------------------------------------------------------------------
def test_sd_and_mmc_are_ok():
    for bus in ("sd", "mmc"):
        assert evaluate(info(bus=bus)).ok


def test_usb_removable_ok_with_warning():
    c = evaluate(info(bus="usb"))
    assert c.ok and any("USB" in w for w in c.warnings)


@pytest.mark.parametrize("kw", [
    dict(bus="nvme", removable=False),
    dict(bus="sata", removable=False),
    dict(bus="usb", removable=False),  # external USB hard disk
    dict(bus="unknown", removable=None),
])
def test_non_sd_devices_need_override(kw):
    c = evaluate(info(**kw))
    assert not c.ok and c.blocks and not c.hard


def test_system_drive_is_a_hard_block():
    c = evaluate(info(is_system=True))
    assert c.hard and not c.ok


def test_filesystem_root_and_size_rules():
    assert "NTFS" in evaluate(info(fs="NTFS")).blocks[0]
    assert evaluate(info(fs="exFAT")).ok and any("exFAT" in w for w in evaluate(info(fs="exFAT")).warnings)
    assert any("root" in b for b in evaluate(info(is_root=False)).blocks)
    assert any("larger than any microSD" in b for b in evaluate(info(size=4 * 1024**4)).blocks)
    assert any("unusually large" in w for w in evaluate(info(size=600 * GB)).warnings)


def test_ensure_writable_override(monkeypatch):
    monkeypatch.setattr(safety, "inspect_target", lambda p: info(bus="sata", removable=False))
    with pytest.raises(UnsafeTargetError) as e:
        safety.ensure_writable(Path("G:/"))
    assert e.value.overridable and "G:" in str(e.value)
    with pytest.raises(UnsafeTargetError):
        safety.ensure_writable(Path("G:/"), "H:")
    assert safety.ensure_writable(Path("G:/"), "g:") is not None  # case-insensitive exact match


def test_system_drive_cannot_be_overridden(monkeypatch):
    monkeypatch.setattr(safety, "inspect_target", lambda p: info(bus="nvme", removable=False, is_system=True, phrase="C:"))
    with pytest.raises(UnsafeTargetError) as e:
        safety.ensure_writable(Path("C:/"), "C:")
    assert not e.value.overridable


def test_unidentifiable_platform_is_never_treated_as_safe(monkeypatch, tmp_path):
    monkeypatch.setattr(safety, "inspect_target", __import__("conftest").REAL_INSPECT)
    monkeypatch.setattr(safety, "_inspect_windows", lambda p: (_ for _ in ()).throw(OSError("boom")))
    monkeypatch.setattr(safety, "_inspect_linux", lambda p: (_ for _ in ()).throw(OSError("boom")))
    c = safety.check_target(tmp_path)
    assert not c.ok and c.blocks


# ---- platform inspectors -----------------------------------------------------------------------
def test_parse_storage_descriptor():
    vendor, product = b"Generic\x00", b"STORAGE DEVICE\x00"
    head = struct.pack("<IIBBBBIIIIII", 1, 0, 0, 0, 1, 0, 40, 40 + len(vendor), 0, 0, 7, 0)
    buf = head.ljust(40, b"\x00") + vendor + product
    assert safety.parse_storage_descriptor(buf) == (True, "usb", "Generic STORAGE DEVICE")
    sd = struct.pack("<IIBBBBIIIIII", 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0xC, 0).ljust(40, b"\x00")
    assert safety.parse_storage_descriptor(sd) == (False, "sd", "")


def _fake_linux(tmp_path, mounts, disks):
    """Fake /proc/mounts plus /sys/block/<disk>/{removable,size,device/model}."""
    proc = tmp_path / "mounts"
    proc.write_text(chr(10).join(f"{d} {m} {f} rw 0 0" for d, m, f in mounts) + chr(10))
    sysr = tmp_path / "sys"
    for name, removable, sectors, model in disks:
        blk = sysr / "block" / name
        (blk / "device").mkdir(parents=True)
        (blk / "removable").write_text("1" if removable else "0")
        (blk / "size").write_text(str(sectors))
        (blk / "device" / "model").write_text(model)
    return str(proc), str(sysr)


def test_linux_disk_name():
    assert [safety._linux_disk_name(n) for n in ("mmcblk0p1", "nvme0n1p2", "sdb1", "sdc")] == ["mmcblk0", "nvme0n1", "sdb", "sdc"]


def test_linux_mmc_card_ok(tmp_path):
    proc, sysr = _fake_linux(tmp_path, [("/dev/nvme0n1p2", "/", "ext4"), ("/dev/mmcblk0p1", "/media/me/MIYOO", "vfat")],
                             [("mmcblk0", True, 62500000, "SD Card"), ("nvme0n1", False, 1, "Samsung")])
    i = safety.linux_info("/media/me/MIYOO", Path("/media/me/MIYOO"), proc, sysr)
    assert (i.bus, i.removable, i.fs, i.is_root, i.is_system, i.phrase) == ("sd", True, "vfat", True, False, "/media/me/MIYOO")
    assert evaluate(i).ok
    sub = safety.linux_info("/media/me/MIYOO/Roms", Path("/media/me/MIYOO/Roms"), proc, sysr)
    assert not sub.is_root and sub.phrase == "/media/me/MIYOO"


def test_linux_internal_disk_and_root_blocked(tmp_path):
    proc, sysr = _fake_linux(tmp_path, [("/dev/nvme0n1p2", "/", "ext4"), ("/dev/sda1", "/data", "ntfs")],
                             [("nvme0n1", False, 1, "Samsung"), ("sda", False, 1, "WD Disk")])
    root = safety.linux_info("/home/me/x", Path("/home/me/x"), proc, sysr)
    assert root.is_system and evaluate(root).hard
    data = safety.linux_info("/data", Path("/data"), proc, sysr)
    c = evaluate(data)
    assert data.bus == "sata" and not data.is_system and c.blocks and not c.hard


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Windows only")
def test_windows_system_drive_is_hard_blocked_for_real(monkeypatch):
    monkeypatch.setattr(safety, "inspect_target", __import__("conftest").REAL_INSPECT)
    c = safety.check_target(Path("C:/"))
    assert c.hard  # read-only query, writes nothing


# ---- enforcement: CLI ---------------------------------------------------------------------------------
@pytest.fixture
def fixed_disk(monkeypatch):
    monkeypatch.setattr(safety, "inspect_target", lambda p: info(path=Path(p), bus="sata", removable=False, phrase="T:"))


def _profile(tmp_path):
    p = tmp_path / "p.yaml"
    p.write_text("platforms: [GBA]\n")
    return str(p)


def test_cli_refuses_fixed_disk_writes_nothing(fixed_disk, onion_sd, tmp_path):
    r = runner.invoke(app, ["apply", "-p", _profile(tmp_path), "--os", "onionos", "--target", str(onion_sd)])
    assert r.exit_code == 1 and "Refusing to write" in r.output
    assert not (onion_sd / "Roms/GBA").is_dir() or not any((onion_sd / "Roms/GBA").glob("*.new"))
    assert not Path("backups").exists()  # nothing happened, not even the safety backup


def test_cli_confirm_drive_override(fixed_disk, onion_sd, tmp_path):
    r = runner.invoke(app, ["--confirm-drive", "wrong", "apply", "-p", _profile(tmp_path), "--os", "onionos", "--target", str(onion_sd)])
    assert r.exit_code == 1
    r = runner.invoke(app, ["--confirm-drive", "T:", "apply", "-p", _profile(tmp_path), "--os", "onionos", "--target", str(onion_sd)])
    assert r.exit_code == 0, r.output


def test_cli_dry_run_and_read_only_backup_not_blocked(fixed_disk, onion_sd, tmp_path):
    r = runner.invoke(app, ["--dry-run", "apply", "-p", _profile(tmp_path), "--os", "onionos", "--target", str(onion_sd)])
    assert r.exit_code == 0 and "would be refused" in r.output
    r = runner.invoke(app, ["backup", "--os", "onionos", "--target", str(onion_sd), "-c", "saves", "--dest", str(tmp_path / "bk")])
    assert r.exit_code == 0, r.output  # reading the card is always allowed


def test_cli_system_drive_never_overridable(monkeypatch, onion_sd, tmp_path):
    monkeypatch.setattr(safety, "inspect_target", lambda p: info(path=Path(p), bus="nvme", removable=False, is_system=True, phrase="T:"))
    r = runner.invoke(app, ["--confirm-drive", "T:", "apply", "-p", _profile(tmp_path), "--os", "onionos", "--target", str(onion_sd)])
    assert r.exit_code == 1 and "cannot be overridden" in r.output


# ---- enforcement: engine -------------------------------------------------------------------------------
def test_engine_refuses_even_if_frontend_forgets(fixed_disk, onion_sd):
    prof = Profile(os_mode=OSMode.onionos, platforms=[PlatformSpec(code="GBA")])
    kw = dict(dry_run=False, cache_dir=onion_sd.parent / "c", console=Console(file=io.StringIO()), auto_backup=False)
    with pytest.raises(UnsafeTargetError):
        engine.run_profile(prof, ONIONOS, onion_sd, **kw)
    engine.run_profile(prof, ONIONOS, onion_sd, confirm_drive="T:", **kw)
    assert (onion_sd / "Roms/GBA").is_dir()


# ---- enforcement: GUI ----------------------------------------------------------------------------------------
tk = pytest.importorskip("tkinter")


@pytest.fixture
def card_page(monkeypatch):
    from miyoo_provisioner import gui
    try:
        a = gui.App()
    except tk.TclError as e:
        pytest.skip(f"no display: {e}")
    a.withdraw()
    a.s.os_mode = OSMode.onionos
    yield a, a.pages[2], gui
    a.destroy()


def test_gui_card_page_blocks_and_confirms(card_page, onion_sd, monkeypatch):
    app_, page, gui = card_page
    monkeypatch.setattr(safety, "inspect_target", lambda p: info(path=Path(p), bus="sata", removable=False, phrase="T:"))
    page.var.set(str(onion_sd))
    app_.update()
    assert "NOT SAFE TO WRITE" in page.safe.cget("text")
    monkeypatch.setattr(gui.simpledialog, "askstring", lambda *a, **k: "nope")
    assert "not confirmed" in page.validate()
    monkeypatch.setattr(gui.simpledialog, "askstring", lambda *a, **k: "T:")
    assert page.validate() is None and app_.s.confirm_drive == "T:"
    monkeypatch.setattr(safety, "inspect_target", lambda p: info(path=Path(p), bus="nvme", removable=False, is_system=True, phrase="T:"))
    assert "system/boot drive" in page.validate()


def test_gui_card_page_ok_for_sd(card_page, onion_sd):
    app_, page, _ = card_page
    page.var.set(str(onion_sd))
    app_.update()
    assert page.validate() is None and app_.s.confirm_drive is None


def test_linux_mount_path_with_space(tmp_path):
    proc, sysr = _fake_linux(tmp_path, [("/dev/mmcblk0p1", "/media/me/MIYOO" + chr(92) + "040CARD", "vfat")], [("mmcblk0", True, 100, "SD")])
    i = safety.linux_info("/media/me/MIYOO CARD", Path("/media/me/MIYOO CARD"), proc, sysr)
    assert i.is_root and i.phrase == "/media/me/MIYOO CARD" and i.bus == "sd"
