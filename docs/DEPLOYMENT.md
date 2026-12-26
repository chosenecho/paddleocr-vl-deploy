# 部署 PaddleOCR-VL 1.8

> 本文属于[传统逐页网关](GATEWAY.md)。家庭算力机整书服务请看 [AMD 运维手册](AMD_OPERATIONS.md) 和 [正式验收](M8_ACCEPTANCE.md)。

## 安装与启停

服务器需要 Linux x86-64、NVIDIA GPU、可供 Docker 使用的 GPU 运行环境和支持 `gpus: all` 的 Compose。只有客户端时，直接连接已部署的网关即可。没有 Docker 的租用实例无法直接使用本部署包。两项服务共用一张显卡，显存和启动耗时取决于驱动、模型缓存及并发设置。

从发布分支获取最小配置，或使用项目内的 `deploy` 目录。

```bash
mkdir -p ocr && cd ocr
for file in compose.yml vllm_config.yml; do
  curl -fSL "https://raw.githubusercontent.com/chosenecho/paddleocr-vl-deploy/codex/release-v1.8/deploy/$file" -o "$file"
done
docker compose config --quiet
docker compose pull
docker compose up -d --wait
curl -fsS http://127.0.0.1:8080/ready
docker compose logs --tail 60
```

检查 `modelIdentity` 的模型为 `PaddleOCR-VL-1.8-0.9B`，流水线为 `v1.8`，后端为 `vllm-server`。探针会检查推理服务的健康状态、模型列表以及网关工作进程。使用 `docker compose down` 停服。仅在确实想清空模型缓存时才删除卷。

在完整源码根目录也可以依次执行 `bash deploy/01_install.sh`、`bash deploy/start_services.sh`、`bash deploy/stop_services.sh`，分别对应拉取、启动和停止。自行构建网关时运行 `docker build -t ghcr.io/chosenecho/paddleocr-vl-deploy:1.8 deploy`，随后直接执行启动命令。

## 镜像与数据

- 网关由 GHCR 提供，模型后端使用[官方 PaddleOCR](https://www.paddleocr.ai/main/en/version3.x/pipeline_usage/PaddleOCR-VL.html) 的 3.8 vLLM 0.19.0 镜像。两者各自运行，兼顾依赖隔离和独立更新。基础镜像按摘要固定。
- 首次启动从 BOS 下载模型，推理端和版面模型分别保存在 `vlm_cache`、`layout_cache` 命名卷中。保持相同的 Compose 项目名即可跨容器复用。首次启动时间包含权重下载和推理编译。下载中断时先查日志、网络、剩余空间与卷权限。
- 默认将 Compose 文件旁的 `input/` 只读挂载到网关 `/data`。Base64 请求无需挂载输入文件。预上传场景请将 `OCR_DATA_DIR` 和 `OCR_MOUNT_PATH` 都设为同一专用绝对路径，确保容器用户可读。避免挂载密钥、用户主目录和无关数据。
- 网关允许本地路径和 URL 输入，没有内置鉴权。保持端口仅供本机使用，远程客户端通过 SSH 隧道访问。公开分发镜像不会开放自己的 OCR 服务。

## 参数与诊断

| 配置 | 默认 | 用途 |
| --- | --- | --- |
| `OCR_TAG` | `1.8` | 网关镜像标签 |
| `OCR_API_PORT` | 8080 | 本机访问端口 |
| `OCR_WORKERS` | 1 | GPU 版面检测进程数 |
| `VL_REC_MAX_CONCURRENCY` | 16 | 每个进程的识别并发 |
| `vllm_config.yml` | 0.45 / 16 / 32768 | 显存比例、最大序列数、批量 token 上限 |

请求上限默认为 64 MiB、16 个文件、20 页、单图 4000 万像素。需要改变时，在 Compose 的网关 `environment` 中设置 `OCR_MAX_REQUEST_BYTES`、`OCR_MAX_FILES`、`OCR_MAX_PAGES`、`OCR_MAX_IMAGE_PIXELS`。若出现显存不足，先确认没有其他推理进程，再按实际显存调节批量 token 和 worker 数。

```bash
docker compose exec gateway python bench_test.py --input-dir /data --server-url http://127.0.0.1:8080 --concurrency 2 --batch-size 4 --batch-requests 3 --single-total 12
```

压测前向输入目录放置少量样页。直接提交未嵌入中文字体的 PDF 时，PDFium 需要中文替代字体。网关镜像构建时会检查中文字体。在安装 PyMuPDF 的客户端从源码根目录运行 `python tests/check_cjk_pdf.py --url http://127.0.0.1:8080`，校验中文页、空白页与重复中文页。
