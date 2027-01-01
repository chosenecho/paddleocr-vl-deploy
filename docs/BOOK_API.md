# 文档识别 API · book-v1

任意能发送 HTTP 请求并保存二进制文件的程序都可以使用。服务端负责拆页、GPU 调度、OCR、恢复、合并、质量检查和打包。调用方只需保存提交记录、跟踪任务并接收 ZIP。无需安装模型、显卡驱动或扫描工作台。

## 连接

正式部署只监听算力机的 `127.0.0.1:18960`。在已配好 SSH 的电脑上运行 `pc tunnel 18960`，异地用 `pc --away tunnel 18960`。也可以直接用 OpenSSH，保持转发窗口开启。

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18960:127.0.0.1:18960 pc-gpu
```

本机基址为 `http://127.0.0.1:18960`。在同一 WSL 内调用无需隧道。线上契约见 [OpenAPI JSON](http://127.0.0.1:18960/openapi.json)，[交互文档](http://127.0.0.1:18960/docs) 的静态资源可能需要联网。上面两个链接都要求本地能访问服务。接口无额外路径前缀。

请求头使用 `Authorization: Bearer <token>`。除健康检查、策略和文档外均需授权。每个独立应用建议分配独立 owner。服务端将完整 Authorization 值的 SHA-256 映射到 owner，授权文件和轮换见 [运维手册](AMD_OPERATIONS.md)。同一 owner 的所有程序共享任务和领取权。仅 home 可控制整机的 OCR。令牌通过密钥管理工具注入，不要写入源码或浏览器前端。SSH 仅保护传输，不能替代 API 授权。

## 从一份原件到一个 ZIP

下面是 HTTP 报文示意，尖括号代表占位值。先调用 `GET /capabilities` 并确认 `protocol` 为 `book-v1`。适配协议时忽略未知的新增字段。不要以部署版本号、显卡名称或 Worker 空闲状态判断协议兼容性。

**1. 提交。** 上传前保存稳定的提交键和原件摘要。一次请求一份原件，直接发送二进制字节，不使用 multipart、JSON 或 Base64。Content-Type 仅接受 `application/pdf`、`image/jpeg` 或 `image/png`，不追加参数。PDF 必须可读、无密码且至少一页。图片限单帧、最多四千万像素。

```http
POST /tasks HTTP/1.1
Host: 127.0.0.1:18960
Authorization: Bearer <token>
Idempotency-Key: <one-stable-UUID>
Content-Type: application/pdf
Content-Length: <byte-count>

<raw PDF bytes>
```

成功返回 HTTP 202 和 `{"id":"<task-id>"}`。持久保存 ID 后调用方可离线。提交键长度 1～128 个字符，推荐 ASCII UUID。同一 owner 下记录存在期间，同键同内容重发返回同一 ID，不同内容返回 409。丢失响应可先从任务列表按 submission 和 digest 找回。主动重复扫描需新键。上传没有分块续传。

**2. 查询。** 每隔几秒请求 `GET /tasks/{id}`。网络失败时退避重连。任务可能因资源让出或服务重启从 running 回到 queued，服务端复用有效检查点。收到 ready 后再下载。

```json
{
  "id": "<task-id>", "state": "ready", "done": 56, "pages": 56,
  "size": 1234567, "checksum": "<sha256-hex>", "expires": 1800000000,
  "error": null, "failedPage": null, "reviewPages": 6
}
```

|state|调用方行为|
|---|---|
|queued / running|等待。done 为保存页数，pages 为原件总页数。即使两者相等仍可能正在合并|
|ready|结果可领取。size 为 ZIP 字节数，checksum 为整个 ZIP 的 SHA-256，expires 为 Unix 秒。reviewPages 大于零仍是成功|
|failed|检查 error 和可空的 failedPage（从 1 开始），排除原因后在期限内重试|
|delivered|已确认，使用本地副本，服务端不再提供新下载|
|cancelled / expired|停止轮询。确需再处理时使用新键提交原件|

**检查需要复核的页面。** `ready` 表示结果包通过完整性校验。新版 `pages.json` 每页包含 `reviewLevel`、`reviewReasons` 和完整的 `issues`。应用应按 `reviewLevel` 筛选。旧包没有分级字段，仍按原报告读取。

|级别|含义|计入 reviewPages|
|---|---|---|
|required|优先处理，正文可能缺失、明显偏短、重复或整页只有图片|是|
|check|建议核对，例如图文边界、表格结构或单元格|是|
|info|自动处理记录，例如已独立提取的旁注、已拼接的文字、短文本或零散扫描噪点|否|
|ok|未触发提示|否|

每页只计一次，优先级从上到下。质量报告按等级排列。完整处理记录仍在索引中，不要将所有非空 `issues` 都列为待办。PDF 文字层或识别文本出现图题线索时，通过 `figureSource` 和正文链接保留一份完整渲染原页，即使该页已经提取过插图。未导出独立图片时，正文中的图号引用也会保留原页。图号可能指向其他页，这个标记仅供回看，不触发复核。

正文绕排的插图随当前正文块或栏结束后输出，保持插图之间的相对顺序。独立成块的插图仍在原位置输出。

正文和旁注共用一轮补救。截断或文字覆盖明显不足时，优先沿留白分两块各读一次。无法切分、识别为空或重复时，调整输入整块重读一次。两种方式互斥。文字层只用于位置和长度判断，不用它直接替换正文。多页任务若局部仍无法转写，会保留成功片段及原图链接，标注 `text_incomplete` 或 `coverage_short`。单页无法完成识别、运行时错误、存储错误和交付校验错误仍可使任务失败。

**3. 下载并确认。** `GET /tasks/{id}/result` 返回 HTTP 200 和 `application/zip`。流式写临时文件，校验大小、SHA-256 和 ZIP 完整性，核对页序及图像引用，再持久化到最终位置。下载中断可在到期前整包重领，不支持 Range 续传。任何校验失败都不要确认。

```http
POST /tasks/<task-id>/ack?checksum=<sha256-hex> HTTP/1.1
Host: 127.0.0.1:18960
Authorization: Bearer <token>
Content-Length: 0
```

确认成功返回 `{"ok":true}`。**确认会触发服务端清理**。丢失确认响应时，先检查本地副本，再用相同摘要重发。已交付、已取消、已过期的终态记录约 24 小时后清除，因此幂等与查询均有时限。

## 接口索引

|方法和路径|用途和响应|
|---|---|
|GET /health|API 和数据库可访问时返回 api=ok。不会加载模型|
|GET /tasks/policy|文件上限 maxBytes，上传空闲、失败重试、未领取成果的保留小时数 uploadIdleHours、failedHours、resultHours。当前正式值 512 MiB、1、24、168，开发环境可不同|
|GET /capabilities|策略、协议、模型名、版本、backend、inputTypes 和 resultType|
|GET /status|调用者排队数 queued、全局 paused、worker、heartbeat、modelLoaded、lastProbe|
|GET /tasks|按更新时间倒序返回当前 owner 的任务摘要数组。含 id、state、done、pages、submission、原件 SHA-256 digest、Unix 秒 updated。无分页|
|POST /tasks|上传原件。返回 202 和任务 ID|
|GET /tasks/{id}|任务详情，见上方示例|
|GET /tasks/{id}/result|领取 ZIP，下载动作本身不会清理成果|
|POST /tasks/{id}/ack?checksum=…|确认已保存。摘要是 ZIP 摘要，不是原件摘要|
|DELETE /tasks/{id}|取消并清理未领取成果。针对已结束记录重复调用不会恢复数据|
|POST /tasks/{id}/retry|仅失败且在期限内的任务重试，沿用原 ID|
|POST /control/pause 或 /control/resume|管理员操作，对所有 OCR 任务生效。返回运行状态。暂停时需等待当前页安全退出|

取消、重试和确认成功均返回 HTTP 200 和 ok=true。错误通常是 JSON 的 detail 字段，参数校验时可能为数组。401 检查授权，403 需要管理员，404 检查任务归属与保留期限，409 检查键冲突、任务状态或摘要，413 文件过大，415 媒体类型错误，422 参数或原件无效，507 服务端空间不足。遇到网络故障或 5xx 时先查状态，避免重复提交。

## 成果格式

新 ZIP 根目录包含 manifest.json、document.md、pages.json、quality.md。详见 [Book Artifact v1](BOOK_ARTIFACT.md)。HTTP 协议仍为 book-v1。manifest.json 的 format 为 book，version 为 1.0，source.sha256 对应上传字节。请先升级客户端再升级服务端，旧客户端会拒绝新增文件。新版客户端仍可读取没有 manifest.json 的历史结果。

正文以 `<!-- page 1 -->` 等物理页标记分隔，页码从 1 连续递增。pages.json 是对应页数组。images/ 放正文素材，review/ 放核对原图，按需出现。保留相对路径。解压时拒绝绝对路径、目录穿越和重复条目。工作台提供的分页文件和 JSONL 属于本地衍生结果，不属于服务端 ZIP 契约。

## AMD 运行状态

worker 为 idle 时可直接提交，等待 GPU 为 waiting_gpu，游戏保护为 game，状态信号失联为 guard_offline，人工暂停为 paused，加载为 loading，处理为 running，等待下一任务为 warm，准备让出为 draining。遇到 offline 或 error 检查服务日志。heartbeat 是管理进程心跳，不能证明当前页在推进。

modelLoaded 表示管理进程最近报告模型已驻留。lastProbe 为本版本最近一次加载结果，尚无记录时为 null。checkedAt 采用 Unix 秒。device 包含真机名称、硬件架构（驱动未提供时可空）、HIP、Torch、设备号、精度、注意力实现、KV Cache 开关，以及预热后的显存快照。历史信息不会因为卸载就变成实时显存数据。加载失败时 device 为空，error 为 rocm_unavailable、model_files_missing、runtime_dependency_missing、out_of_memory 或 model_load_failed。下次成功预热会更新记录。

正式验证范围为 RX 7800 XT 单卡、Windows 11、WSL2 Ubuntu 24.04 和本机 ROCm PyTorch，未验证其他 AMD 型号或多卡。PyTorch 在 ROCm 下也用 cuda:0 命名。本服务要求 HIP 可用，通过 BF16 运算、模型权重驻留和实际生成预热后才开始领取任务。不自动退回 CPU。详见 [验收记录](M8_ACCEPTANCE.md)。

存在贯穿页面的中央留白、两侧都有多行内容且没有图表或旁注跨越分界时，横排页面按左栏再右栏输出。每张插图和表格仅在所属栏内参与切分。可选的 `columnSplit` 是分栏处的横向像素坐标，页码和区域坐标仍基于原始物理页。跨栏和分界不清的页面继续按整页处理。

图文分界会结合大块连通笔画、图题位置和正文栏的留白，把零散图块合并为完整插图。没有文字层图题时，需要相邻图题或 PDF 图块，以及独立居中的短行作为边界证据。候选范围内有宽正文行或会切断图块时放弃合并。未覆盖的图形继续触发 `layout_review`，并保留原页。

### 小图和表格

- 常规布局未提取图片或表格时，保留基于图题和留白的稀疏插图检测（`sparse_caption`）。
- 仅识别边框完整、最多 25 格的简单表格，每个非空格只读一次。超出预算或结构不可靠时保留原图并记录 `table_image`。
- `low_text` 只说明文字较少。失败或覆盖不足的区域保留坐标、原图和风险标记。系统不会根据特定学科的表达式重写公式。
