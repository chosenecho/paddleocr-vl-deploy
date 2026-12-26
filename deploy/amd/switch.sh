#!/bin/bash
set -euo pipefail
base=/opt/paddleocr-server
data=/var/lib/paddleocr-server
[[ $1 =~ ^[a-zA-Z0-9_-]+$ ]]
test -f "$base/releases/$1/amd_server/service.py"
previous=$(readlink "$base/current" || true)
restore() {
 if test -n "$previous"; then
  systemctl stop paddleocr-worker paddleocr-api || true
  ln -sfn "$previous" "$base/current"
  systemctl start paddleocr-api paddleocr-worker
 fi
}
trap restore ERR
systemctl stop paddleocr-worker paddleocr-api
if test -L "$base/current"; then
  umask 077
  mkdir -p "$base/backups"
  tar -C "$data" --exclude=.cache --exclude=.config -cf "$base/backups/$(date +%s%N).tar" .
  readlink "$base/current" >"$base/previous"
fi
if test -f "$base/releases/$1/amd/seed.py"; then
  python3 "$base/releases/$1/amd/seed.py" | runuser -u paddleocr -- python3 "$base/releases/$1/amd/seed.py" --merge
fi
ln -sfn "$base/releases/$1" "$base/next"
mv -Tf "$base/next" "$base/current"
systemctl start paddleocr-api paddleocr-worker
curl --noproxy '*' -fsS --retry 12 --retry-delay 1 --retry-connrefused http://127.0.0.1:18960/health
systemctl is-active paddleocr-worker
