"""Space/FAT32 preflight, unique backup names, HiDPI, download progress, dry-run wording."""
import io
import shutil
import sys
from collections import namedtuple
from pathlib import Path

import httpx
import pytest
from conftest import make_zip
from rich.console import Console
from typer.testing import CliRunner

from miyoo_provisioner import backup, catalog, engine, fsops, github, ports, roms
from miyoo_provisioner.adapters import ONIONOS
from miyoo_provisioner.cli import app
from miyoo_provisioner.fsops import FAT32_MAX_FILE, InsufficientSpaceError

runner = CliRunner()
Usage = namedtuple("Usage", "total used free")


def _free(monkeypatch, free: int) -> None:
    monkeypatch.setattr(shutil, "disk_usage", lambda p: Usage(10**12, 0, free))


@pytest.fixture
def rom_src(tmp_path):
    d = tmp_path / "src" / "GBA"
    d.mkdir(parents=True)
    (d / "n1.gba").write_bytes(b"1" * 1000)
    (d / "n2.gba").write_bytes(b"2" * 1000)
    return tmp_path / "src"


# ---- 1. preflight -------------------------------------------------------
def test_space_check_basic(tmp_path, monkeypatch):
    _free(monkeypatch, 500)
    c = fsops.space_check(tmp_path, [300, 300])
    assert (c.needed, c.free, c.shortfall, c.ok) == (600, 500, 100, False)
    assert fsops.space_check(tmp_path, [200]).ok
    # oversize files are skipped, so they are not counted
    assert fsops.space_check(tmp_path, [FAT32_MAX_FILE + 1]).needed == 0


def test_migrate_aborts_before_writing_when_short(rom_src, onion_sd, make_ex, monkeypatch):
    _free(monkeypatch, 1500)
    with pytest.raises(InsufficientSpaceError) as e:
        roms.migrate([(rom_src, {})], make_ex(onion_sd, ONIONOS))
    assert "needs" in str(e.value) and "free" in str(e.value)
    assert not (onion_sd / "Roms/GBA/n1.gba").exists() and not (onion_sd / "Roms/GBA/n2.gba").exists()


def test_migrate_dry_run_warns_on_shortfall(rom_src, onion_sd, quiet, monkeypatch):
    _free(monkeypatch, 1500)
    ex = fsops.Executor(onion_sd, ONIONOS, dry_run=True, console=quiet)
    rep = roms.migrate([(rom_src, {})], ex)
    assert rep.copied == 2
    assert any("Not enough free space" in w and "short by" in w for w in ex.warnings)
    assert "Space for ROM migration" in quiet.file.getvalue()


def test_migrate_enough_space_ok(rom_src, onion_sd, make_ex, monkeypatch):
    _free(monkeypatch, 10**6)
    assert roms.migrate([(rom_src, {})], make_ex(onion_sd, ONIONOS)).copied == 2


def test_oversize_file_skipped_real_and_dry(onion_sd, quiet, tmp_path, monkeypatch):
    src = tmp_path / "big.gba"
    src.write_bytes(b"x")
    monkeypatch.setattr(Path, "stat", _fake_stat(src, FAT32_MAX_FILE + 1))
    real = fsops.Executor(onion_sd, ONIONOS, console=quiet)
    assert real.copy_file(src, onion_sd / "Roms/GBA/big.gba") is False
    assert not (onion_sd / "Roms/GBA/big.gba").exists()
    assert "skipped" in real.warnings[0] and "4 GiB" in real.warnings[0]
    dry = fsops.Executor(onion_sd, ONIONOS, dry_run=True, console=quiet)
    assert dry.copy_file(src, onion_sd / "Roms/GBA/big.gba") is False
    assert "would skip" in dry.warnings[0]
    assert dry.totals()["files"] == 0


def _fake_stat(target: Path, size: int):
    orig = Path.stat

    def stat(self, *a, **k):
        r = orig(self, *a, **k)
        if self == target:
            class S:
                st_size = size
                st_mtime = r.st_mtime
                st_mode = r.st_mode
            return S()
        return r
    return stat


def test_port_install_and_restore_preflight(onion_sd, make_ex, tmp_path, monkeypatch):
    arc = make_zip(tmp_path / "p.zip", {"Roms/PORTS/Games/G/data.bin": b"x" * 2000})
    port = catalog.Port(name="G", upstream="https://github.com/a/b")
    _free(monkeypatch, 100)
    with pytest.raises(InsufficientSpaceError):
        ports.install_archive(arc, port, make_ex(onion_sd, ONIONOS))
    assert not (onion_sd / "Roms/PORTS/Games/G").exists()
    _free(monkeypatch, 10**9)
    snap = backup.create_backup(onion_sd, ONIONOS, backup.BackupSpec(["saves"]), tmp_path / "bk", "zip")
    _free(monkeypatch, 1)
    target = tmp_path / "blank"
    target.mkdir()
    with pytest.raises(InsufficientSpaceError):
        backup.restore(snap, make_ex(target, ONIONOS))
    assert not any(target.iterdir())


def test_roms_cli_reports_shortfall(rom_src, onion_sd, monkeypatch):
    _free(monkeypatch, 10)
    args = ["--no-auto-backup", "roms", "--rom-source", str(rom_src), "--os", "onionos", "--target", str(onion_sd)]
    r = runner.invoke(app, args)
    assert r.exit_code == 1 and "free" in r.output
    r = runner.invoke(app, ["--no-auto-backup", "--dry-run", *args[1:]])
    assert r.exit_code == 0 and "Not enough free space" in r.output


def test_run_profile_aborts_on_shortfall(rom_src, onion_sd, tmp_path, monkeypatch, quiet):
    from miyoo_provisioner.profile import Profile, RomSource
    _free(monkeypatch, 10)
    prof = Profile(rom_sources=[RomSource(path=rom_src)])
    with pytest.raises(InsufficientSpaceError):
        engine.run_profile(prof, ONIONOS, onion_sd, dry_run=False, cache_dir=tmp_path / "c", console=quiet, auto_backup=False)
    assert not (onion_sd / "Roms/GBA/n1.gba").exists()


# ---- 2. unique backup names ---------------------------------------------
@pytest.mark.parametrize("fmt", ["dir", "zip", "tar.zst"])
def test_back_to_back_backups_unique(onion_sd, tmp_path, fmt, monkeypatch):
    class FixedDT(backup.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 2, 3, 4, 5)
    monkeypatch.setattr(backup, "datetime", FixedDT)
    out = tmp_path / "bk"
    paths = [backup.create_backup(onion_sd, ONIONOS, backup.BackupSpec(["saves"]), out, fmt) for _ in range(3)]
    assert len({p.name for p in paths}) == 3 and all(p.exists() for p in paths)
    ext = "" if fmt == "dir" else "." + fmt
    assert [p.name for p in paths] == [f"2026-01-02_030405{ext}", f"2026-01-02_030405_2{ext}", f"2026-01-02_030405_3{ext}"]
    assert len(backup.list_snapshots(out)) == 3


# ---- 3. HiDPI ------------------------------------------------------------
def test_enable_hidpi_noop_off_windows(monkeypatch):
    from miyoo_provisioner import gui
    monkeypatch.setattr(sys, "platform", "linux")
    assert gui.enable_hidpi() is False


def test_enable_hidpi_calls_shcore_on_windows(monkeypatch):
    import ctypes
    from miyoo_provisioner import gui
    calls = []

    class Shcore:
        def SetProcessDpiAwareness(self, v):
            calls.append(v)

    class W:
        shcore = Shcore()

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", W(), raising=False)
    assert gui.enable_hidpi() is True and calls == [1]

    class Bad:
        @property
        def shcore(self):
            raise OSError("nope")

    monkeypatch.setattr(ctypes, "windll", Bad(), raising=False)
    assert gui.enable_hidpi() is False  # swallowed


# ---- 5. download progress ------------------------------------------------
def _plain_console():
    return Console(file=io.StringIO(), force_terminal=False, width=120)


def test_text_progress_every_ten_percent(tmp_path):
    body = b"z" * (3 * 1024 * 1024)
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body)))
    asset = github.ReleaseAsset("o", "r", "v1", "a.zip", "http://x/a.zip", len(body))
    con = _plain_console()
    github.download(asset, tmp_path, client, github.TextProgress(con, "Name"))
    lines = con.file.getvalue().splitlines()
    assert lines and all(l.startswith("  downloading Name: ") for l in lines)
    assert "100% (3.0 / 3.0 MB)" in lines[-1]
    assert len(lines) <= 11 and len(lines) >= 2


def test_text_progress_unknown_size_per_mb():
    con = _plain_console()
    tp = github.TextProgress(con, "N")
    for done in (100, 1_100_000, 1_200_000, 2_200_000):
        tp(done, 0)
    assert con.file.getvalue().splitlines() == ["  downloading N: 1.0 MB", "  downloading N: 2.1 MB"]


def test_install_ports_non_terminal_emits_text_progress(onion_sd, make_ex, tmp_path, monkeypatch):
    arc = make_zip(tmp_path / "q.zip", {"Roms/PORTS/Games/Q/run.sh": b"x\n"})
    asset = github.ReleaseAsset("o", "r", "v1", "q.zip", "u", 4_000_000)
    monkeypatch.setattr(engine.github, "resolve_asset", lambda p, m, c: asset)

    def fake_download(a, d, c, cb=None):
        for done in range(0, 4_000_001, 500_000):
            cb(done, 4_000_000)
        return arc

    monkeypatch.setattr(engine.github, "download", fake_download)
    con = _plain_console()
    port = catalog.Port(name="Quake [II]", upstream="https://github.com/a/b")
    results, failures, _ = engine.install_ports(make_ex(onion_sd, ONIONOS), [port], {}, set(), tmp_path, con)
    out = con.file.getvalue()
    assert not failures and "Quake [II]" in results
    assert "downloading Quake [II]: 50% (1.9 / 3.8 MB)" in out and "100%" in out


# ---- 6. dry-run wording --------------------------------------------------
def test_summary_line_wording():
    r = roms.MigrationReport(copied=3, skipped=2, unsupported=1)
    assert roms.summary_line(r, False, "OnionOS") == "ROMs: 3 copied, 2 skipped, 1 unsupported on OnionOS"
    assert roms.summary_line(r, True, "OnionOS") == "ROMs: 3 would copy, 2 would skip, 1 unsupported on OnionOS"


def test_run_profile_and_cli_dry_run_wording(rom_src, onion_sd, tmp_path, quiet):
    from miyoo_provisioner.profile import Profile, RomSource
    prof = Profile(rom_sources=[RomSource(path=rom_src)])
    kw = dict(cache_dir=tmp_path / "c", console=quiet, auto_backup=False)
    dry = engine.run_profile(prof, ONIONOS, onion_sd, dry_run=True, **kw)
    assert any("would copy" in n and "would skip" in n for n in dry.notes)
    real = engine.run_profile(prof, ONIONOS, onion_sd, dry_run=False, **kw)
    assert any("2 copied, 0 skipped" in n for n in real.notes)
    args = ["--no-auto-backup", "roms", "--rom-source", str(rom_src), "--os", "onionos", "--target", str(onion_sd)]
    assert "would copy" in runner.invoke(app, ["--dry-run", *args]).output
    assert "would copy" not in runner.invoke(app, args).output
