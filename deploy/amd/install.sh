#!/bin/bash
set -euo pipefail
command -v uv >/dev/null || { echo "Install uv in the WSL deployment PATH first" >&2; exit 1; }
base=/opt/paddleocr-server
data=/var/lib/paddleocr-server
conf=/etc/paddleocr-server
rev=104b2c073daf3dd0fa96d2f1eca46c5002f0e6f5
version=${1:?release id}
[[ $version =~ ^[a-zA-Z0-9_-]+$ ]]
target=$base/releases/$version
test ! -e "$target"
if ! test -s "$conf/owners.json" && ! test -s owner.json; then
 echo "First installation requires OCR_TOKEN or an existing owners.json" >&2
 exit 1
fi
id paddleocr >/dev/null 2>&1 || useradd --system -d "$data" -s /usr/sbin/nologin paddleocr
install -d -m 700 -o paddleocr -g paddleocr "$data"
runuser -u paddleocr -- mkdir -p "$data/.cache/torch/kernels"
install -d -m 750 -g paddleocr "$conf"
mkdir -p "$target" "$base/models"
if ! test -d "$base/runtime"; then
 cp -a /root/ocr-pipeline/gpu/venv "$base/runtime.new"
 chmod -R a+rX "$base/runtime.new"
 mv "$base/runtime.new" "$base/runtime"
fi
if ! test -d "$base/models/$rev"; then
 cp -a "/root/ocr-server/models/$rev" "$base/models/$rev.new"
 chmod -R a+rX "$base/models/$rev.new"
 mv "$base/models/$rev.new" "$base/models/$rev"
fi
cp -r amd_server deploy/amd schemas "$target/"
cp pyproject.toml uv.lock .python-version "$target/"
mkdir "$target/docs"
cp docs/BOOK_API.md docs/BOOK_ARTIFACT.md "$target/docs/"
chmod -R a+rX "$target"
if [ -s owner.json ] && ! test -e "$conf/owners.json";then
 install -m 640 -g paddleocr owner.json "$conf/owners.json"
fi
test -s "$conf/owners.json"
cat > "$conf/server.env" <<EOF
OCR_ROOT=$data
OCR_AUTH_FILE=$conf/owners.json
OCR_RESULT_HOURS=168
OCR_RESERVE_GIB=8
OCR_MANAGED=1
OCR_IDLE_SECONDS=300
HF_HUB_OFFLINE=1
MODEL=$base/models/$rev
HSA_ENABLE_DXG_DETECTION=1
LD_LIBRARY_PATH=/opt/rocm/lib:/opt/rocm-7.2.1/lib:/usr/lib/wsl/lib
PYTORCH_KERNEL_CACHE_PATH=$data/.cache/torch/kernels
OMP_NUM_THREADS=1
PYTHONUNBUFFERED=1
EOF
echo 'f /run/compute-gpu.lock 0644 root root -' >/etc/tmpfiles.d/paddleocr.conf
systemd-tmpfiles --create /etc/tmpfiles.d/paddleocr.conf
for unit in api worker; do
 if [ "$unit" = api ];then
  start="uvicorn amd_server.service:app --host 127.0.0.1 --port 18960 --no-access-log"
 else
  start=amd_server.scheduler
 fi
 cat > "/etc/systemd/system/paddleocr-$unit.service" <<EOF
[Unit]
Description=Personal OCR $unit
After=local-fs.target systemd-tmpfiles-setup.service
[Service]
User=paddleocr
WorkingDirectory=$base/current
EnvironmentFile=$conf/server.env
ExecStart=$base/runtime/bin/python -m $start
Restart=on-failure
RestartSec=10
TimeoutStopSec=150
KillMode=mixed
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ReadWritePaths=$data
ProtectHome=yes
Nice=10
MemoryMax=18G
[Install]
WantedBy=multi-user.target
EOF
done
cd "$target"
runuser -u paddleocr -- "$base/runtime/bin/python" -c 'import torch,transformers,cv2,uvicorn,amd_server.scheduler;print(torch.__version__,transformers.__version__)'
py="$base/runtime/bin/python"
site=$("$py" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')
uv pip freeze --python "$py" --path "$site" --exclude pip >requirements.lock
# uv normalizes distribution names and omits local wheel hashes from freeze.
"$py" - <<'PY'
import importlib.metadata as md
import json, re
from pathlib import Path

def entries(path):
    for line in Path(path).read_text().splitlines():
        name, spec = re.split(r"(?===| @ )", line, maxsplit=1)
        yield re.sub(r"[-_.]+", "-", name).lower(), spec

expected = dict(entries("amd/requirements.lock"))
actual = dict(entries("requirements.lock"))
for name, spec in expected.items():
    if "#sha256=" in spec:
        url, digest = spec.split("#sha256=")
        meta = json.loads(md.distribution(name).read_text("direct_url.json"))
        if meta["archive_info"]["hashes"]["sha256"] != digest:
            raise SystemExit(f"ROCm wheel hash mismatch: {name}")
        expected[name] = url
if expected != actual:
    raise SystemExit(f"Runtime mismatch: {expected.items() ^ actual.items()}")
PY
systemctl daemon-reload
systemctl enable paddleocr-{api,worker}
bash amd/switch.sh "$version"
