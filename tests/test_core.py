import pytest

from miyoo_provisioner import backup, detect, roms
from miyoo_provisioner.adapters import ONIONOS, STOCK, PlatformError, OSMode, get_adapter
from miyoo_provisioner.fsops import ProtectedPathError, sanitize_lf
from miyoo_provisioner.profile import Profile, load_profile, save_profile


# ---- adapters ---------------------------------------------------------
def test_adapter_paths_differ_by_os():
    assert ONIONOS.ports_dir == "Roms/PORTS"
    assert STOCK.ports_dir == "App"
    assert ONIONOS.rom_dir("gba") == "Roms/GBA"
    assert ONIONOS.backup_map["configs"] == ("RetroArch/.retroarch", "Saves/CurrentProfile/config")
    assert STOCK.backup_map["configs"] == ("RetroArch/.retroarch/retroarch.cfg", "RetroArch/.retroarch/config")


def test_stock_rejects_unsupported_platform():
    with pytest.raises(PlatformError):
        STOCK.rom_dir("NEOGEO")
    with pytest.raises(PlatformError):
        ONIONOS.rom_dir("XYZ")


# ---- detection --------------------------------------------------------
def test_detect_and_conflict_warnings(onion_sd, stock_sd):
    assert detect.analyze(onion_sd).guess == "onionos"
    assert detect.analyze(stock_sd).guess == "stock"
    assert detect.validate(onion_sd, ONIONOS) == []
    assert detect.validate(stock_sd, STOCK) == []
    assert "OnionOS markers" in detect.validate(onion_sd, STOCK)[0]
    assert "no OnionOS markers" in detect.validate(stock_sd, ONIONOS)[0]


# ---- executor safety ---------------------------------------------------
def test_protected_paths_refused_onion(onion_sd, make_ex):
    ex = make_ex(onion_sd, ONIONOS)
    with pytest.raises(ProtectedPathError):
        ex.write_bytes(onion_sd / ".tmp_update" / "evil", b"x")
    assert (onion_sd / ".tmp_update" / "onion.sh").read_bytes() == b"boot\n"


def test_protected_paths_refused_stock(stock_sd, make_ex):
    ex = make_ex(stock_sd, STOCK)
    with pytest.raises(ProtectedPathError):
        ex.write_bytes(stock_sd / "miyoo" / "app" / "MainUI", b"x")


def test_outside_root_refused(onion_sd, make_ex, tmp_path):
    with pytest.raises(ProtectedPathError):
        make_ex(onion_sd, ONIONOS).write_bytes(tmp_path / "elsewhere.txt", b"x")


def test_stock_config_write_warns(stock_sd, make_ex):
    ex = make_ex(stock_sd, STOCK)
    ex.write_bytes(stock_sd / "Emu" / "GBA" / "config.json", b"{}")
    assert any("Modifying Stock OS configuration" in w for w in ex.warnings)


def test_dry_run_writes_nothing(onion_sd, make_ex):
    ex = make_ex(onion_sd, ONIONOS, dry=True)
    ex.write_bytes(onion_sd / "Roms" / "PORTS" / "x.sh", b"a\r\nb\r\n")
    ex.mkdir(onion_sd / "Roms" / "SFC")
    assert not (onion_sd / "Roms" / "PORTS").exists()
    assert not (onion_sd / "Roms" / "SFC").exists()
    assert ex.totals()["files"] == 1


def test_sh_line_endings_are_lf(onion_sd, make_ex, tmp_path):
    assert sanitize_lf(b"a\r\nb\r\n") == b"a\nb\n"
    src = tmp_path / "run.sh"
    src.write_bytes(b"#!/bin/sh\r\necho hi\r\n")
    ex = make_ex(onion_sd, ONIONOS)
    ex.copy_file(src, onion_sd / "Roms" / "PORTS" / "run.sh")
    assert b"\r" not in (onion_sd / "Roms" / "PORTS" / "run.sh").read_bytes()


# ---- backup / restore ------------------------------------------------------
@pytest.mark.parametrize("fmt", ["dir", "zip", "tar.zst"])
def test_backup_restore_roundtrip(onion_sd, make_ex, quiet, tmp_path, fmt):
    spec = backup.BackupSpec(["saves", "bios"])
    snap = backup.create_backup(onion_sd, ONIONOS, spec, tmp_path / "bk", fmt, console=quiet)
    assert backup.read_manifest(snap)["os_mode"] == "onionos"
    (onion_sd / "Saves/CurrentProfile/saves/GBA/a.srm").write_bytes(b"corrupt")
    (onion_sd / "BIOS/gba_bios.bin").unlink()
    backup.restore(snap, make_ex(onion_sd, ONIONOS), ["saves"])
    assert (onion_sd / "Saves/CurrentProfile/saves/GBA/a.srm").read_bytes() == b"save"
    assert not (onion_sd / "BIOS/gba_bios.bin").exists()  # bios was not selected
    backup.restore(snap, make_ex(onion_sd, ONIONOS))
    assert (onion_sd / "BIOS/gba_bios.bin").read_bytes() == b"bios"


def test_backup_per_platform_roms(onion_sd, quiet, tmp_path):
    spec = backup.BackupSpec(["roms"], platforms=["GBA"])
    snap = backup.create_backup(onion_sd, ONIONOS, spec, tmp_path / "bk", "dir", console=quiet)
    assert (snap / "data/Roms/GBA/a.gba").exists()
    assert not (snap / "data/Roms/FC").exists()


def test_backup_dry_run_writes_nothing(onion_sd, quiet, tmp_path):
    assert backup.create_backup(onion_sd, ONIONOS, backup.BackupSpec(["saves"]), tmp_path / "bk", dry_run=True, console=quiet) is None
    assert not (tmp_path / "bk").exists()


def test_restore_refuses_os_mismatch(onion_sd, stock_sd, make_ex, quiet, tmp_path):
    snap = backup.create_backup(onion_sd, ONIONOS, backup.BackupSpec(["saves"]), tmp_path / "bk", console=quiet)
    with pytest.raises(backup.BackupError, match="OnionOS"):
        backup.restore(snap, make_ex(stock_sd, STOCK))
    backup.restore(snap, make_ex(stock_sd, STOCK), force=True)


def test_stock_backup_never_touches_onion_dirs(stock_sd, quiet, tmp_path):
    snap = backup.create_backup(stock_sd, STOCK, backup.BackupSpec(["saves", "configs", "apps"]), tmp_path / "bk", console=quiet)
    assert (snap / "data/RetroArch/.retroarch/retroarch.cfg").exists()
    assert not (snap / "data/miyoo").exists()


# ---- roms ----------------------------------------------------------------------
@pytest.fixture
def rom_src(tmp_path):
    s = tmp_path / "roms_src"
    for rel, data in {
        "GBA/game.gba": b"1" * 10, "GBA/readme.txt": b"no", "GBA/.DS_Store": b"x", "GBA/Thumbs.db": b"x",
        "snes/sub/zelda.sfc": b"2" * 10, "Playstation/disc.chd": b"3" * 10, "unknown/x.bin": b"4",
        "NeoGeo/kof.zip": b"5",
    }.items():
        p = s / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return s


def test_scan_filters_and_maps(rom_src):
    found = {(r.code, r.rel.as_posix()) for r in roms.scan_source(rom_src, roms.build_aliases())}
    assert found == {("GBA", "game.gba"), ("SFC", "sub/zelda.sfc"), ("PS", "disc.chd"), ("NEOGEO", "kof.zip")}


def test_custom_alias(rom_src):
    (rom_src / "My GBA Games").mkdir()
    (rom_src / "My GBA Games" / "z.gba").write_bytes(b"z")
    found = {r.rel.name for r in roms.scan_source(rom_src, roms.build_aliases({"My GBA Games": "gba"}))}
    assert "z.gba" in found


def test_migrate_collisions(rom_src, onion_sd, make_ex):
    ex = make_ex(onion_sd, ONIONOS)
    rep = roms.migrate([(rom_src, {})], ex)
    assert (onion_sd / "Roms/GBA/game.gba").read_bytes() == b"1" * 10
    assert (onion_sd / "Roms/SFC/sub/zelda.sfc").exists()
    assert not (onion_sd / "Roms/GBA/.DS_Store").exists()
    # skip rule keeps existing file
    (onion_sd / "Roms/GBA/game.gba").write_bytes(b"old")
    rep = roms.migrate([(rom_src, {})], make_ex(onion_sd, ONIONOS), "skip")
    assert (onion_sd / "Roms/GBA/game.gba").read_bytes() == b"old" and rep.copied == 0
    # checksum rule replaces differing content
    roms.migrate([(rom_src, {})], make_ex(onion_sd, ONIONOS), "checksum")
    assert (onion_sd / "Roms/GBA/game.gba").read_bytes() == b"1" * 10
    # overwrite-all
    (onion_sd / "Roms/GBA/game.gba").write_bytes(b"old")
    roms.migrate([(rom_src, {})], make_ex(onion_sd, ONIONOS), "overwrite-all")
    assert (onion_sd / "Roms/GBA/game.gba").read_bytes() == b"1" * 10


def test_migrate_stock_skips_unsupported(rom_src, stock_sd, make_ex):
    rep = roms.migrate([(rom_src, {})], make_ex(stock_sd, STOCK))
    assert rep.unsupported == 1  # NEOGEO
    assert not (stock_sd / "Roms/NEOGEO").exists()


def test_overwrite_newer(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"1"); b.write_bytes(b"2")
    import os
    os.utime(b, (1, 1))
    assert roms.decide(a, b, "overwrite-newer")[0] is True
    os.utime(a, (0, 0))
    assert roms.decide(a, b, "overwrite-newer")[0] is False


def test_provision_platforms(onion_sd, stock_sd, make_ex):
    msgs = roms.provision_platforms(["SFC", "NEOGEO"], make_ex(onion_sd, ONIONOS))
    assert (onion_sd / "Roms/SFC").is_dir()
    assert any("SFC: no emulator folder" in m for m in msgs)
    msgs = roms.provision_platforms(["NEOGEO", "PORTS"], make_ex(stock_sd, STOCK))
    assert len(msgs) == 2 and not (stock_sd / "Roms/PORTS").exists()


# ---- profile ----------------------------------------------------------------------
def test_profile_roundtrip(tmp_path):
    p = tmp_path / "p.yaml"
    p.write_text(
        "os_mode: stock\nplatforms: [gba, {code: ps, core: pcsx}]\nports: [Quake II]\n"
        "rom_sources: [D:/ROMs]\ngame_data_sources:\n  Quake II: D:/quake\nbackup: {categories: [saves, roms], format: zip}\n"
    )
    prof = load_profile(p)
    assert prof.os_mode is OSMode.stock
    assert [x.code for x in prof.platforms] == ["GBA", "PS"]
    assert prof.game_data_sources["Quake II"].source.name == "quake"
    save_profile(prof, tmp_path / "q.yaml")
    assert load_profile(tmp_path / "q.yaml") == prof


def test_profile_rejects_bad_category(tmp_path):
    with pytest.raises(Exception):
        Profile.model_validate({"backup": {"categories": ["nope"]}})


def test_core_request_is_reported_not_silent(onion_sd, make_ex):
    msgs = roms.provision_platforms(["GBA"], make_ex(onion_sd, ONIONOS), {"GBA": "mgba"})
    assert any("NOT applied" in m for m in msgs)


# ---- findings from a real OnionOS card ------------------------------------------
def test_onion_miyoo_and_volume_info_protected(onion_sd, make_ex):
    ex = make_ex(onion_sd, ONIONOS)
    for rel in ("miyoo/app/MainUI", "System Volume Information/y", "miyoo/lib/new.so"):
        with pytest.raises(ProtectedPathError):
            ex.write_bytes(onion_sd / rel, b"x")
    assert (onion_sd / "miyoo/app/MainUI").read_bytes() == b"stock-ui"


def test_onion_card_without_onion_dir_is_recognised(onion_sd):
    assert not (onion_sd / "Onion").exists()
    assert detect.analyze(onion_sd).guess == "onionos"
    assert detect.validate(onion_sd, ONIONOS) == []


def test_configs_backup_uses_real_dirs_and_does_not_duplicate(onion_sd, quiet, tmp_path):
    import zipfile
    snap = backup.create_backup(onion_sd, ONIONOS, backup.BackupSpec(["saves", "configs"]), tmp_path / "bk", "zip", console=quiet)
    names = zipfile.ZipFile(snap).namelist()
    assert len(names) == len(set(names))
    assert "data/Saves/CurrentProfile/config/cfg.json" in names
    assert "data/RetroArch/.retroarch/retroarch.cfg" in names
    assert not any("miyoo" in n for n in names)


def test_plan_paths_drops_nested(onion_sd):
    assert backup.plan_paths(onion_sd, ONIONOS, backup.BackupSpec(["saves", "configs"])) == ["Saves", "RetroArch/.retroarch"]


# ---- Stock OS (experimental) ---------------------------------------------------------
def test_stock_is_flagged_experimental_onion_verified():
    assert STOCK.verified is False and ONIONOS.verified is True


def test_stock_bios_backup_uses_documented_system_dir(tmp_path, quiet):
    sd = tmp_path / "s"
    for rel in ("RetroArch/.retroarch/system/scph1001.bin", "RetroArch/.retroarch/retroarch.cfg", "Roms/GBA/a.gba", "App/x/y"):
        (sd / rel).parent.mkdir(parents=True, exist_ok=True)
        (sd / rel).write_bytes(b"x")
    assert detect.analyze(sd).guess == "stock"
    spec = backup.BackupSpec(["bios", "configs"])
    assert backup.plan_paths(sd, STOCK, spec) == ["RetroArch/.retroarch/system", "RetroArch/.retroarch/retroarch.cfg"]
    snap = backup.create_backup(sd, STOCK, spec, tmp_path / "bk", "dir", console=quiet)
    assert (snap / "data/RetroArch/.retroarch/system/scph1001.bin").exists()


def test_stock_protects_firmware_dirs(stock_sd, make_ex):
    ex = make_ex(stock_sd, STOCK)
    for rel in ("miyoo354/x", "System Volume Information/x"):
        with pytest.raises(ProtectedPathError):
            ex.write_bytes(stock_sd / rel, b"x")
