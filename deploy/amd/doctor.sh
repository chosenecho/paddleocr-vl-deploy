#!/bin/bash
set -euo pipefail
cd /opt/paddleocr-server
readlink current
systemctl is-enabled paddleocr-api paddleocr-worker
systemctl is-active paddleocr-api paddleocr-worker
curl --noproxy '*' --fail --silent --show-error http://127.0.0.1:18960/health
echo
cat /var/lib/paddleocr-server/worker.json
echo
if test -s /var/lib/paddleocr-server/probe.json; then
  echo 'Last GPU warmup (check release and timestamp):'
  cat /var/lib/paddleocr-server/probe.json
  echo
else
  echo 'No GPU warmup recorded yet'
fi
df -h /var/lib/paddleocr-server /mnt/d
test -s /etc/paddleocr-server/owners.json
test -r /dev/dxg
test -r /run/compute-gpu.lock
test -s /mnt/d/Compute/paddleocr.guard
test "$(($(date +%s)-$(stat -c %Y /mnt/d/Compute/paddleocr.guard)))" -lt 15
echo 'Guard heartbeat OK'
ss -ltn 'sport = :18960'
