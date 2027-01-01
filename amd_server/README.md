# AMD 文档服务

[独立调用说明](../docs/BOOK_API.md) · 正式服务提供 `/guide` 与 `/openapi.json`，接入不依赖扫描工作台。

正式服务使用 [M8 运维手册](../docs/AMD_OPERATIONS.md)。下文命令用于隔离开发验证。

在 RX 7800 XT 的 WSL2 Ubuntu 中使用独立开发环境。以下从项目根目录运行。先同步公共推理依赖，再通过 uv 安装与本机驱动匹配的 ROCm 轮子。不要使用 cuda 组，也不要在生产虚拟环境上运行 uv sync。后续同步保留 --inexact，避免删除设备专用包。

```bash
uv sync --locked --inexact --no-dev --group inference
source .venv/bin/activate
uv pip install "$ROCM_TORCH_WHL" "$ROCM_TORCHVISION_WHL" "$ROCM_TRITON_WHL"
uv pip check
export MODEL=/path/to/PaddleOCR-VL-1.8
python -m amd_server.engine "$MODEL" sample.png page.pdf --out output/run01
PYTHONPATH=. python tests/amd_m1.py "$MODEL" output/m1-run01
```

单页 PDF 或图片按输入顺序写入新目录，逐页输出 Markdown，标准输出为不含正文的诊断记录。生成上限默认 1024，可用 --tokens 调整。出现 truncated 需核对页尾。验收使用单独的空目录。

## M2 图文包

从项目根目录执行以下命令。目标 ZIP 成功校验后会替换同名文件。验收脚本使用全新的 m2 目录，运行时该目录不能已存在。

```bash
python -m amd_server.book "$MODEL" book.pdf output/book.zip
PYTHONPATH=. python tests/amd_m2.py "$MODEL"
PYTHONPATH=. python tests/verify_amd_m2.py m2
```

离线检查只需要 CPU 侧依赖。document.md 通过相对路径引用 images，pages.json 保存物理页号、插图名和问题标记。质量报告的 blank、low_text、split_review 标记分别表示空白、少字和分区补识别。当前扫描件图像定位依赖连通区域和颜色分布，复杂线稿、跨栏和文字环绕仍需人工检查。

## 持久任务

在 WSL 的 Linux 本地文件系统中选定私有工作目录。两个终端使用相同环境变量和工作目录，分别启动一个 API 和一个 GPU 进程。异常退出后以相同路径重启。

```bash
export OCR_ROOT="$HOME/.local/share/amd-ocr"
export MODEL=/path/to/PaddleOCR-VL-1.8
python -m uvicorn amd_server.service:app --host 127.0.0.1 --port 18961
# 第二个终端设置相同环境后运行
python -m amd_server.worker
```

只供可信本机用户或私有隧道使用。调用者自行生成并保管随机访问凭据，服务端按凭据摘要隔离任务，没有公共接入认证或计费。所有任务请求携带 Authorization 请求头，值为 Bearer 加一个空格及至少 32 字符的高熵随机令牌。提交时另需 Idempotency-Key。勿把令牌写入日志。

| 操作 | 请求 |
|---|---|
| 查询限制 | GET /tasks/policy |
| 原件上传 | POST /tasks，原始字节及 application/pdf、image/png 或 image/jpeg |
| 查询 | GET /tasks/{id}，ready 时记录 size、checksum、expires 和 reviewPages，失败时查看 error 和 failedPage |
| 下载 | GET /tasks/{id}/result，下载至本地并复算 SHA-256 |
| 确认 | POST /tasks/{id}/ack?checksum=已核验的摘要，确认后服务端清理结果 |
| 取消或重试 | DELETE /tasks/{id} 或 POST /tasks/{id}/retry |

验收脚本 tests/amd_m3.py 和 tests/amd_m4.py 会启动私有测试实例，后者会故意终止测试进程。须使用空的临时目录与独立 OCR_ROOT，并设置 PYTHONPATH 指向项目根目录，不能指向生产数据。

## 真实 PDF 质量复验

M7 的交付规则见[服务端 PRD](../docs/SERVER.md)，原始样本见[质量问题清单](../docs/PDF_QUALITY.md)，实现及验证范围见[实施记录](../docs/M7_QUALITY_PLAN.md)。复验时同时检查原页、正文、裁图、页面清单和质量报告。旧对照留在本地 `output/quality1225/`，新成果另存于 `output/m7/`。

解压后从 `document.md` 开始阅读。建议使用支持管道表格、换行及 `\(...\)` 行内数学的阅读器。图片使用相对路径，保留 `images/` 和 `review/` 目录。离线查看疑点时按以下顺序核查。

1. `quality.md` 按物理页列出原因、范围和复核图。空白页保留页位。仅 required 和 check 计入 reviewPages，按页去重。info 和 ok 保留在 pages.json 中。旧任务的新增字段可以为 null。失败发生在整书阶段时 `failedPage` 可能为空。
2. `pages.json` 的 `size` 为渲染宽高，`regions[].box` 为以左上角为原点的像素区间，依次为左、上、右、下，右下边界不含。每个区域记录类型、依据及去向。`visualChecks` 对照原生图框和独立连通域，`background` 记录连续无有效笔画的区域。`printedPage`、`margins`、`sideText` 仅在有相应证据时出现。
3. `table_cell` 表示该格留空且存在浅痕，行列从 1 起算，包含表头。`table_image` 表示整表以图交付。普通图号引用不触发复核。发现图题线索时附完整原页并记录 `figure_source`，已有独立插图也保留原页。`vertical_review` 提醒核对圈点或旁注。`margin_review` 表示页角存在成组短行，请核对馆藏标记和标题的边界。仅有配套裁图不代表该页存在问题。

在运行真实模型的 WSL 环境中，使用新的临时目录和至少两页的 PDF。下面的脚本会在提交第一页检查点后终止自己的 worker，重启 API 和 worker，再中断一次下载并校验重新领取的结果。端口 18961 需空闲。请妥善保管下载的 ZIP。

```bash
export PYTHONPATH="$PWD" HF_HUB_OFFLINE=1
work="$(mktemp -d)"
OCR_ROOT="$work/normal" python tests/amd_m7.py /path/to/book.pdf "$work/normal.zip" --uninterrupted
OCR_ROOT="$work/tasks" python tests/amd_m7.py /path/to/book.pdf "$work/book.zip"
```

两条命令各提交一次原件，按需选择。第一条连续处理，第二条演练中断恢复。`uploadToReady` 从发送原件前计到发现可领取，`uploadToDelivered` 包含下载、校验、确认及检查清理的时间。均包含 worker 冷启动，使用算力机本地 HTTP，不含远程同步文件。确认日志中 `use_cache` 为 true。KV Cache 只复用当前请求的计算，独立任务不会沿用之前的识别结果。

升级前先停止旧进程，备份任务卷并保留原件。在同一版本上重启 API 和 worker。初始化会补齐两个可空字段。页记录采用格式 2，旧版本、页号不符或摘要损坏时重算相关页，缺少原件且需重算时会失败。已发布的旧 ZIP 可继续下载，校验器按旧清单核对，不改写归档。需要回退时停服并恢复对应版本及其任务卷备份，避免新旧进程同时写库。

## 批处理与恢复验收

运行方式仍为一个 API 和一个 worker。worker 独占模型，按需启动最多 3 个 CPU 渲染进程、16 个页任务线程和 2 个打包线程。启动时只重排处于 running 的任务，先校验页检查点再渲染。done 是已提交页数，页码可以乱序完成。打包时重新按物理页码读取并校验。

每次最多接纳 8 本处理中的书。优先选择正在处理的书较少的调用方，同一调用方按排队时间领取。各书轮流预取。默认预取 6 页，按负载在 2～16 页间变化。原始 RGB 页的预留额度默认 192 MiB，范围为 128～384 MiB。每页 PDF 预留 12 MiB，每张独立图片预留 120 MiB。这个额度只限制原始像素，无法代表进程总内存。可用磁盘低于 1 GiB 时暂停派发新页，释放空间后继续。

推理从 2 个区域一批开始，上限 6。按像素量、历史生成长度、生成上限和可用显存选取同批任务。重试单独执行，等待超过 2 秒的请求优先。批次失败时二分重试，单项失败只影响对应书。显存不足时缩小批量、预取和 CPU 并发，连续成功后逐步增加。以上阈值是当前实现的初始参数，尚未用真实书库调优。

领取参考实现见 receipt.receive。传入带认证的 httpx.Client、单个任务 URL、ready 状态字典和本地目标路径。目标目录需支持硬链接。若文件已存在，先重新校验；内容不符时保留原文件并拒绝确认。确认响应丢失可用同一份元数据重试。

在仓库根目录执行下列命令。真机验收使用临时目录，端口 18961 必须空闲。不要将验收脚本接到生产任务库。

```bash
export PYTHONPATH="$PWD" HF_HUB_OFFLINE=1
python -m unittest discover -s tests -p 'test_amd*.py' -v
(
  set -eo pipefail
  cd "$(mktemp -d)"
  export OCR_ROOT="$PWD/tasks"
  python "$PYTHONPATH/tests/amd_m4.py" 2>&1 | tee recovery.log
  python "$PYTHONPATH/tests/amd_pipeline.py" 2>&1 | tee pipeline.log
  python "$PYTHONPATH/tests/amd_metrics.py" recovery.log
)
```

- amd_m4.py 在前 300 页落盘后故意退出，拒绝第二个 worker 加载模型，重启 API 和 worker，检测前 300 页被重算、缺失或损坏的情况，检查中断下载、ZIP 和重复确认。设置 M4_STUB=1 并设置 MODEL=stub 可在无显卡环境检查调度路径。
- amd_pipeline.py 分别跑单本 36 页和三本共 27 页，逐页检查识别出的编号，统计混合尺寸、跨书和阶段重叠。加 --stub 只验证调度，跳过真实识别内容校验。
- amd_pressure.py 先检查不同长宽、输出长度的区域能正确切分，再在真实模型外围注入一次显存异常、慢写、写盘失败和取消。不会实际耗尽共享显存或磁盘。
- amd_metrics.py 解析日志中的 JSON 行。阶段累计秒数会重叠，不能相加作为墙钟耗时。peakGPUBytes 是 PyTorch 分配峰值，peakWorkerRSS 是 Linux 主工作进程峰值。waitByQueueState 按调度时的队列状态归类，含启动与调度开销，不能等同于硬件空闲计数器。
