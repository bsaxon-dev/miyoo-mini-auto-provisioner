from pathlib import Path

from typer.testing import CliRunner

from miyoo_provisioner.cli import app

runner = CliRunner()


def test_os_required_noninteractive(onion_sd):
    r = runner.invoke(app, ["backup", "--target", str(onion_sd)])
    assert r.exit_code == 2 and "Firmware not set" in r.output


def test_scan_reports_layout(onion_sd):
    r = runner.invoke(app, ["scan", "--target", str(onion_sd), "--os", "stock"])
    assert r.exit_code == 0 and "onionos" in r.output


def test_backup_cli(onion_sd, tmp_path):
    r = runner.invoke(app, ["backup", "--os", "onionos", "--target", str(onion_sd), "-c", "saves", "--dest", str(tmp_path / "b"), "--format", "zip"])
    assert r.exit_code == 0, r.output
    assert list((tmp_path / "b").glob("*.zip"))


def test_mismatch_aborts_noninteractive(stock_sd):
    r = runner.invoke(app, ["backup", "--os", "onionos", "--target", str(stock_sd)])
    assert r.exit_code == 1 and "Aborted" in r.output


def test_apply_dry_run_and_real(onion_sd, tmp_path):
    src = tmp_path / "src"
    (src / "GBA").mkdir(parents=True)
    (src / "GBA" / "g.gba").write_bytes(b"1")
    prof = tmp_path / "p.yaml"
    prof.write_text(f"os_mode: onionos\nplatforms: [SFC, GBA]\nrom_sources: ['{src.as_posix()}']\n")
    r = runner.invoke(app, ["--dry-run", "apply", "-p", str(prof), "--target", str(onion_sd)])
    assert r.exit_code == 0, r.output
    assert "DRY RUN" in r.output and "OnionOS" in r.output
    assert not (onion_sd / "Roms/GBA/g.gba").exists() and not (onion_sd / "Roms/SFC").exists()
    r = runner.invoke(app, ["apply", "-p", str(prof), "--target", str(onion_sd)])
    assert r.exit_code == 0, r.output
    assert (onion_sd / "Roms/GBA/g.gba").exists() and (onion_sd / "Roms/SFC").is_dir()


def test_init_writes_profile(tmp_path):
    out = tmp_path / "x.yaml"
    r = runner.invoke(app, ["init", "--os", "stock", "-o", str(out)])
    assert r.exit_code == 0 and "os_mode: stock" in out.read_text()
    assert "NEOGEO" not in out.read_text()


def test_version_flag():
    r = runner.invoke(app, ["--version"])
    assert r.exit_code == 0 and r.output.strip() == "0.1.0"


def _profile(tmp_path, body):
    p = tmp_path / "prof.yaml"
    p.write_text(body + "\n")
    return str(p)


def test_parse_selection():
    import pytest
    from miyoo_provisioner.cli import parse_selection
    opts = ["saves", "bios", "configs", "emus"]
    assert parse_selection("1,3-4", opts) == ["saves", "configs", "emus"]
    assert parse_selection("BIOS, saves", opts) == ["bios", "saves"]
    assert parse_selection("all", opts) == opts
    assert parse_selection("1,1", opts) == ["saves"]
    with pytest.raises(ValueError):
        parse_selection("nope", opts)
    with pytest.raises(ValueError):
        parse_selection("9", opts)


def test_backup_checklist_interactive(onion_sd, monkeypatch):
    from miyoo_provisioner import cli
    from miyoo_provisioner.adapters import ONIONOS
    answers = iter(["1,5", "GBA"])  # saves + roms; then limit roms to GBA
    monkeypatch.setattr(cli.Prompt, "ask", lambda *a, **k: next(answers))
    monkeypatch.setattr(cli.Confirm, "ask", lambda *a, **k: True)
    spec = cli.backup_checklist(onion_sd, ONIONOS)
    assert spec.categories == ["saves", "roms"] and spec.platforms == ["GBA"] and spec.emus == []


def test_restore_flag_does_not_prompt_and_works_on_blank_card(onion_sd, tmp_path, monkeypatch):
    from miyoo_provisioner import cli
    r = runner.invoke(app, ["backup", "--os", "onionos", "--target", str(onion_sd), "-c", "saves", "--dest", str(tmp_path / "b")])
    assert r.exit_code == 0, r.output
    snap = next((tmp_path / "b").iterdir())
    monkeypatch.setattr(cli, "interactive", lambda: True)
    monkeypatch.setattr(cli.Prompt, "ask", lambda *a, **k: (_ for _ in ()).throw(AssertionError("prompted")))
    monkeypatch.setattr(cli.Confirm, "ask", lambda *a, **k: True)
    blank = tmp_path / "blank"
    blank.mkdir()
    r = runner.invoke(app, ["backup", "--os", "onionos", "--target", str(blank), "--restore", str(snap)])
    assert r.exit_code == 0, r.output
    assert (blank / "Saves/CurrentProfile/saves/GBA/a.srm").exists()


def test_blank_card_does_not_block_but_conflict_does(tmp_path, stock_sd):
    blank = tmp_path / "blank"
    blank.mkdir()
    prof = _profile(tmp_path, "platforms: [GBA]")
    r = runner.invoke(app, ["apply", "-p", prof, "--os", "onionos", "--target", str(blank)])
    assert r.exit_code == 0, r.output
    assert (blank / "Roms/GBA").is_dir()
    r = runner.invoke(app, ["apply", "-p", prof, "--os", "onionos", "--target", str(stock_sd)])
    assert r.exit_code == 1


def test_roms_command(onion_sd, tmp_path):
    src = tmp_path / "s" / "snes"
    src.mkdir(parents=True)
    (src / "z.sfc").write_bytes(b"1")
    r = runner.invoke(app, ["roms", "--rom-source", str(tmp_path / "s"), "--os", "onionos", "--target", str(onion_sd)])
    assert r.exit_code == 0, r.output
    assert (onion_sd / "Roms/SFC/z.sfc").exists()
    r = runner.invoke(app, ["roms", "--rom-source", str(tmp_path / "s"), "--os", "onionos", "--target", str(onion_sd), "--collision", "bogus"])
    assert r.exit_code == 2


def test_cli_auto_backup_and_opt_out(onion_sd, tmp_path):
    src = tmp_path / "s" / "GBA"
    src.mkdir(parents=True)
    (src / "g.gba").write_bytes(b"1")
    base = ["roms", "--rom-source", str(tmp_path / "s"), "--os", "onionos", "--target", str(onion_sd)]
    r = runner.invoke(app, ["--no-auto-backup", *base])
    assert r.exit_code == 0, r.output
    assert not Path("backups").exists()
    r = runner.invoke(app, ["--dry-run", *base])
    assert "Safety backup of Saves/" in r.output and not Path("backups").exists()
    r = runner.invoke(app, base)
    assert r.exit_code == 0, r.output
    assert len(list(Path("backups").iterdir())) == 1


def test_stock_shows_experimental_warning_onion_does_not(stock_sd, onion_sd):
    r = runner.invoke(app, ["--dry-run", "backup", "--os", "stock", "--target", str(stock_sd), "-c", "saves"])
    assert "Experimental" in r.output
    r = runner.invoke(app, ["--dry-run", "backup", "--os", "onionos", "--target", str(onion_sd), "-c", "saves"])
    assert "Experimental" not in r.output
