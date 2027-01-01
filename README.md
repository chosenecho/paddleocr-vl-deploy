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

## Python 环境

使用 uv 0.11.14，Python 版本由 `.python-version` 指定。依赖由 `pyproject.toml` 和 `uv.lock` 管理。默认环境支持 CPU 测试，无需下载 PyTorch。

~~~shell
uv sync --locked
uv run --locked python -m unittest discover -s tests -v
~~~

修改依赖用 `uv add`、`uv add --dev` 或 `uv add --group 组名`，同步提交锁文件。modal 组用于本地调用，cuda 组用于 Modal Linux 镜像。AMD 环境见 [隔离开发说明](amd_server/README.md)。

## 提交前检查

在仓库根目录运行以下命令。需要 Git、Python 3.11+ 和 uv 0.11.14。首次运行需要下载 Python 3.12 和依赖。

~~~shell
python tools/check.py
~~~

检查对象是 **Git 暂存区**。请先暂存要提交的改动，包括新增文件。脚本会提示尚未暂存的已跟踪修改，不会把未跟踪文件、当前虚拟环境或旧产物复制到检查目录。只检查文件时用 `python tools/check.py --files-only`。

- 快速检查覆盖 Markdown 行内相对链接和标题锚点、常见私有数据文件与明文凭据特征。它不能识别所有秘密，提交前仍需核对文件清单。
- 完整检查在临时目录创建新虚拟环境。核对 book-v1 指南、OpenAPI、任务示例和响应字段，运行 CPU 回归，检查部署包内文件及两次构建的哈希。Linux 还会检查部署脚本语法。
- 分支推送、拉取请求及手动触发会在 Windows 和 Ubuntu 运行同一入口。日常检查不连接算力机，不发布产物。真机验收按需单独运行。

## Modal 私有部署测试

已登录 Modal 的环境中，在仓库根目录运行以下命令。第一条会创建或更新当前工作区的同名应用，第二条只调用已部署的函数。构建和 GPU 调用可能产生费用。

~~~powershell
uv run --locked --group modal modal deploy deploy/modal_ocr.py
uv run --locked --group modal python deploy/modal_smoke.py
~~~

[部署入口](deploy/modal_ocr.py) 使用单个 NVIDIA L4 容器，空闲缩容窗口设为 10 秒。私有应用 `paddleocr-vl-book-test` 的 `recognize` 函数接收文件字节和 MIME 类型，在容器内通过 FastAPI TestClient 调用任务接口，返回 ZIP、任务状态、设备信息及两段耗时（秒）。单次调用时限为 2 小时。同一容器复用模型。原件和数据库使用临时目录，调用结束后清理。没有对外 HTTP 地址，现有扫描客户端仍连接原服务。

[冒烟测试](deploy/modal_smoke.py) 会生成两页中英文 PDF，检查 ZIP 校验和、页码及正文顺序。重复执行会覆盖本地的 `output/modal.pdf` 和 `output/modal.zip`。成功时打印 `PASS`。


### 断点恢复和指定页重跑

默认调用不跨任务保存页面。要恢复长任务，调用方应在首次提交之前生成随机的 `resume_key` 并安全保存。重试时传入相同的文件字节、MIME 类型和密钥。服务用这三项和检查点版本区分任务。检查点只在当前 Modal 工作区的私有 Volume 上保存，包含 OCR 文字和图片。不要把密钥写进日志。

~~~python
import modal
import secrets
from pathlib import Path

ocr = modal.Function.from_name("paddleocr-vl-book-test", "recognize")
data = Path("sample.pdf").read_bytes()
key = secrets.token_hex(32)  # 实际应用需在请求前持久化，恢复时读取原值
archive, status, info, *_ = ocr.remote(
    data, "application/pdf", resume_key=key, retain=True
)
Path("first.zip").write_bytes(archive)
# 保持文件不变，只重算 PDF 的第 10 页，同时重新生成整本结果包。
archive, status, info, *_ = ocr.remote(
    data, "application/pdf", resume_key=key, retry_pages=(10,)
)
Path("revised.zip").write_bytes(archive)
print(info["restoredPages"])
~~~

启用恢复后，首个有效页面完成时提交检查点，后续按约 30 秒间隔和任务结束时提交。中断后可能需要重算最近尚未提交的页面。损坏或含有 `text_incomplete` 的页面会重新识别。默认在服务端成功生成、校验并确认 ZIP 后清理检查点，此时客户端可能仍在下载。需要跨下载失败重领或后续修订时用 `retain=True`。保留的检查点和中断任务没有定期清理机制，使用相同参数再次成功调用并省略 `retain` 即可清理，或由工作区管理员清理专用 Volume。长书仍应预留下载和打包时间。

多页任务允许对局部无法识别的文字保留原图并继续。使用结果前应检查 `reviewPages` 和 ZIP 中的 `quality.md`，详见[任务交付说明](docs/BOOK_API.md)。
