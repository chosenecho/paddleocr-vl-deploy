# PaddleOCR-VL 高并发部署

面向单机 GPU 的 PaddleOCR-VL 网关与可恢复批处理工具。多个常驻进程执行版面分析，集中调用 FastDeploy VLM；批处理客户端负责 PDF 分片、SQLite 进度、完整性校验和最终文档发布。

默认配置以 48GB 显存设备为调优起点，吞吐、显存峰值和兼容版本需要在实际 GPU 上验证。

## 处理链路

```text
batch_runner / HTTP client
    → FastAPI：请求体限制、就绪检查、有界等待队列
    → spawn GPU Worker：输入预检、版面分析、逐页质量与有限重试
    → FastDeploy：集中 VLM 推理
    → 分片校验、图片与质量记录、原子发布、可恢复文档合并
```

## 提供什么

- `/layout-parsing` 支持本地路径、HTTP(S) URL、Base64 及常用 PaddleX 参数。
- 限制请求字节数、文件数、页数、图片像素和等待队列；忙碌时返回 503 和 `Retry-After`。
- 所有 Worker 主动报告初始化结果，进程池损坏时撤销就绪并退出实例，交给进程管理器重启。
- 页面重复和低字数兜底共享额外推理预算；兜底失败保留原有效候选，记录全部尝试。
- 输入 SHA-256、识别配置和分片策略参与任务身份，防止修改输入或参数后静默复用旧结果。
- 核验预期页数、实际页数及产物校验和后提交完成状态；图片、质量标记和重试记录随结果落盘。
- 分片完成后可重复生成最终文档；重跑也会修复缺失或损坏的产物。
- systemd 模板实例独立管理 FastDeploy 和网关进程组，批处理客户端独立运行。

## 目录

```text
deploy/
  server_pool.py          HTTP 参数和识别编排
  worker_pool.py          有界准入、池健康、关闭
  input_files.py          有限下载及文件/页面预检
  quality.py              质量判定、候选选择和重试预算
  batch_runner.py         扫描、并发请求及恢复编排
  task_store.py           任务身份、SQLite 状态和输出锁
  artifacts.py            页面/图片/清单和结果发布
  run_service.py          部署配置、前台运行及 systemd 管理
  systemd/                两个模板服务单元
  dependency_lock.py      GPU 验证后导出及复验依赖锁
  smoke_inference.py      接现有 FastDeploy 执行真实样本推理
  requirements-*.in       目标环境解析的依赖起点
  ocr.env.example         实例配置示例
  bench_test.py           实际页数、尾延迟、失败率和显存采样
```

## 开发验证

Python 3.10+。在开发环境安装 HTTP、文档和图像依赖后运行测试，不需要 GPU：

```bash
python -m pip install fastapi httpx aiohttp pypdf Pillow numpy
python -m unittest discover -s tests -v
```

部分纯逻辑测试可独立运行；HTTP 测试在缺少相关依赖时显式跳过。真实 GPU、FastDeploy 和 Linux 服务验收需在目标机器执行。

## 部署入口

运行目标为 Linux、NVIDIA GPU 和经过验证的 Paddle/FastDeploy 环境。请完整复制运行目录，新模块须与入口脚本一同部署：

```bash
BASE=/opt/ocr
mkdir -p "$BASE/scripts" "$BASE/config"
cp -a deploy/. "$BASE/scripts/"
cp deploy/fastdeploy_config.yml "$BASE/config/"
```

仓库提供依赖起点与导出工具。完整的 `requirements-*.lock.txt` 及元数据需在实际 GPU 环境完成依赖检查和样本推理后生成，当前仓库不附带未经验证的锁定组合。环境准备、锁定导出和安装步骤见[部署指南](docs/DEPLOYMENT.md)。

已有环境时，可在两个终端或容器进程中前台运行：

```bash
python3 /opt/ocr/scripts/run_service.py --env-file /etc/ocr/default.env run fastdeploy
python3 /opt/ocr/scripts/run_service.py --env-file /etc/ocr/default.env run gateway
```

长期运行采用模板服务，先按[配置示例](deploy/ocr.env.example)创建 `/etc/ocr/default.env` 并安装两个单元：

```bash
sudo install -D -m 0644 deploy/systemd/ocr-fastdeploy@.service /etc/systemd/system/ocr-fastdeploy@.service
sudo install -D -m 0644 deploy/systemd/ocr-gateway@.service /etc/systemd/system/ocr-gateway@.service
sudo systemctl daemon-reload
sudo bash /opt/ocr/scripts/start_services.sh default
curl -f http://127.0.0.1:8080/ready
sudo bash /opt/ocr/scripts/stop_services.sh default
```

## 批处理

下面的输入路径和临时分片路径需要对网关可见，适合客户端和网关同机运行：

```bash
/opt/ocr/envs/ocr_client/bin/python /opt/ocr/scripts/batch_runner.py \
  --input-dir /data/documents --output-dir /data/ocr-output \
  --server-url http://127.0.0.1:8080 --concurrency 8 --chunk-pages 10 \
  --save-images --save-json --model-version YOUR_IMMUTABLE_MODEL_REVISION
```

用相同参数重跑即可检查与恢复。仅修复最终产物、不发送识别请求：

```bash
python deploy/batch_runner.py --output-dir /data/ocr-output --finalize-only
```

结果位于 `output/runs/<run_id>/documents/<document_id>/`；`documents.json` 记录原相对路径映射。Markdown、逐页记录、图片和校验清单放在同一文档目录。旧进度库先备份并标为未验证，新版默认重算；旧文件保留。

崩溃窗口内允许同一分片重新推理，产物按任务身份幂等发布。调整模型时请同步更新 `--model-version`。

## 接口与测量

```bash
curl -f http://127.0.0.1:8080/live
curl -f http://127.0.0.1:8080/status
curl -X POST http://127.0.0.1:8080/layout-parsing \
  -H 'Content-Type: application/json' \
  -d '{"file":"/data/sample.png","returnPrunedResult":false}'

python deploy/bench_test.py --input-dir /data/benchmark \
  --batch-size 2 --upload --report benchmark.json
```

压测按成功且完整的实际返回页数计吞吐，输出 P50/P95、失败率、重试次数；`--sample-gpu` 仅采样运行压测的本机 GPU。样本总页数必须满足网关限制。

- [接口参考](docs/API.md)
- [部署、迁移及验收](docs/DEPLOYMENT.md)
- [修改方案与实施阶段](docs/MODIFICATION_PLAN.md)
- [配套多节点客户端 paddleocr-vl-scan](https://github.com/chosenecho/paddleocr-vl-scan)：独立仓库，本项目改动未同步修改其源码。

## License

[MIT](LICENSE)
