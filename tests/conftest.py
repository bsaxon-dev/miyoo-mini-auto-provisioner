import io
import zipfile
from pathlib import Path

import pytest
from rich.console import Console

from miyoo_provisioner.adapters import ONIONOS, STOCK
from miyoo_provisioner.fsops import Executor


def _mk(root: Path, files: dict[str, bytes]) -> Path:
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return root


@pytest.fixture(autouse=True)
def _cwd_tmp(tmp_path, monkeypatch):
    """Default backup dir is ./backups; keep test runs from littering the repo."""
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)


@pytest.fixture
def onion_sd(tmp_path):
    return _mk(tmp_path / "onion", {
        ".tmp_update/onion.sh": b"boot\n",
        "miyoo/app/MainUI": b"stock-ui",
        "System Volume Information/x": b"x",
        "Saves/CurrentProfile/config/cfg.json": b"{}",
        "Emu/GBA/config.json": b"{}",
        "Emu/FC/config.json": b"{}",
        "Roms/GBA/a.gba": b"A" * 100,
        "Roms/FC/b.nes": b"B" * 50,
        "Saves/CurrentProfile/saves/GBA/a.srm": b"save",
        "BIOS/gba_bios.bin": b"bios",
        "RetroArch/.retroarch/retroarch.cfg": b"cfg",
        "App/Tool/launch.sh": b"x\n",
    })


@pytest.fixture
def stock_sd(tmp_path):
    return _mk(tmp_path / "stock", {
        "RetroArch/.retroarch/retroarch.cfg": b"cfg",
        "Roms/GBA/a.gba": b"A" * 100,
        "Saves/GBA/a.srm": b"save",
        "BIOS/gba_bios.bin": b"bios",
        "App/Tool/launch.sh": b"x\n",
        "miyoo/app/MainUI": b"firmware",
    })


@pytest.fixture
def quiet():
    return Console(file=io.StringIO(), width=200)


@pytest.fixture
def make_ex(quiet):
    def _f(root, adapter, dry=False):
        return Executor(root, adapter, dry_run=dry, console=quiet)
    return _f


def make_zip(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for n, d in files.items():
            z.writestr(n, d)
    return path
