# PaddleOCR-VL 高并发部署

面向单机 Linux 和 NVIDIA GPU 的 OCR 网关与批处理工具。多个版面分析进程共享 FastDeploy 推理服务。批处理客户端按页拆分 PDF，用 SQLite 记录进度，中断后可用相同参数继续处理。

- [部署指南](docs/DEPLOYMENT.md)涵盖环境准备、服务启停、批处理、恢复和压测。默认配置以 48 GB 显存为调优起点，实际吞吐和显存峰值需在目标设备验证。
- [API 参考](docs/API.md)列出 HTTP 请求参数、响应字段、逐页质量标记和调用示例。

服务启动后，检查网关就绪状态，再提交一张网关可读取的图片：

```bash
curl -f http://127.0.0.1:8080/ready
curl -X POST http://127.0.0.1:8080/layout-parsing \
  -H 'Content-Type: application/json' \
  -d '{"file":"/data/sample.png","returnPrunedResult":false}'
```

批处理结果位于输出目录下的 `runs/<run_id>/documents/<document_id>/`，可通过 `documents.json` 对照原文件路径。

[配套多节点客户端](https://github.com/chosenecho/paddleocr-vl-scan) · [MIT 许可证](LICENSE)
