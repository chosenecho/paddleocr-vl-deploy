#!/usr/bin/env bash
set -euo pipefail
exec docker compose -f "$(dirname "$0")/compose.yml" up -d --wait
