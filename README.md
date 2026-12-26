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

[MIT License](LICENSE) 适用于本项目代码。基础模型和依赖遵循各自许可。

## 提交前检查

在仓库根目录运行以下命令。需要 Git、Python 3.11+ 和 uv 0.11.14。首次运行需要下载 Python 3.12 和依赖。

~~~shell
python tools/check.py
~~~

检查对象是 **Git 暂存区**。请先暂存要提交的改动，包括新增文件。脚本会提示尚未暂存的已跟踪修改，不会把未跟踪文件、当前虚拟环境或旧产物复制到检查目录。只检查文件时用 `python tools/check.py --files-only`。

- 快速检查覆盖 Markdown 行内相对链接和标题锚点、常见私有数据文件与明文凭据特征。它不能识别所有秘密，提交前仍需核对文件清单。
- 完整检查在临时目录创建新虚拟环境。核对 book-v1 指南、OpenAPI、任务示例和响应字段，运行 CPU 回归，检查部署包内文件及两次构建的哈希。Linux 还会检查部署脚本语法。
- 分支推送、拉取请求及手动触发会在 Windows 和 Ubuntu 运行同一入口。日常检查不连接算力机，不发布产物。真机验收按需单独运行。
