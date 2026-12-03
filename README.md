# miyoo-provisioner

Back up, configure and provision Miyoo Mini / Mini Plus SD cards for **OnionOS** or **Stock OS**, including
automated install of homebrew ports from [Producdevity/MiyooMini-Ports](https://github.com/Producdevity/MiyooMini-Ports).

Stack: Python 3.12 (Typer + Rich, httpx, pydantic, PyYAML, zstandard), packaged with PyInstaller into
single-file Windows / Linux executables.

## Graphical wizard

Prefer clicking to typing? Double-click `miyoo-provisioner-gui.exe` (or run `miyoo-provisioner gui`). A step-by-step wizard asks:

1. Firmware (OnionOS or Stock OS) and which SD card (auto-detected, with a warning if the card looks like the other firmware)
2. What to do: back up, restore, set up platforms, copy ROMs, install ports (only the steps you pick are shown)
3. Per-task options (backup contents/format/location, platforms, ROM folders + collision rule, a searchable port list with a
   per-port "my game files" folder)
4. **Review** - a plain-English plan, a dry-run preview (nothing written), and *Save as profile* for repeatable CLI runs
5. **Apply** - confirmation prompt, live log, Cancel, and a post-run summary with the game-data checklist

It uses the same engine as the CLI. Linux needs Tk (`sudo apt install python3-tk`) to run the GUI from source or build it.

## Commands


| Command | Purpose |
|---|---|
| `gui` | Open the graphical wizard |
| `init` | Write a starter `provision-profile.yaml` (asks Stock vs OnionOS) |
| `scan` | Detect SD cards and report the layout they resemble |
| `backup` | Timestamped snapshot (dir / zip / tar.zst), selective categories |
| `restore <snapshot>` | Restore chosen categories (refuses cross-OS unless `--force`) |
| `roms --rom-source <dir>` | Migrate ROMs into `Roms/<PLATFORM>/` (collision: skip / overwrite-newer / overwrite-all / checksum) |
| `ports list / install` | Search the catalog, interactive multi-select, install |
| `apply --profile p.yaml` | Platforms, ROM migration, ports, game data in one repeatable run |

Global: `--dry-run` (preview every change with sizes), `--cache-dir`, `--yes`. Every command also needs the firmware:
`--os stock|onionos`, the profile's `os_mode`, or the interactive prompt. `--target <path>` overrides auto-detection.

```powershell
miyoo-provisioner scan
miyoo-provisioner --dry-run apply --profile my-miyoo.yaml --target E:\
miyoo-provisioner backup --os onionos --target E:\ -c saves,bios,configs --format tar.zst
miyoo-provisioner ports install "Quake II" --os onionos --target E:\
```

See `provision-profile.example.yaml` for the full schema.

## Safety model

* Nothing is ever deleted; existing files are overwritten only when the chosen rule says so.
* Writes under `.tmp_update/` (OnionOS) or `.tmp_update/`, `miyoo/` (Stock) are refused outright.
* Writing under `Onion/` (OnionOS) or `Emu/`, `RetroArch/` (Stock) succeeds but is reported as a warning.
* `Saves/` is only read by backup and only written by an explicit `restore`.
* `.sh` files are always written with LF endings. `.DS_Store`, `Thumbs.db`, `desktop.ini`, `._*` are never copied.
* Port archives are path-sanitised (no `..`, absolute paths) and verified by size / SHA-256 when GitHub publishes a digest.

## Known limitations

* **Catalog URL:** the spec's `.../main/ports.json` returns 404; the repo's default branch is `master`, which is tried first (`main` is the fallback).
* **Stock OS ports:** stock firmware has no PORTS launcher. Archives are installed as-is (or under `App/<name>/`) and a note flags
  that launch is OnionOS-style (`Roms/PORTS` + `.sh`). Stock port support is best-effort and untested on hardware.
* **Platform "cores":** the profile's `core:` field is accepted but not applied (each use prints a "NOT applied" notice); platform
  provisioning creates `Roms/<CODE>` folders and reports missing `Emu/<CODE>` folders. It does not install emulators or switch cores.
* **Layout check:** only a card that clearly looks like the *other* firmware blocks a run (override with `--yes`). A blank or unrecognised
  card just warns, so you can provision or restore onto a freshly formatted card.
* **Dry-run and downloads:** `--dry-run` never writes to the SD card, but `ports install` / `apply` still download release archives into the
  local staging cache (`~/.miyoo-provisioner/cache`) so the preview can list exact files and sizes.
* **Ports without a zip/tar.gz release** (e.g. releases that ship only an `.ipk`) cannot be installed automatically and are reported as failures.
* **GUI:** backs up whole categories only (per-platform / per-emulator backup is CLI/profile only); the wizard is exercised by
  automated tests and screenshots on Windows only, and the Linux GUI build is untested.
* **Interactive backup:** with no `--categories`/`--profile` on a terminal you get a numbered category checklist (and optional per-folder
  picking for `roms` / `emus`); non-interactive runs default to `saves`.
* The Stock OS and OnionOS folder layouts are encoded from the spec and public knowledge, not verified against a physical card. Check
  `miyoo_provisioner/adapters.py` against your card before relying on it, and run with `--dry-run` first.
* `.7z` port archives are not supported (zip / tar.gz only). `GITHUB_TOKEN` is honoured to avoid API rate limits.

## Develop / build

```powershell
pip install -e ".[dev]"; pytest
./build_windows.ps1      # dist\miyoo-provisioner.exe
```
```bash
bash build_linux.sh      # dist/miyoo-provisioner
```
Tagging `v*` runs `.github/workflows/release.yml` (tests, Windows + Linux x86_64/arm64 builds, GitHub release).
