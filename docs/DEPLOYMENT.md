# 部署、迁移与验证

运行目标是 Linux 和 NVIDIA GPU。开发测试可在无 GPU 的 Python 3.10+ 环境运行。显存配比、Paddle/FastDeploy 版本及真实吞吐需在目标设备验证；仓库当前提供依赖解析起点、锁定导出工具及验收入口。

## 1. 文件与环境准备

完整复制 `deploy/`，所有 Python 模块必须与入口脚本同目录：

```bash
BASE=/opt/ocr
mkdir -p "$BASE/scripts" "$BASE/config"
cp -a deploy/. "$BASE/scripts/"
cp deploy/fastdeploy_config.yml "$BASE/config/"
sudo install -D -m 0644 deploy/ocr.env.example /etc/ocr/default.env
```

编辑 `/etc/ocr/default.env`，至少确认 `BASE`、`OCR_RUNNER`、端口及两个 Python 路径。配置采用字面 `KEY=value`，不执行 shell，不展开 `${BASE}`；前台运行时进程环境优先于文件。systemd 启动管理探针使用实例文件配置，避免调用方 shell 的端口覆盖与服务本身不一致。

默认派生路径为 `BASE/envs/fd_server/bin/python`、`BASE/envs/ocr_client/bin/python`、`BASE/scripts` 和 `BASE/config/fastdeploy_config.yml`。镜像源、缓存和线程配置仅作用于部署进程，安装脚本不修改用户全局配置。

## 2. 依赖解析与真实 GPU 锁定

`requirements-fd.in` 和 `requirements-client.in` 是解析起点，不是已验证的版本清单。首次环境建立建议使用隔离的 Conda/venv，按目标 CUDA 和官方兼容矩阵选择 Paddle GPU wheel，再解析其余依赖。已有可用部署环境可直接进入下面的验证导出步骤。

先在解析完成的环境启动 FastDeploy，准备一张清晰、非空白的单页图片；`smoke_inference.py` 会执行真实版面分析和 VLM 推理，并检查非空 Markdown。两种环境各自导出锁：

```bash
FD=/opt/ocr/envs/fd_server/bin/python
CL=/opt/ocr/envs/ocr_client/bin/python

"$FD" /opt/ocr/scripts/dependency_lock.py export --kind fd \
  --output /opt/ocr/scripts/requirements-fd.lock.txt \
  --model-revision YOUR_IMMUTABLE_MODEL_REVISION \
  --smoke-command-json '["/opt/ocr/envs/fd_server/bin/python","/opt/ocr/scripts/smoke_inference.py","--image","/data/validation.png"]'

"$CL" /opt/ocr/scripts/dependency_lock.py export --kind client \
  --output /opt/ocr/scripts/requirements-client.lock.txt \
  --model-revision YOUR_IMMUTABLE_MODEL_REVISION \
  --smoke-command-json '["/opt/ocr/envs/ocr_client/bin/python","/opt/ocr/scripts/smoke_inference.py","--image","/data/validation.png"]'
```

导出前会执行 `pip check`、关键模块导入、CUDA 设备检查和推理命令。成功后保存 `pip freeze --all`、锁文件 SHA-256，以及 Python、GPU、驱动、CUDA、模型和包版本元数据。模型 revision 由操作者提供，应使用不可变版本或权重摘要。该记录说明执行过给定命令，仍需确保所选样本和命令具有真实验收意义。

重新部署时将锁文件与相应 `.metadata.json` 一起分发，在实例配置中填写 `FD_SMOKE_COMMAND_JSON` 和 `CL_SMOKE_COMMAND_JSON`：

```bash
OCR_CONTROL_PYTHON=/path/to/matching/python \
  bash /opt/ocr/scripts/01_install.sh /etc/ocr/default.env
```

新建 venv 时，控制 Python 的补丁版本须与导出清单一致；已有 venv 或 Conda 环境则核对该环境自己的 Python 版本与 `sys.prefix`。安装器检查清单及元数据、创建所需部署 venv、安装依赖并重新验证。推理命令的首项必须使用该环境准确的 Python 入口路径。GPU wheel 的 index 由部署环境的 `PIP_INDEX_URL` / `PIP_EXTRA_INDEX_URL` 提供。

当前安装流程要求后端已经运行以执行两个实际推理命令；全新服务器需先按已验证环境镜像或隔离解析流程准备 FastDeploy。锁清单不自动部署系统驱动、CUDA 或模型权重，也不覆盖跨显卡兼容验证。

## 3. systemd 实例管理

```bash
sudo install -D -m 0644 deploy/systemd/ocr-fastdeploy@.service /etc/systemd/system/ocr-fastdeploy@.service
sudo install -D -m 0644 deploy/systemd/ocr-gateway@.service /etc/systemd/system/ocr-gateway@.service
sudo systemctl daemon-reload
sudo bash /opt/ocr/scripts/start_services.sh default
sudo journalctl -u ocr-fastdeploy@default -u ocr-gateway@default -f
sudo bash /opt/ocr/scripts/stop_services.sh default
```

两个服务有各自的 cgroup，网关 Worker 随网关组关闭。批处理客户端独立运行。启动器依次等待 FastDeploy `/health` 和网关 `/ready`；失败时仅停止本轮新启动的服务，不停止原有活跃实例。端口冲突只报告，不清理占用者。

网关使用 `Restart=always`，进程池损坏时撤销就绪并触发实例退出，随后由 systemd 重启。手动 `systemctl stop` 不会触发自动重启。uvicorn 的 HTTP 排空默认 10 秒，随后池排空宽限为 120 秒，单元停止超时为 150 秒。网关单元使用 `KillMode=mixed`：首先只通知主进程，超时后终止整个进程组，给 Worker 留出完成任务的机会。调整排空期限时需同步增加单元停止超时。

服务默认以 systemd 默认身份运行。可通过 `systemctl edit` 为两个单元设置部署用户，保证该用户拥有模型缓存、临时目录和运行目录所需权限。

多实例使用不同 `/etc/ocr/INSTANCE.env`、端口、BASE/cache 及模型显存预算。同卡增加实例并不自动获得显存隔离。

## 4. 无 systemd 的容器或前台运行

每个命令由独立终端或容器管理器管理：

```bash
python3 /opt/ocr/scripts/run_service.py --env-file /etc/ocr/default.env run fastdeploy
python3 /opt/ocr/scripts/run_service.py --env-file /etc/ocr/default.env run gateway
```

前台入口使用 exec 接管进程，不创建脱管后台任务。网关先等待后端就绪。容器管理器应负责重启及超时终止整个进程组。

## 5. 资源配置

| 配置 | 默认值 | 作用 |
| --- | --- | --- |
| `OCR_WORKERS` | 6 | 版面分析 GPU 进程数 |
| `VL_REC_MAX_CONCURRENCY` | 64 | 每个 Worker 的块识别并发上限 |
| `OCR_MAX_QUEUED_REQUESTS` | 2 × Worker 数 | 等待执行的请求上限 |
| `OCR_QUEUE_TIMEOUT_SEC` | 30 | 请求排队期限 |
| `OCR_STARTUP_TIMEOUT_SEC` | 300 | 全部 Worker 主动初始化确认期限 |
| `OCR_MAX_REQUEST_BYTES` | 67108864 | HTTP 请求体及解析输入的总字节限制 |
| `OCR_MAX_FILES` | 16 | 单请求文件数 |
| `OCR_MAX_PAGES` | 20 | 单请求页面总数 |
| `OCR_MAX_IMAGE_PIXELS` | 40000000 | 单帧图片像素上限 |
| `OCR_DOWNLOAD_TIMEOUT_SEC` | 30 | 输入 URL 下载期限 |
| `OCR_RETRY_BUDGET_PER_PAGE` | 2 | 每页两类质量兜底共享的额外识别次数 |
| `OCR_HTTP_SHUTDOWN_GRACE_SEC` | 10 | uvicorn HTTP 排空期限 |
| `OCR_SHUTDOWN_GRACE_SEC` | 120 | Worker 池关闭时排空期限 |

显式示例配置中的队列上限为 12；改变 Worker 数后按负载调整，或移除该覆盖以使用动态默认值。64 MiB HTTP 限制包含 Base64 编码开销；本地路径和 URL 另行按实际输入字节、页面及像素预检。大 PDF 在客户端分片，避免长文档占满单个 Worker。

48GB 默认 FastDeploy 显存比例为 0.45，Worker 数为 6；24GB 设备可从 2 个 Worker、块并发 32 和较小 FastDeploy 序列上限开始测量。配置是调优起点，不构成显存峰值保证。

## 6. 批处理恢复与旧库迁移

```bash
/opt/ocr/envs/ocr_client/bin/python /opt/ocr/scripts/batch_runner.py \
  --input-dir /data/input --output-dir /data/output \
  --chunk-pages 10 --concurrency 8 --save-images --save-json \
  --model-version YOUR_IMMUTABLE_MODEL_REVISION
```

- 输入根、文件相对路径和内容摘要区分文档；分片、识别与输出配置区分运行版本。
- 源文件在本轮处理期间应保持稳定。每轮扫描计算完整 SHA-256，分片处理前后以大小与修改时间核对稳定快照；检测到变化时停止发布该文档。
- 同一输出目录使用 OS 文件锁，第二个写入实例会退出并报告持锁信息。
- 临时 PDF 路径需对网关可见；此客户端默认面向同机或共享文件系统。
- 短页响应、业务错误或损坏图片不记为完成。忙碌和暂时性错误有限退避重试；永久输入错误记录为失败。
- `--max-retries` 表示任务最大尝试次数，默认 3；普通恢复保留已消耗次数。
- 已完成分片也核验文件与摘要；不完整分片可重新处理。最终文档独立核验和收尾。

```bash
python deploy/batch_runner.py --output-dir /data/output --finalize-only
```

无输入目录时核验数据库内存储的运行版本。`--no-merge-md` 可关闭最终合并，保留各分片产物。运行与输出目录对应关系见 README；图片名包含分片及页号，避免不同页互相覆盖。

旧库先备份为带时间戳的 `.bak`，旧任务归档并标为 `legacy_unverified`；原输出保留，新任务默认重新识别。迁移后的新版库不供旧脚本继续写入。

发布协议采用同文件系统临时目录、校验清单、发布及数据库提交。已有损坏目录先隔离到同级 `.previous/` 后发布新结果，崩溃窗口由恢复核验处理。历史版本、隔离目录及异常中断临时目录当前保留供诊断，应在停写并核对清单后按运维保留策略清理。

## 7. 验收与压测

开发验证：

```bash
python -m pip install fastapi httpx aiohttp pypdf Pillow numpy
python -m unittest discover -s tests -v
```

测试覆盖版本身份、命名冲突、少页响应、图片与校验和、合并中断、单实例锁、真实 spawn CPU Worker、初始化失败和 Worker 退出、排队超时及断开、HTTP 状态和服务归属。测试中的识别结果和后端为假实现。

目标 GPU 验收至少包括：新环境真实推理、全部 Worker 初始化、真实 PDF 页数、逐页质量、压力下显存峰值、停止实例不影响客户端、强制终止后恢复和进程组清理。

```bash
python deploy/bench_test.py --input-dir /data/representative-samples \
  --batch-size 2 --concurrency 8 --upload --sample-gpu --report benchmark.json
```

样本包括扫描文本、表格、图片、空白和长文档分片。输出按完整成功响应的实际页数计算吞吐，同时记录 P50/P95、失败率、质量重试次数和本机显存采样峰值；远程服务显存需在服务节点采样。不要直接将重复单一演示图的吞吐外推为整批文档工期。
