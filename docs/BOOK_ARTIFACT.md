# Book Artifact v1 · OCR 交付格式

本契约描述一本书或单张图片的 UTF-8 ZIP。HTTP [book-v1](BOOK_API.md) 负责传输和任务状态。产物版本独立于 HTTP、部署版本和断点缓存。结构定义使用 JSON Schema Draft 2020-12。

## 读取顺序

1. 核对下载长度和任务返回的整包 SHA-256。拒绝重复条目、路径穿越、绝对路径和清单外文件。文件名使用正斜线。
2. 读取根目录 [manifest.json](../schemas/manifest.v1.schema.json)。当前写入 1.0。读取端接受 1.x，忽略未知 JSON 字段，拒绝未知主版本、格式错误及损坏的清单。新增必填字段、改变字段含义或新增 ZIP 文件种类需要升级主版本。
3. 按 [pages.json](../schemas/pages.v1.schema.json) 数组顺序切分 document.md，核对页数、正文、图片与复核计数。quality.md 为人工阅读报告，程序使用页记录。
4. 无 manifest.json 时走旧包读取流程，不推断新字段。升级时先更新客户端，旧客户端的文件白名单会拒绝新包。工作台派生的 pages.jsonl 和 pages/page_0001.md 不放入交付 ZIP。

## 整书清单

```json
{
  "format": "book",
  "version": "1.0",
  "pageCount": 1,
  "source": {"sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"},
  "generator": {"model": "PaddleOCR-VL-1.8"},
  "quality": {"reviewPages": 0}
}
```

format、version、pageCount、generator.model 和 quality.reviewPages 必填。pageCount 为正整数，等于物理页数、页数组长度和正文页标记数。reviewPages 为 required 与 check 的页数之和，每页计一次。

服务端与本地整书构建均提供 source.sha256，按原始输入字节计算。工作台对新任务核对上传摘要。仅脱离源文件使用底层打包函数时可省略 source。可选 source.filename 仅作显示，禁止用作解压路径。HTTP 上传没有原名，省略该字段。generator.version 可在已知生成器版本时提供。可选字段缺省时省略。

## 页面和正文

每页必填字段如下。

| 字段 | 含义 |
| --- | --- |
| page | 从 1 连续递增的物理页号，空白页保留页位 |
| images | Markdown 行内图片按出现顺序排列的相对路径，空时为 [] |
| reviewImages | 核对用局部或整页 PNG 相对路径，空时为 [] |
| issues | 本页所有标记代码，含信息性标记 |
| reviewLevel | ok 无提示，info 自动处理记录，check 建议核对，required 优先处理 |
| reviewReasons | 复核原因代码。代码集合可扩展，未知代码保留，按等级决定是否进入队列 |
| bodyDigest | 本页最终 Markdown 去掉首尾空白后，按 UTF-8 编码的 SHA-256 |
| assetDigests | 两组图片路径到文件原始字节 SHA-256 的映射，无图时为 {} |

所有摘要均为 64 位小写十六进制。正文以独立的 `<!-- page 1 -->` 等标记切分，首标记前只允许空白。按原始换行切分后以 Python str.strip() 语义去除首尾空白，保留中间空格、换行、图片和链接。不得在校验前重排或规范化正文。仅有图片或原页的页面也保留页标记。跨页段落由消费端按用途处理。

正文图片与复核链接示例

```markdown
![图 1-1](images/000001-1.png)

[查看原页](review/000001-1.png)
```

文件名由六位物理页号、短横线、序号和 .png 组成。目录按需出现，每个资源只登记一次。可选 figureSource 指向 reviewImages 中的完整原页，正文须有相应链接。原页可供核对，不能据此推断图已单独导出。

标题、表格、公式、旁注和图题沿用识别所得 Markdown，可能以文字、公式标记或图片呈现。没有固定的章节树、图题绑定或逐字坐标保证。ready 表示通过交付校验，ok 和 info 仍可能有漏识别。

## 可选诊断信息

size 为渲染宽高。regions[].box 按左、上、右、下给出左上角原点的像素坐标，右下边界不含。regions 的 kind、action、basis 和 edges、visualChecks、background、columnSplit、recognizedDigest 等供排障使用。消费端不要据此重建正文顺序或替代 bodyDigest。
