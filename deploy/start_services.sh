#!/usr/bin/env bash
# Install systemd templates and /etc/ocr/INSTANCE.env first; see ocr.env.example.
set -euo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec "${OCR_CONTROL_PYTHON:-python3}" "$SCRIPT_DIR/run_service.py" start "${1:-default}"
