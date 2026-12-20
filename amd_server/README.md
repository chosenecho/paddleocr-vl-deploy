# AMD 文档服务

在 RX 7800 XT 的 WSL2 Ubuntu 中使用隔离的 Python 3.12 环境。需要 ROCm 版 PyTorch，禁止使用 CPU 轮子替代。安装匹配驱动的 torch、torchvision 后，安装 requirements.txt。准备本地 PaddleOCR-VL-1.8 权重和配套处理器文件。以下从项目根目录运行。

```bash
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
| 查询 | GET /tasks/{id}，ready 时记录 size、checksum 和 expires |
| 下载 | GET /tasks/{id}/result，下载至本地并复算 SHA-256 |
| 确认 | POST /tasks/{id}/ack?checksum=已核验的摘要，确认后服务端清理结果 |
| 取消或重试 | DELETE /tasks/{id} 或 POST /tasks/{id}/retry |

验收脚本 tests/amd_m3.py 和 tests/amd_m4.py 会启动私有测试实例，后者会故意终止测试进程。须使用空的临时目录与独立 OCR_ROOT，并设置 PYTHONPATH 指向项目根目录，不能指向生产数据。
