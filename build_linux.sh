#!/usr/bin/env bash
# Build standalone Linux binaries (x86_64 or arm64, matching the build machine).
#   dist/miyoo-provisioner       command-line tool (also: miyoo-provisioner gui)
#   dist/miyoo-provisioner-gui   wizard
# The build machine needs Tk for the GUI:  sudo apt install python3-tk
set -euo pipefail
cd "$(dirname "$0")"
python3 -c "import tkinter" 2>/dev/null || { echo "tkinter missing: sudo apt install python3-tk" >&2; exit 1; }
python3 -m pip install --quiet -e ".[dev]"
python3 -m PyInstaller --noconfirm --clean --onefile --name miyoo-provisioner \
    --collect-submodules miyoo_provisioner --hidden-import zstandard packaging/entry.py
python3 -m PyInstaller --noconfirm --onefile --windowed --name miyoo-provisioner-gui \
    --collect-submodules miyoo_provisioner --hidden-import zstandard packaging/gui_entry.py
echo "Built: dist/miyoo-provisioner and dist/miyoo-provisioner-gui ($(uname -m))"
