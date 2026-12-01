# PaddleOCR-VL GPU 推理网关

面向 Linux / AutoDL GPU 节点的无状态 OCR HTTP 推理服务：多个版面分析 GPU Worker 进程通过 `WorkerPool` 共享本地 FastDeploy VLM 推理后端，暴露 `/health` 与 `/layout-parsing`。

```text
客户端 (如 paddleocr-vl-scan)
  │  POST /layout-parsing  (PDF / 图片 / Base64 / URL / 本地路径)
  ▼
FastAPI Gateway (deploy/server_pool.py)
  ├─▶ WorkerPool (spawn 多进程, 单页质量护栏 deploy/quality.py)
  └─▶ FastDeploy VLM Server (:8118, PaddleOCR-VL-1.6-0.9B)
```

> 批量 PDF 扫描、预检与断点续传由配套客户端 [paddleocr-vl-scan](https://github.com/chosenecho/paddleocr-vl-scan) 负责，本仓库专注服务端部署与推理压测。

## 快速开始（AutoDL / Linux GPU）

```bash
# 1. 创建双环境并安装 PaddlePaddle-GPU + FastDeploy + Gateway 依赖（内置国内镜像）
bash deploy/01_install.sh

# 2. 启动 FastDeploy 后端与 Gateway（默认监听 :8080，不依赖 systemd）
bash deploy/start_services.sh

# 3. 健康检查与单图测试
curl -f http://127.0.0.1:8080/health
curl -X POST http://127.0.0.1:8080/layout-parsing \
  -H 'Content-Type: application/json' \
  -d '{"file":"/data/sample.png","returnPrunedResult":false}'

# 停止全部服务
bash deploy/stop_services.sh
```

本地配合 `paddleocr-vl-scan` 使用时，通过 SSH 转发网关端口即可：

```bash
ssh -N -L 18080:127.0.0.1:8080 root@<autodl-host> -p <ssh-port>
```

## 文档

- [部署与显存调优](docs/DEPLOYMENT.md)：环境变量、48GB / 24GB 显存配比、依赖锁定原因与压测脚本。
- [API 参考](docs/API.md)：`/health`、`/layout-parsing` 请求参数（含 `compactPrunedResult`）、质量标记与示例。

[MIT License](LICENSE)
