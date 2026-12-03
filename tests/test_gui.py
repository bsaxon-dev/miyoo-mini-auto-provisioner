"""Wizard state/plan tests (headless) plus a Tk smoke test that is skipped when no display exists."""
import io
import time
from pathlib import Path

import pytest
from rich.console import Console

from conftest import make_zip
from miyoo_provisioner import backup, catalog
from miyoo_provisioner.adapters import ONIONOS, STOCK, OSMode
from miyoo_provisioner.wizard import WizardState, execute_plan


def quiet():
    return Console(file=io.StringIO(), width=120)


def test_state_to_profile_and_describe(onion_sd, tmp_path):
    s = WizardState(os_mode=OSMode.stock, target=onion_sd, do_platforms=True, do_roms=True, do_ports=True)
    s.platforms = ["GBA", "NEOGEO", "PORTS"]
    s.rom_sources = [tmp_path]
    s.ports = ["Quake II"]
    s.game_data = {"Quake II": tmp_path, "Other": tmp_path}
    prof = s.to_profile()
    assert [p.code for p in prof.platforms] == ["GBA"]  # unsupported on stock are dropped
    assert list(prof.game_data_sources) == ["Quake II"]
    text = "\n".join(s.describe())
    assert "Stock OS" in text and "not supported on Stock OS" in text and "Quake II" in text


def test_execute_plan_dry_run_then_real(onion_sd, tmp_path):
    src = tmp_path / "src" / "GBA"
    src.mkdir(parents=True)
    (src / "g.gba").write_bytes(b"1")
    s = WizardState(os_mode=OSMode.onionos, target=onion_sd, do_backup=True, do_platforms=True, do_roms=True)
    s.backup_categories, s.backup_format, s.backup_dest = ["saves"], "zip", tmp_path / "bk"
    s.platforms, s.rom_sources = ["GBA", "SFC"], [tmp_path / "src"]
    rep = execute_plan(s, True, quiet())
    assert not (onion_sd / "Roms/GBA/g.gba").exists() and not (tmp_path / "bk").exists() and rep.snapshot is None
    rep = execute_plan(s, False, quiet())
    assert (onion_sd / "Roms/GBA/g.gba").exists() and (onion_sd / "Roms/SFC").is_dir()
    assert rep.snapshot and rep.snapshot.exists()


def test_execute_plan_restore(onion_sd, tmp_path):
    snap = backup.create_backup(onion_sd, ONIONOS, backup.BackupSpec(["saves"]), tmp_path / "bk", "zip", console=quiet())
    blank = tmp_path / "blank"
    blank.mkdir()
    s = WizardState(os_mode=OSMode.onionos, target=blank, do_backup=False, do_restore=True)
    s.restore_path, s.restore_categories = snap, ["saves"]
    execute_plan(s, False, quiet())
    assert (blank / "Saves/CurrentProfile/saves/GBA/a.srm").exists()
    s.os_mode = OSMode.stock  # cross-OS needs force
    with pytest.raises(backup.BackupError):
        execute_plan(s, False, quiet())


def test_execute_plan_ports_with_game_data(onion_sd, tmp_path, monkeypatch):
    from miyoo_provisioner import engine
    arc = make_zip(tmp_path / "q.zip", {"Roms/PORTS/Games/Q2/run.sh": b"#!/bin/sh\r\n"})
    monkeypatch.setattr(engine.github, "resolve_asset", lambda p, m, c: engine.github.ReleaseAsset("o", "r", "v1", "q.zip", "u", 1))
    monkeypatch.setattr(engine.github, "download", lambda a, d, c, cb=None: arc)
    gd = tmp_path / "gd"
    gd.mkdir()
    (gd / "pak0.pak").write_bytes(b"pak")
    port = catalog.Port(name="Quake II", upstream="https://github.com/a/b", assets="owned", notes="n")
    s = WizardState(os_mode=OSMode.onionos, target=onion_sd, do_backup=False, do_ports=True)
    s.catalog, s.ports, s.game_data = [port], ["Quake II"], {"Quake II": gd}
    rep = execute_plan(s, False, quiet())
    assert (onion_sd / "Roms/PORTS/Games/Q2/run.sh").read_bytes() == b"#!/bin/sh\n"
    assert (onion_sd / "Roms/PORTS/Games/Q2/pak0.pak").exists()
    assert not rep.failures


def test_execute_plan_cancel(onion_sd):
    from miyoo_provisioner.engine import Cancelled
    s = WizardState(os_mode=OSMode.onionos, target=onion_sd, do_backup=True, do_platforms=True)
    with pytest.raises(Cancelled):
        execute_plan(s, True, quiet(), cancel=lambda: True)


# ---- Tk smoke test -------------------------------------------------------------
tk = pytest.importorskip("tkinter")


@pytest.fixture
def app():
    from miyoo_provisioner.gui import App
    try:
        a = App()
    except tk.TclError as e:  # no display
        pytest.skip(f"no display: {e}")
    a.withdraw()
    yield a
    a.destroy()


def pump(app, seconds=3.0, until=lambda: False):
    end = time.time() + seconds
    while time.time() < end and not until():
        app.update()
        time.sleep(0.02)


def test_wizard_walkthrough(app, onion_sd, tmp_path, monkeypatch):
    from miyoo_provisioner import gui
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *a, **k: warnings.append(a[1]))
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
    warnings: list[str] = []
    P = {type(p).__name__: p for p in app.pages}

    app.next()                                    # welcome -> firmware
    app.next()                                    # no choice -> blocked
    assert "choose" in warnings[-1].lower() and app.idx == 1
    P["FirmwarePage"].var.set("onionos")
    app.next()                                    # -> card
    P["CardPage"].var.set(str(onion_sd))
    app.next()                                    # -> tasks
    t = P["TasksPage"]
    for v in t.vars.values():
        v.set(False)
    app.next()
    assert "at least one" in warnings[-1]
    t.vars["backup"].set(True)
    t.vars["platforms"].set(True)
    app.next()                                    # -> backup
    b = P["BackupPage"]
    b.dest.set(str(tmp_path / "bk"))
    b.fmt.set("dir")
    app.next()                                    # -> platforms
    pl = P["PlatformsPage"]
    pl.vars["SFC"].set(True)
    app.next()                                    # -> review (roms/ports/restore skipped)
    assert type(app.pages[app.idx]).__name__ == "ReviewPage"
    assert app.h_step.cget("text") == "Step 7 of 8"
    review = app.pages[app.idx]
    review.preview()
    pump(app, until=lambda: review.preview_btn.instate(["!disabled"]) and "Preview only" in review.log.text.get("1.0", "end"))
    assert "Preview only" in review.log.text.get("1.0", "end")
    assert not (tmp_path / "bk").exists()
    app.next()                                    # -> run
    run = app.pages[app.idx]
    run.start()
    pump(app, 6, until=lambda: "Finished" in run.log.text.get("1.0", "end"))
    assert "Finished" in run.log.text.get("1.0", "end")
    assert (onion_sd / "Roms/SFC").is_dir() and list((tmp_path / "bk").iterdir())
    app.back()
    assert type(app.pages[app.idx]).__name__ == "ReviewPage"


# ---- automatic Saves/ safety backup -----------------------------------------------
def _plan(onion_sd, tmp_path, **kw):
    s = WizardState(os_mode=OSMode.onionos, target=onion_sd, do_backup=False, do_platforms=True, **kw)
    s.platforms, s.backup_dest, s.backup_format = ["GBA"], tmp_path / "bk", "zip"
    return s


def test_auto_backup_runs_before_writes(onion_sd, tmp_path):
    s = _plan(onion_sd, tmp_path)
    rep = execute_plan(s, False, quiet())
    assert rep.auto_snapshot and rep.auto_snapshot.exists()
    assert backup.read_manifest(rep.auto_snapshot)["categories"] == ["saves"]
    assert "Safety backup of Saves/" in "\n".join(s.describe())


def test_auto_backup_dry_run_off_and_blank_card(onion_sd, tmp_path):
    s = _plan(onion_sd, tmp_path)
    assert execute_plan(s, True, quiet()).auto_snapshot is None and not (tmp_path / "bk").exists()
    s.auto_backup = False
    assert execute_plan(s, False, quiet()).auto_snapshot is None and not (tmp_path / "bk").exists()
    assert "Safety backup" not in "\n".join(s.describe())
    blank = tmp_path / "blank"
    blank.mkdir()
    s2 = _plan(blank, tmp_path)
    assert execute_plan(s2, False, quiet()).auto_snapshot is None  # nothing to back up: no failure
    assert (blank / "Roms/GBA").is_dir()


def test_no_duplicate_auto_backup_when_user_backs_up_saves(onion_sd, tmp_path):
    s = _plan(onion_sd, tmp_path, )
    s.do_backup, s.backup_categories = True, ["saves"]
    rep = execute_plan(s, False, quiet())
    assert rep.snapshot and rep.auto_snapshot is None
    assert len(list((tmp_path / "bk").iterdir())) == 1


# ---- manual-install labelling ------------------------------------------------------
def test_manual_install_is_reported_not_failed(onion_sd, tmp_path, monkeypatch):
    from miyoo_provisioner import engine

    def boom(p, m, c):
        raise engine.github.NoArchiveError("o/r: no .zip/.tar.gz release asset found")

    monkeypatch.setattr(engine.github, "resolve_asset", boom)
    ipk = catalog.Port(name="IpkOnly", upstream="https://github.com/a/ipk")
    src = catalog.Port(name="SrcOnly", upstream="https://github.com/a/src", status="source-only")
    s = WizardState(os_mode=OSMode.onionos, target=onion_sd, do_backup=False, do_ports=True, auto_backup=False)
    s.catalog, s.ports = [ipk, src], ["IpkOnly", "SrcOnly"]
    rep = execute_plan(s, False, quiet())
    assert not rep.failures and len(rep.manual) == 2
    assert all("Install manually: https://github.com/a/" in m for m in rep.manual)
    assert any("MANUAL INSTALL" in n for n in rep.notes)
    assert "Manual install only" in src.install_hint and ipk.install_hint == ""


def test_stock_plan_describes_experimental(stock_sd):
    sep = chr(10)
    s = WizardState(os_mode=OSMode.stock, target=stock_sd)
    assert "experimental" in sep.join(s.describe())
    assert "experimental" not in sep.join(WizardState(os_mode=OSMode.onionos, target=stock_sd).describe())
