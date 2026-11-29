#!/usr/bin/env bash
# Stops only the named systemd instance, including its descendants in its cgroup.
set -euo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec "${OCR_CONTROL_PYTHON:-python3}" "$SCRIPT_DIR/run_service.py" stop "${1:-default}"
