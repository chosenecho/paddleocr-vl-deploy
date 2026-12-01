# 部署与调优指南

运行目标为 Linux + NVIDIA GPU（兼容无 systemd 的 AutoDL 容器与裸机 Linux）。开发测试可在无 GPU 的 Python 3.10+ 环境离线运行。

## 1. 环境架构与版本约束

`deploy/01_install.sh` 会在 `BASE`（默认 `/root/autodl-tmp/ocr_deploy`）下创建两个隔离 Conda 环境，避免推理后端与网关依赖冲突：

- `fd_server`：运行 `paddleocr genai_server`（FastDeploy 后端）。锁定 `paddleformers==0.3.2`（FastDeploy 2.3.0 依赖 `paddleformers.trl`）与 `protobuf==4.25.8`（PaddlePaddle 3.2.1 在 `protobuf >= 6` 下会崩溃）。
- `ocr_client`：运行 `server_pool.py` 网关与多进程 `PaddleOCRVL` Worker。

## 2. 启停与环境变量

`deploy/start_services.sh` 直接通过 `nohup` 拉起后端与网关并轮询 `/health`，支持通过环境变量覆盖默认配置：

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `BASE` | `/root/autodl-tmp/ocr_deploy` | 环境、模型缓存与日志根目录 |
| `VLM_PORT` | `8118` | FastDeploy VLM 服务端口 |
| `OCR_API_PORT` | `8080` | Gateway HTTP 监听端口 |
| `OCR_WORKERS` | `6` | 版面分析 GPU Worker 进程数 |
| `VL_REC_MAX_CONCURRENCY` | `64` | 每个 Worker 的块识别并发上限 |
| `OCR_MAX_QUEUED_REQUESTS` | `2 * OCR_WORKERS` | 最大排队请求数 |
| `OCR_QUEUE_TIMEOUT_SEC` | `30` | 请求排队超时（秒） |
| `OCR_MAX_REQUEST_BYTES` | `67108864` | 单请求最大字节数（64 MiB） |
| `OCR_MAX_FILES` / `OCR_MAX_PAGES` | `16` / `20` | 单请求最大文件数 / 页数 |
| `OCR_RETRY_BUDGET_PER_PAGE` | `2` | 单页幻觉/低字数质量重试上限 |

### 显存配比起点

- **48 GB 显存（如 L40 / A40 / RTX 6000 Ada）**：`fastdeploy_config.yml` 默认 `gpu-memory-utilization: 0.45`，配合 `OCR_WORKERS=6`、`VL_REC_MAX_CONCURRENCY=64`。
- **24 GB 显存（如 RTX 4090 / A10）**：建议从 `OCR_WORKERS=2`、`VL_REC_MAX_CONCURRENCY=32` 及调低 `fastdeploy_config.yml` 中的显存占用与序列上限开始实测。

## 3. 压测与离线测试

```bash
# 服务端吞吐与显存压测（需服务已启动）
python deploy/bench_test.py --input-dir /data/samples --batch-size 2 --concurrency 8 --upload --sample-gpu

# 离线单元测试
python -m unittest discover -s tests -v
```
