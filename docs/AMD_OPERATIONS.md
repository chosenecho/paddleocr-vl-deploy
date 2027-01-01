# 家庭算力机 OCR 运维手册

适用于 Windows 11 的 pc-gpu、WSL Ubuntu、RX 7800 XT 和当前个人 Windows 客户端。服务通过 SSH 到算力机回环端口 18960，不开放公网。只有预先信任主机指纹和已配置密钥的 Windows 账户能自动建立隧道。服务端同时检查已授权令牌。

## 日常操作

部署前在 WSL 的部署账户下确认 `uv --version` 可用，建议与 CI 一致使用 0.11.14。发布包携带 pyproject.toml 和 uv.lock。现有 ROCm 运行环境独立保留，安装时通过 uv pip freeze 核对本地包，并从安装元数据核对专用轮子的 SHA-256。不要对共享 runtime 执行 uv sync。

双击扫描客户端便携目录中的 scan.exe，打开“算力机 → 测试连接”。工作台仅使用整书服务。工作台退出前确认所有原件都已提交。任务进入已提交或识别中后，可以关闭本地进程。再次打开时程序后台自动同步。仅关闭浏览器标签不会结束本地 Web 服务。

在“任务中心”点击暂停时，服务端保存当前页后释放 GPU，等待期间仍可提交和领取。恢复按钮解除人工暂停。游戏或其他计算任务阻塞时应等待。进度以完成的物理页计，恢复时校验并复用已有页。worker 空闲五分钟后结束模型进程。GPU 被其他作业请求时提前让出。长页、模型加载或单次推理期间让出可能有延迟。游戏检测覆盖现有 PathOfExile 进程族，不检测任意游戏。

## 部署基线

- 权重 revision 为 104b2c073daf3dd0fa96d2f1eca46c5002f0e6f5。安装首次复制现有 /root/ocr-server/models/<revision> 和 /root/ocr-pipeline/gpu/venv。系统 Python 3.12、系统包、ROCm 7.2 和 Windows 驱动由算力机提供。requirements.lock 是此机器的本地虚拟环境快照，包含本地轮子和路径，不能直接作为其他机器的联网安装清单。
- 运行账户 paddleocr，根目录 /opt/paddleocr-server，current 选择发布版本，runtime 和 models 独立。任务卷 /var/lib/paddleocr-server，SQLite 为 tasks.sqlite，任务子目录以服务端 ID 命名。不要在 /mnt/d 上运行该数据库。临时上传一小时，失败重试一天，待领取七天。原件上限 512 MiB，WSL 空间保留 8 GiB。还应监测 Windows 上承载 WSL 虚拟盘的实际卷。
- /etc/paddleocr-server/server.env 保存生产参数。/etc/paddleocr-server/owners.json 只保存带 Bearer 前缀的凭据摘要到稳定 owner 的映射。home 可暂停和恢复。开发环境未启用 OCR_MANAGED 时的简易凭据逻辑不可作为生产入口。
- Windows 的 WSL-Ubuntu-AutoStart 负责启动发行版，PaddleOCR-GameGuard 每三秒更新 D:\Compute\paddleocr.guard。超过 15 秒没有更新就停止申请显卡。共享锁 /run/compute-gpu.lock 由 tmpfiles 创建，和 pc run 共用。不要删除或替换正在使用的锁文件。

## 安装与升级

先核对 pc status 和 pc jobs。服务已上线时无需再次执行安装。首次安装在算力机管理员 PowerShell 执行已审核的 deploy/amd/guard.ps1 注册游戏检查。确保已有 SSH 别名、WSL 自启动和上述环境。在 Windows 服务端仓库中运行以下命令。版本名必须唯一，只用英数、横线或下划线。只构建时省略 --install。

```powershell
.venv\Scripts\python.exe deploy/amd/release.py m8next --install
```

部署工具只依赖服务端仓库和标准库。首次安装时通过密钥管理工具注入 OCR_TOKEN（至少 32 个非空白可打印 ASCII 字符的随机令牌），或预置 /etc/paddleocr-server/owners.json。只传入摘要。升级保留原授权表，无需令牌。现有工作台仍能使用已配凭据。私钥、明文令牌、图书和 output 不进源码包。发布前校验包 SHA-256、本机依赖快照和模块导入。升级会重启 OCR 两个单元。程序在停止后备份任务卷至 /opt/paddleocr-server/backups，包含私人原件，限管理员取用，验收完毕按需销毁对应备份。服务自动清理不含运维快照。

## 检查、停启和回退

以下命令在算力机 Ubuntu 管理员终端执行。

```bash
cd /opt/paddleocr-server
bash current/amd/doctor.sh
journalctl -u paddleocr-api -u paddleocr-worker -n 40 --no-pager
systemctl stop paddleocr-worker paddleocr-api
systemctl start paddleocr-api paddleocr-worker
```

回退前确认 previous 指向目标版本，以及任务数据库和页检查点格式兼容。只在确需回退时运行以下命令。

```bash
cd /opt/paddleocr-server
cat previous
bash current/amd/switch.sh "$(basename "$(cat previous)")"
```

版本切换不会自动降级数据库。遇到非兼容迁移应停止服务，先完整复制当前任务卷并保留新任务，在独立目录核验旧快照和权限，确认可回退后再替换。不要直接对在线 SQLite 或原件执行覆盖。系统单元或环境参数有变更时，另行恢复相应旧配置并执行 systemctl daemon-reload。

## 故障处理

|现象|检查与恢复|
|---|---|
|连接中断|核对 ssh pc-gpu 或 pc-gpu-away、主机指纹和 Windows 到 WSL 的本地访问。不要关闭主机校验。断网不会取消远端任务|
|401|检查 Windows 凭据是否对应服务器授权。轮换时先将新凭据的 SHA-256（对完整 Authorization 值计算）加入同一 owner，再更换客户端凭据，验证后删除旧摘要。对授权文件原子替换，保持 root:paddleocr、0640。撤销时移除对应摘要|
|等待游戏状态|检查 Windows 任务 PaddleOCR-GameGuard 的状态和心跳文件时间，必要时重新启动该任务。不要伪造空闲状态|
|等待 GPU|核对 pc jobs 和 /proc/locks。不要抢占其他作业|
|某些尺寸首次慢|确认设备日志 use_cache 为 True。独立账户首次遇到新尺寸可能产生 MIOpen 选型成本。同一张卡同版 MIOpen 可复用 seed.py 过滤的 OCR 数值记录|
|Worker 无响应|检查 systemctl status、journalctl、磁盘空间和模型路径。只重启 OCR Worker 即可恢复已提交页，重复失败先停止排查|
|成果下载失败|先检查客户端磁盘和保存路径。保留原本地状态，重连整包重领，校验失败不会主动确认。确认后服务器清理成果，另行备份本地目录|
|机器重启|检查 Windows 两个启动任务、两个 systemd 单元、健康检查和队列进度。先确认其他算力任务可中断再安排整机维护|

## 协议 book-v1

参见 [HTTP 契约](BOOK_API.md)。通过隧道访问 /guide 和 /openapi.json。/status 的 lastProbe 提供当前发布版本的 AMD 预热记录。探测在取得显卡使用权后运行，健康查询不会唤醒显卡。

健康检查 GET /health，策略 GET /tasks/policy。能力 GET /capabilities、状态 GET /status、控制 POST /control/pause 或 resume、GET /tasks 及所有任务操作均需授权。POST /tasks 使用原件作为请求体，声明 Content-Type、Idempotency-Key。GET /tasks/{id} 含状态、页数、进度、复核数、失败页及领取期限。GET /tasks/{id}/result 获取 ZIP，POST /tasks/{id}/ack 以 checksum 查询参数确认。DELETE /tasks/{id} 取消，POST /tasks/{id}/retry 重试。相同提交键和内容返回同一 ID，异内容返回 409。服务端只支持整包重新下载。
