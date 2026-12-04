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
* Writes under `.tmp_update/`, `miyoo/` (the stock MainUI/libs, present on Onion cards too) and `System Volume Information/` are refused on both firmwares.
* Writing under `RetroArch/.retroarch` (OnionOS) or `Emu/`, `RetroArch/` (Stock) succeeds but is reported as a warning.
* **Automatic safety backup:** before any real write (apply, roms, ports install, restore, and the GUI) `Saves/` is snapshotted first;
  skipped on a blank card or when your own backup already includes saves. Opt out with `--no-auto-backup` (GUI: untick the box).
* **Free space + FAT32 preflight:** before ROM migration, each port install, game-data copy and restore, the tool estimates the bytes to write and
  compares them with the card's free space. A real run aborts *before writing that step* if it will not fit (needed vs free is reported); a dry-run
  prints the estimate and warns about any shortfall. Any single file over 4 GiB (FAT32 limit) is skipped with a warning (dry-run: "would skip").
  The estimate is conservative (overwritten files count at full size).
* `Saves/` is only read by backup and only written by an explicit `restore`.
* `.sh` files are always written with LF endings. `.DS_Store`, `Thumbs.db`, `desktop.ini`, `._*` are never copied.
* Port archives are path-sanitised (no `..`, absolute paths) and verified by size / SHA-256 when GitHub publishes a digest.

## microSD-only safeguard

Before any write to the card the tool identifies the device behind the target and refuses anything that is not removable SD media.
It does not rely on Windows' "removable" drive type (USB card readers are often reported as fixed disks); it queries the device's
bus type and removable flag instead (Linux: `/sys` and `/proc/mounts`).

| Situation | Result |
|---|---|
| SD / MMC bus, or removable USB media (card readers), FAT32/exFAT, root of the volume | allowed (USB shows a "make sure this is your reader" notice) |
| System / boot drive | **always refused, cannot be overridden** |
| Internal SATA/NVMe disk, USB hard disk, unidentifiable device, non-FAT filesystem, a sub-folder instead of the card root, > 2 TB | refused unless you type the drive name (CLI `--confirm-drive G:`, GUI prompt) |

Reading is never blocked: `scan`, `backup` (without `--restore`) and `--dry-run` only report what a real run would refuse. The engine
re-checks the target itself, so no front end can skip the guard. Every command prints a `Card:` line with the detected device
(for example `G:  "Onion"  Generic STORAGE DEVICE  bus=usb  119.1 GB  FAT32`) so you can confirm it is the right drive.

**This tool does not install firmware.** OnionOS or Stock OS must already be on the card (install Onion by extracting the official
release onto a FAT32 card as described in the [Onion docs](https://onionui.github.io/docs/installation/fresh); the device finishes
the install on first boot). Stock firmware is flashed by the device itself and is out of scope.

## Known limitations

* **Catalog URL:** the spec's `.../main/ports.json` returns 404; the repo's default branch is `master`, which is tried first (`main` is the fallback).
* **Stock OS ports:** stock firmware has no PORTS launcher. Archives are installed as-is (or under `App/<name>/`) and a note flags
  that launch is OnionOS-style (`Roms/PORTS` + `.sh`). Stock port support is best-effort and untested on hardware.
* **Platform "cores":** the profile's `core:` field is accepted but not applied (each use prints a "NOT applied" notice); platform
  provisioning creates `Roms/<CODE>` folders and reports missing `Emu/<CODE>` folders. It does not install emulators or switch cores.
* **Safeguard limits:** a USB card reader cannot be told apart from a USB flash stick, so USB removable media is allowed with a notice and
  the `Card:` line is the thing to check. macOS is not supported (the device cannot be identified, so writes always need the typed override).
  The Windows device query is verified on real hardware; the Linux one is covered by unit tests with a fake `/sys` only.
* **Layout check:** only a card that clearly looks like the *other* firmware blocks a run (override with `--yes`). A blank or unrecognised
  card just warns, so you can provision or restore onto a freshly formatted card.
* **Preflight scope:** the space check runs per step, so earlier steps of a profile (platform folders, a restore) may already have written
  when a later step (e.g. ROMs) is refused for lack of space. The automatic `Saves/` backup is written to the backup folder, not checked against the card.
* **Download progress:** terminals get a progress bar; the GUI log (and pipes) get a text line roughly every 10% (or every 1 MB if the size is unknown).
* **Dry-run and downloads:** `--dry-run` never writes to the SD card, but `ports install` / `apply` still download release archives into the
  local staging cache (`~/.miyoo-provisioner/cache`) so the preview can list exact files and sizes.
* **Ports without a zip/tar.gz release** (`.ipk`-only, `.7z`-only, source-only) are not installed; they are listed as `MANUAL INSTALL` with a
  link to the release page and do not count as failures.
* **GUI:** backs up whole categories only (per-platform / per-emulator backup is CLI/profile only); the wizard is exercised by
  automated tests and screenshots on Windows only, and the Linux GUI build is untested.
* **Interactive backup:** with no `--categories`/`--profile` on a terminal you get a numbered category checklist (and optional per-folder
  picking for `roms` / `emus`); non-interactive runs default to `saves`.
* **OnionOS layout** was checked against a real card (no top-level `Onion/` folder; `.tmp_update/` is the marker; settings live in
  `Saves/CurrentProfile/config` and `RetroArch/.retroarch`). **Stock OS support is experimental** and unverified on a real stock card
  (the CLI and GUI both say so). Public guides document only one stock fact - BIOS files live in `RetroArch/.retroarch/system` - and do
  not give a full stock listing, stock save locations or stock ROM folder names. Stock backups therefore cover several candidate paths
  (`Saves`, `RetroArch/.retroarch/saves|states|system|config`, `BIOS`, `App`, `RApp`, `Emu`, `Roms`); paths absent from a card are skipped.
  Folders `miyoo/`, `miyoo354/`, `.tmp_update/` and `System Volume Information/` are protected as a precaution. If you can send a
  top-level listing of a real stock card, `miyoo_provisioner/adapters.py` can be corrected to match.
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

## License

MIT - see [LICENSE](LICENSE). Not affiliated with Miyoo or OnionOS; port catalog data comes from [Producdevity/MiyooMini-Ports](https://github.com/Producdevity/MiyooMini-Ports). Use at your own risk and keep backups.
