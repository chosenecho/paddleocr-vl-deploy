# PaddleOCR-VL 1.8 整书识别服务

将一份 PDF 或图片交给算力机，取回包含 Markdown、页码索引和质量报告的 ZIP。服务端负责拆页、排队、识别、恢复和打包。应用只需通过 HTTP 提交和领取。

## 从这里开始

| 想做什么 | 去哪里 |
|---|---|
| 扫描本地 PDF | 在配套仓库 `paddleocr-vl-scan` 运行 `python scan.py "书名.pdf"`，结果保存在原件旁 |
| 给自己的程序接入 OCR | [book-v1 调用指南](docs/BOOK_API.md) 包含连接、授权、提交、下载校验与确认清理 |
| 查服务状态、部署或回退 | [AMD 运维手册](docs/AMD_OPERATIONS.md) |
| 看支持范围和实测效果 | [服务端 PRD](docs/SERVER.md) · [正式验收](docs/M8_ACCEPTANCE.md) · [真实 PDF 质量记录](docs/PDF_QUALITY.md) |
| 在隔离环境开发和验证 | [开发说明](amd_server/README.md) |

家庭算力机使用 WSL2 和 RX 7800 XT。服务监听算力机回环端口 `18960`。已配置 SSH 时可运行 `pc tunnel 18960`，保持隧道开启，查看 [在线指南](http://127.0.0.1:18960/guide) 或 [OpenAPI](http://127.0.0.1:18960/openapi.json)。单文件脚本默认自行建立连接。

## 维护位置

| 修改范围 | 代码 | 同步更新 |
|---|---|---|
| HTTP、任务状态和交付格式 | `amd_server/service.py`、`contract.py`、`book.py` | [接口契约](docs/BOOK_API.md) 同时供线上 `/guide` 读取，核对 OpenAPI 和调用方兼容性 |
| 推理、调度和恢复 | `amd_server/engine.py`、`worker.py`、`scheduler.py`、`pipeline.py`、`journal.py` | 能力或限制变更写入 [PRD](docs/SERVER.md) |
| 版面、读序和质量 | `amd_server/document.py`、`layout.py`、`quality.py` | 样本、现象和复验结果写入 [质量记录](docs/PDF_QUALITY.md) |
| 安装、升级和回退 | `deploy/amd/` | 操作步骤写入 [运维手册](docs/AMD_OPERATIONS.md)，实测结果单独记录 |

日常本地回归用 `python -m unittest discover -s tests -p "test_amd*.py"`。`tests/amd_*.py` 包含真机验收工具，按需单独运行。过往设计见 [M7 质量改进](docs/M7_QUALITY_PLAN.md) 和 [M8 部署计划](docs/M8_PLAN.md)。

## 已有逐页客户端

使用 `/layout-parsing` 和默认端口 `8080` 的程序请看 [传统网关启动说明](docs/GATEWAY.md)、[部署与调优](docs/DEPLOYMENT.md) 和 [逐页 API](docs/API.md)。这条路线包括 NVIDIA Docker 网关和早期 AMD ROCm 原型，使用独立的部署文件。发布传统 Docker 镜像不会升级整书服务。

[MIT License](LICENSE) 适用于本项目代码。基础镜像、模型和依赖遵循各自许可。
