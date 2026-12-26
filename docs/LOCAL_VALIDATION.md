# PaddleOCR-VL 1.8 本地验收记录

> 本文属于[传统逐页网关](GATEWAY.md)。家庭算力机整书服务请看 [AMD 运维手册](AMD_OPERATIONS.md) 和 [正式验收](M8_ACCEPTANCE.md)。

> 此记录保留当时的双版本测试结论。现行代码仅运行 1.8，本地联调脚本只比较 full、shadow 和 hybrid。后续实机结果见[单卡验收](GPU_VALIDATION.md)。

2026-12-12 · 部署端基准 `7f0feff` · 扫描端基准 `b504c85`

**结论**　两个仓库已支持 1.8 候选配置和隔离重扫。Windows 本地合成样本通过双向 HTTP 兼容验证。未租用 GPU，未运行 Docker 或真实模型。继续以 1.6 和全量识别为默认值。

## 合成书对照

部署端 [compare_local.py](../tests/compare_local.py) 启动回环地址上的真实 FastAPI、Uvicorn 和 spawn 子进程。推理由 [local_gateway.py](../tests/local_gateway.py) 按合成页上的灰度标识返回预设内容。客户端执行 PyMuPDF 预检、渲染、上传、RGB 裁图、ZIP 合并、SQLite 写入和恢复。每轮使用新库与新输出。预热请求单独执行。

每组两本合成书，共 15 页，包含原生英文正文、空白页、重复公式页、中英文图文页和栅格页。下表取最后一次完整运行 `output/acceptance`。每组独立三轮，时间为秒，各列单独取中位数。首扫包含预检。上传量为客户端统计的成功请求体字节数，未含 HTTP 头、预热和下载。

| 网关与客户端模式 | 送网关页数 | 上传字节 | 预检 | 首扫 | 首扫范围 | 恢复 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 旧网关，新客户端 full | 15 | 305,347 | 1.699 | 3.648 | 3.618–4.932 | 0.059 |
| 新网关 full | 15 | 305,347 | 2.267 | 4.202 | 3.902–7.247 | 0.073 |
| 新网关 shadow | 15 | 305,347 | 1.726 | 3.756 | 3.495–3.892 | 0.087 |
| 新网关 hybrid | 6 | 120,078 | 1.421 | 3.527 | 2.340–3.568 | 0.051 |

- 180 个页位全部通过预期文本、文件覆盖、合并和图片检查，整书 Markdown 摘要一致。再次扫描全部跳过，未发起额外推理请求。另用旧客户端的原始入口、分块和合并模块请求新网关，6 页样书的最终 Markdown 与新客户端一致。
- 混合模式每轮本地处理 6 页，复用 3 页，仍保留全部 15 个页位。提交页数下降 60%，上传量下降 60.7%。样本刻意含有重复页，不能据此推算真实图书库的节省比例。
- 首扫中位数相比旧网关约为 1.03 倍吞吐，波动范围重叠，新网关全量模式中位数更慢。不能推断 4090 的性能或单位成本。没有达到 100 倍提速。
- 生产 Python 物理行数合计从 9,267 到 9,265，其中网关 1,242 行，扫描端 8,023 行。排除测试、压测脚本和离线验证工具，含注释与空行。部署 Shell 脚本从 179 到 191 行，另加 Compose、Dockerfile 与 vLLM 配置。保留了兼容、预检、报告、多节点调度和恢复逻辑。未达到 4,633 行目标。

## 修复与测试对应

基准版本原有网关 9 项、扫描端 7 项测试。补齐网关测试依赖后原有测试通过。本轮网关 17 项、扫描端 21 项通过。Hypothesis 在单个测试方法内生成多组输入。扫描端恢复状态机额外连续执行 8 轮通过。

| 历史来源或新增风险 | 触发条件与不变量 | 验证位置 |
| --- | --- | --- |
| 部署端 `44c8624` 图片改写 | 普通链接与正文不得变化。名称重叠时只改写一次，缺失的源引用不得被生成路径掩盖 | 扫描端 `test_image_rewrite_only_targets` |
| 部署端 `44c8624` 追踪关联 | 传输重试保留 logId，排队、执行和质量重试日志可关联页与进程，质量日志不含识别正文 | `test_quotas_and_log_id_survive_retries`、[test_trace.py](../tests/test_trace.py) |
| 部署端 `b12a20f` 并发与故障 | 取消等待、队列超时、运行中取消不超卖工作槽，真实子进程崩溃后撤销就绪状态 | [test_trace.py](../tests/test_trace.py)、[test_gateway.py](../tests/test_gateway.py) |
| 部署端 `7f0feff` 批量接口 | 缺页、额外页、声明数量错误不计入成功吞吐，参数范围、输入限制与质量重试预算有效 | [test_properties.py](../tests/test_properties.py) |
| 扫描端 `bd5bfd1` 与 `b504c85` | 预览与正式任务隔离，损坏 ZIP 重算，成品损坏时从有效 ZIP 重建，切模型不混用缓存 | 扫描端 `ResumeMachine`、`test_publication_interruption_then_resume`、`test_version_and_page_validation` |
| 扫描端预上传与发布 | 分辨率一致，失效标记不可复用，四边形取外接框。注入合并、目录替换、源文件变化、数据库完成写入故障时恢复既有成品 | 扫描端 `tests/test_integrity.py` |
| 本轮回归 | 负温度一度未被拒绝，恢复字段约束。Windows 替换新目录时出现短暂拒绝访问，增加有限重试 | `test_sampling_ranges`、`test_transient_windows_lock_is_bounded` |
| 精简行为验证 | 与扫描基准提交对比 1,000 份生成的评分报告，以及 27 组发现失败、跳过和扫描中的状态与事件序列 | 扫描端 `tools/compare_baseline.py` |

本地历史比对发现部署端 119 个、扫描端 77 个被删或改写的测试定义。它们包括已经删除的客户端、租约、systemd、旧任务存储等用例。两个仓库的 GitHub Issue 查询没有返回额外问题。上表按仍有效的行为归类，尚无逐项重放全部历史缺陷的证据。旧网关没有响应身份字段，不能保证发现运行中切换到另一台旧服务。跨进程抢占、断电时跨文件与数据库的整体原子性、真实 SSH 传输和远程清理仍未验证。当前按同一书目同时只有一个写入者运行。

## 复现方法

两个仓库并排放置，保留上述基准提交。以下 PowerShell 命令从部署仓库执行，基准输出目录必须是新目录。

```powershell
$env:PYTHONUTF8 = "1"
uv venv --allow-existing --python 3.12
uv pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m unittest discover -s tests -v
Push-Location ..\paddleocr-vl-scan
uv sync --locked
uv run python -m unittest discover -s tests -v
uv run python tools/compare_baseline.py
Pop-Location
.venv\Scripts\python.exe tests/compare_local.py --out output/recheck
```

运行时的 PDF、SQLite、图片、报告与日志保存在本地忽略目录。每组的 `summary.json` 含每轮数据。用 [部署指南](DEPLOYMENT.md) 启动实际服务后，在扫描仓库执行 `tools/bench_books.py` 的真实样书模式。自动合格页仅作初筛，人工校对后才能汇报真实质量和单位成本。

## 发布前尚缺的证据

1. Linux NVIDIA 容器启动、显存和真实模型响应。对比 1.6 全量与 1.8 全量，保留镜像、计费和错误记录。
2. 真实中英文图书的 CER、WER、公式上下标、表格、代码与图注检查。合成数据不衡量识别质量。
3. 按实际样本分布核验 shadow 的误判后才启用 hybrid。当前未接入额外轻量模型。校验单卡成本后再决定默认切换。
4. 在独立目录进行试扫、旧环境回退、真实节点失联恢复与长时间运行。未经验证不对正式图书库批量覆盖。
