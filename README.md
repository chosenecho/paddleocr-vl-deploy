# PaddleOCR-VL 1.8 GPU 推理网关

当前 Server 产品方向、AMD 单卡架构、开发进度、验收结果和未完成事项统一记录在 [Server 说明](docs/SERVER.md)。下文保留现有 NVIDIA 部署方式、HTTP 接口和 ROCm 原型的运行资料，不代表 AMD Server 已达到最终目标。

面向 Linux x86-64 NVIDIA GPU 服务器。模型固定为 PaddleOCR-VL-1.8-0.9B，版面检测使用 PP-DocLayoutV4。网关镜像提供 HTTP 接口、并发调度、批量处理和单页质量重试，配套的官方 vLLM 推理容器负责模型生成。Windows、macOS 和 Linux 客户端都可通过 HTTP 使用。

## 启动

在具备 NVIDIA 容器运行环境和 Docker Compose 2.30+ 的服务器上，取得 `deploy/compose.yml` 和 `deploy/vllm_config.yml`，放在同一目录。以下命令从仓库根目录运行。

```bash
docker compose -f deploy/compose.yml pull
docker compose -f deploy/compose.yml up -d --wait
curl -fsS http://127.0.0.1:8080/ready
```

首次启动需要联网下载权重。普通停服保留缓存。

```bash
docker compose -f deploy/compose.yml down
```

网关镜像为 `ghcr.io/chosenecho/paddleocr-vl-deploy:1.8`，同步提供 `latest`。单独运行网关需要可用的配套推理服务。完整启动请使用 Compose。默认仅监听宿主机回环地址，远程使用请转发端口。

```bash
ssh -N -L 18080:127.0.0.1:8080 user@gpu-host
```

- [部署与调优](docs/DEPLOYMENT.md)包含持久卷、输入目录、源代码构建和排错方法。
- [HTTP API](docs/API.md)包含 Base64 调用、响应结构、限制和质量标记。
- [扫描客户端](https://github.com/chosenecho/paddleocr-vl-scan)在本地负责预检、PDF 渲染、断点续扫、Markdown 合并和导出。

[MIT License](LICENSE) 适用于本项目代码。基础镜像、模型和依赖遵循各自许可。

## AMD ROCm development backend

RX 7000 series and other ROCm-compatible AMD GPUs can use a Transformers backend. It exposes the scan client's `/layout-parsing` page and Markdown response contract. This backend does not provide PaddleOCR layout boxes, server-side image crops, chart or seal recognition, orientation correction, or the NVIDIA gateway quality-retry pipeline. The scan client can create crops locally. Treat quality flags as informational until real-book acceptance is complete.

On a ROCm Linux host with `/dev/kfd`, `/dev/dri`, and a matching ROCm PyTorch container, place PaddleOCR-VL-1.8 model files in `models/PaddleOCR-VL-1.8`, then run:

```sh
docker compose -f deploy/compose.rocm.yml build
docker compose -f deploy/compose.rocm.yml up -d
curl http://127.0.0.1:8080/health
```

Set `ROCM_MODEL_DIR` and `OCR_DATA_DIR` as needed. ROCm/PyTorch compatibility depends on host GPU and driver. The production NVIDIA stack remains `deploy/compose.yml`.
