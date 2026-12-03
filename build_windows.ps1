# Build a standalone miyoo-provisioner.exe (no Python needed on the target machine).
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
python -m pip install --quiet -e ".[dev]"
python -m PyInstaller --noconfirm --clean --onefile --name miyoo-provisioner `
    --collect-submodules miyoo_provisioner `
    --hidden-import zstandard `
    packaging/entry.py
Write-Host "Built: dist\miyoo-provisioner.exe"
