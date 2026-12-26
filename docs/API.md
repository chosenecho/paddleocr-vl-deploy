# 传统网关 API 参考文档

家庭算力机上的 AMD 整书服务使用 [book-v1 契约](BOOK_API.md)，入口为 `POST /tasks`。本页仅描述原网关。

网关仅支持 PaddleOCR-VL 1.8。客户端检查 `GET /health`、`GET /ready` 及成功响应 `result` 中的 `modelIdentity`，拒绝身份缺失、混合节点或扫描中途身份变化。网关就绪检查会核对 vLLM 公布的模型名。

网关由 [`deploy/server_pool.py`](../deploy/server_pool.py) 提供，默认监听 `0.0.0.0:8080`。

## 1. 健康检查

- `GET /health`（别名 `/ready`）：检查 vLLM `/health`、`/v1/models` 与本地 `WorkerPool` 是否均就绪，未就绪返回 `HTTP 503`。
- `GET /live`：返回主进程存活状态。
- `GET /status`：返回池状态（`ready`、`queued`、`running`、`worker_pids`）。

## 2. `POST /layout-parsing`

对单个或批量 PDF / 图片执行版面解析与 OCR。`file` 与 `files` 必须恰好提供一项。

- 参数校验错误返回 `422`；输入格式/解析错误返回 `400`。
- 请求体、文件数、页数或像素超限返回 `413`。
- 队列满、排队超时或 Worker 池未就绪返回 `503`（带 `Retry-After: 3`）。

### 请求参数

| 字段 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `file` / `files` | `string` / `string[]` | — | 服务器本地路径、`http(s)://` URL 或 Base64（支持 `data:...;base64,`），二选一 |
| `fileType` | `int \| null` | `null` | `0`=PDF，`1`=图片；省略时按魔数自动识别 |
| `prettifyMarkdown` | `bool` | `true` | 是否格式化 Markdown |
| `showFormulaNumber` | `bool` | `false` | 是否保留公式编号 |
| `returnMarkdownImages` | `bool` | `false` | 是否返回 Base64 插图 |
| `returnPrunedResult` | `bool` | `true` | 是否返回结构化 `prunedResult` |
| `compactPrunedResult` | `bool` | `false` | 为 `true` 时将 `prunedResult` 精简为版面置信度统计（`blockCount`、`avgLayoutScore`、`minLayoutScore`、`lowConfCount`、`detectedAngle`），显著减少隧道传输体积 |
| `logId` | `string \| null` | 自动 UUID | 请求追踪 ID |
| `useDocOrientationClassify` / `useDocUnwarping` / `useLayoutDetection` / `useChartRecognition` / `useSealRecognition` / `useOcrForImageBlock` | `bool` | — | 版面与预处理开关 |
| `layoutThreshold` / `layoutNms` / `layoutUnclipRatio` / `layoutMergeBboxesMode` / `layoutShapeMode` / `promptLabel` / `formatBlockContent` / `mergeLayoutBlocks` / `markdownIgnoreLabels` | 见 PaddleX | — | 版面检测透传参数 |
| `repetitionPenalty` / `temperature` / `topP` / `maxNewTokens` / `minPixels` / `maxPixels` / `vlmExtraArgs` | 见 vLLM | — | VLM 采样与视觉分辨率参数 |
| `autoRetryRepetition` / `autoDetectLowText` / `autoRetryLowText` / `lowTextThreshold` / `autoCloseCodeBlocks` | `bool` / `int` | 见服务端配置 | 单页质量护栏覆盖参数 |

### 响应格式与质量标记

```json
{
  "logId": "a1b2c3d4...",
  "errorCode": 0,
  "errorMsg": "Success",
  "result": {
    "layoutParsingResults": [
      {
        "pageIndex": 0,
        "markdown": { "text": "# 标题\n...", "images": null },
        "prunedResult": { "blockCount": 6, "avgLayoutScore": 0.94, "minLayoutScore": 0.81, "lowConfCount": 0, "detectedAngle": 0 },
        "effectiveChars": 420,
        "qualityFlags": [],
        "retryInfo": null
      }
    ],
    "modelIdentity": {"pipeline":"v1.8","model":"PaddleOCR-VL-1.8-0.9B","backend":"vllm-server","policy":"ce9f3485b384d415"},
    "pageCount": 1,
    "elapsedSec": 1.85,
    "workerPid": 2201
  }
}
```

`qualityFlags` 取值：
- `REPETITION_HALLUCINATION_RETRIED` / `REPETITION_HALLUCINATION`：检测到重复幻觉并重试消除 / 重试后仍残留。
- `LOW_TEXT_PAGE_RECOVERED` / `LOW_TEXT_PAGE`：有效字数低于 `lowTextThreshold` 经兜底恢复 / 仍低字数。
- `BLANK_PAGE`：空白页启发式命中，跳过重试。
- `CODE_BLOCK_AUTO_CLOSED`：页尾未闭合代码块已自动补齐闭合围栏。

### Python 调用示例

```python
import base64
import httpx

payload = {
    "file": base64.b64encode(open("sample.png", "rb").read()).decode("ascii"),
    "fileType": 1,
    "compactPrunedResult": True,
}
resp = httpx.post("http://127.0.0.1:8080/layout-parsing", json=payload, timeout=120)
resp.raise_for_status()
print(resp.json()["result"]["layoutParsingResults"][0]["markdown"]["text"])
```
