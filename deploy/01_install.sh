#!/usr/bin/env bash
set -euo pipefail

export PATH=/root/miniconda3/bin:/usr/local/cuda/bin:$PATH
BASE="${BASE:-/root/autodl-tmp/ocr_deploy}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mkdir -p "$BASE"/{envs,cache/pip,cache/conda,cache/paddlex,cache/hf,cache/modelscope,cache/tmp,logs,config,scripts}

# Domestic mirrors & cache paths (keep / clean)
export CONDA_PKGS_DIRS="$BASE/cache/conda"
export PIP_CACHE_DIR="$BASE/cache/pip"
export PADDLE_PDX_CACHE_HOME="$BASE/cache/paddlex"
export PADDLE_PDX_MODEL_SOURCE="${PADDLE_PDX_MODEL_SOURCE:-BOS}"
export PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True"
export HF_HOME="$BASE/cache/hf"
export HF_ENDPOINT="${HF_ENDPOINT:-https://hf-mirror.com}"
export MODELSCOPE_CACHE="$BASE/cache/modelscope"
export TMPDIR="$BASE/cache/tmp"

mkdir -p ~/.pip
cat > ~/.pip/pip.conf << 'PIP_EOF'
[global]
index-url = https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple
trusted-host = mirrors.tuna.tsinghua.edu.cn
timeout = 120
PIP_EOF

cat > ~/.condarc << 'CONDARC_EOF'
channels:
  - https://mirrors.tuna.tsinghua.edu.cn/anaconda/pkgs/main/
  - https://mirrors.tuna.tsinghua.edu.cn/anaconda/pkgs/r/
show_channel_urls: true
default_channels:
  - https://mirrors.tuna.tsinghua.edu.cn/anaconda/pkgs/main/
  - https://mirrors.tuna.tsinghua.edu.cn/anaconda/pkgs/r/
CONDARC_EOF

echo "=== [1/4] Creating Python 3.10 conda environments ==="
if [ ! -d "$BASE/envs/fd_server" ]; then
  conda create -y --override-channels -c https://mirrors.tuna.tsinghua.edu.cn/anaconda/pkgs/main/ -p "$BASE/envs/fd_server" python=3.10
fi
if [ ! -d "$BASE/envs/ocr_client" ]; then
  conda create -y --override-channels -c https://mirrors.tuna.tsinghua.edu.cn/anaconda/pkgs/main/ -p "$BASE/envs/ocr_client" python=3.10
fi

echo "=== [2/4] Installing PaddlePaddle-GPU + PaddleOCR + FastDeploy in fd_server ==="
FD_BIN="$BASE/envs/fd_server/bin"
FD_PY="$FD_BIN/python"
"$FD_PY" -m pip install -U pip
"$FD_PY" -m pip install paddlepaddle-gpu==3.2.1 -i https://www.paddlepaddle.org.cn/packages/stable/cu126/ --extra-index-url https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple
"$FD_PY" -m pip install -U "paddleocr[doc-parser]>=3.6.0"
PATH="$FD_BIN:$PATH" "$FD_BIN/paddleocr" install_genai_server_deps fastdeploy
# FastDeploy 2.3.0 requires paddleformers.trl; PaddlePaddle 3.2.1 breaks under protobuf >= 6
"$FD_PY" -m pip install --no-deps "paddleformers==0.3.2"
"$FD_PY" -m pip install "protobuf==4.25.8"

echo "=== [3/4] Installing PaddlePaddle-GPU + PaddleOCR-VL-1.6 + API deps in ocr_client ==="
CL_BIN="$BASE/envs/ocr_client/bin"
CL_PY="$CL_BIN/python"
"$CL_PY" -m pip install -U pip
"$CL_PY" -m pip install paddlepaddle-gpu==3.2.1 -i https://www.paddlepaddle.org.cn/packages/stable/cu126/ --extra-index-url https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple
"$CL_PY" -m pip install -U "paddleocr[doc-parser]>=3.6.0" safetensors fastapi uvicorn httpx aiohttp pypdf pypdfium2 Pillow

echo "=== [4/4] Syncing runtime scripts & verifying ==="
cp -f "$SCRIPT_DIR"/*.py "$SCRIPT_DIR"/*.sh "$BASE/scripts/"
cp -f "$SCRIPT_DIR/fastdeploy_config.yml" "$BASE/config/fastdeploy_config.yml"
"$FD_PY" -c "import paddle, fastdeploy, paddleocr; print('fd_server OK -> paddle:', paddle.__version__, 'fastdeploy:', fastdeploy.__version__)"
"$CL_PY" -c "import paddle, paddleocr, fastapi, httpx; print('ocr_client OK -> paddle:', paddle.__version__, 'cuda:', paddle.device.is_compiled_with_cuda())"
echo "=== INSTALL_ALL_DONE ==="
