#!/usr/bin/env bash
# Requires BOTH real GPU-validated locks + .metadata.json in this directory.
# Existing venv/Conda targets must match lock Python versions. Creating a new
# venv requires this controller's Python patch version to match the lock.
# Usage: OCR_CONTROL_PYTHON=/path/to/python bash 01_install.sh /etc/ocr/default.env
# No global pip/conda/shell configuration is modified.
set -euo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec "${OCR_CONTROL_PYTHON:-python3}" "$SCRIPT_DIR/dependency_lock.py" install \
  --env-file "${1:-/etc/ocr/default.env}"
