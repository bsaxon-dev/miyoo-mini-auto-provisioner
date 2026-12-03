# Build standalone executables (no Python needed on the target machine):
#   dist\miyoo-provisioner.exe      command-line tool (also: miyoo-provisioner.exe gui)
#   dist\miyoo-provisioner-gui.exe  double-click wizard, no console window
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
python -m pip install --quiet -e ".[dev]"
python -m PyInstaller --noconfirm --clean --onefile --name miyoo-provisioner `
    --collect-submodules miyoo_provisioner `
    --hidden-import zstandard `
    packaging/entry.py
python -m PyInstaller --noconfirm --onefile --windowed --name miyoo-provisioner-gui `
    --collect-submodules miyoo_provisioner `
    --hidden-import zstandard `
    packaging/gui_entry.py
Write-Host "Built: dist\miyoo-provisioner.exe and dist\miyoo-provisioner-gui.exe"
