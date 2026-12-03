#!/usr/bin/env bash
# Build a standalone Linux binary (x86_64 or arm64, matching the build machine).
set -euo pipefail
cd "$(dirname "$0")"
python3 -m pip install --quiet -e ".[dev]"
python3 -m PyInstaller --noconfirm --clean --onefile --name miyoo-provisioner \
    --collect-submodules miyoo_provisioner \
    --hidden-import zstandard \
    packaging/entry.py
echo "Built: dist/miyoo-provisioner ($(uname -m))"
