# Linux 开机自启、进程守护与远程恢复

适用于真实 systemd Linux 主机（Ubuntu 24.04 LTS、Debian 等），以普通用户运行。Windows/macOS/WSL 不使用这套机制。安装前准备 Python 3.8+、curl、procps、lsof，以及 Docker Engine + Compose（Docker 模式）。安装与迁移应使用独立主机终端或现场管理通道，不要通过将被停止的 AgentDock 会话执行。

## 首次安装

1. 配置好 config.yaml（工作目录与凭据），固定项目存放路径，勿将服务安装目录移到临时文件夹或移动磁盘。
2. Docker 模式下确认 docker info、docker compose version 正常，并执行 sudo systemctl enable --now docker。Docker 权限由管理员预先配置。
3. 执行 sudo loginctl enable-linger "$USER"（允许用户服务在未登录时运行）。
4. 执行 ./agentdock install；默认安装、注册 systemd 用户服务、开启开机自启并启动。
5. 执行 ./agentdock status；Autostart: enabled、Supervisor: active、Linger: yes、本地 AgentDock/Tunnel RUNNING 才表示本地运行成功。Control Plane: CONNECTED 表示已验证近期轮询；UNVERIFIED 不能当作连接成功。最终在 ChatGPT 发起真实只读工具调用。

服务启动时不下载新二进制或拉取新镜像；首次安装必须成功完成下载。Docker 或网络暂未就绪时守护器继续重试。Tunnel Client 自身处理常规断线重连；异常退出时守护器重启它，Core 异常退出时独立恢复 Core。如能验证 Tunnel 进程拥有 metrics 监听端口，且已成功轮询时间戳持续过旧（180 秒），守护器限频（至少 300 秒）重启 Tunnel，不会重建健康的 Core。指标不可验证时不盲目重启。未实现所有类型的 Core 假死检测。

## 命令

| 命令 | 行为 |
| --- | --- |
| ./agentdock install --no-autostart | 首次安装不注册自启，需手动 start |
| ./agentdock enable | 注册/启用自启并启动 |
| ./agentdock disable | 取消开机自启，不停止当前运行 |
| ./agentdock start | 启动；已运行则保持，不修改配置 |
| ./agentdock stop | 停止全部项目进程，不取消开机自启 |
| ./agentdock restart / apply | 停止后重新启动，应用新配置 |
| ./agentdock status | 本地状态、自启、linger 与控制面轮询证据 |
| ./agentdock logs | Core/Tunnel 日志及 systemd 用户服务日志 |
| ./agentdock upgrade vX.Y.Z | 现有安全升级与回滚；守护器在事务期间暂停 |

若希望停止且下次开机不再启动，应执行 stop 再执行 disable。Docker 的 restart policy 独立于用户服务；突然断电时单独 disable 而不 stop 不能保证容器不自动启动。

旧 Linux 实例迁移：从独立主机终端拉取本分支，确认已有配置和运行数据保留，先执行 ./agentdock stop（旧非托管实例），再 ./agentdock enable。注册失败会明确报错，不应视为开机自启已启用。遇到生命周期锁冲突，请在当前操作结束后重试；如 upgrade.lock 因回滚失败保留，必须先检查升级日志，不要随意删除。

systemd 启动使用普通用户的用户管理器，不能自动继承交互式终端里的代理环境。需要代理的机器应为用户服务单独配置安全的代理环境，不能把密钥提交到 Git。Web Manager 不是开机自启服务的一部分，仍可通过手动 start 启动；不弹浏览器是正常的。

## 实机验收（Ubuntu / Debian）

1. 本地安装成功且检查 enabled、active、linger、控制面 CONNECTED；从 ChatGPT 调用只读工具。
2. 通过有恢复手段的主机终端，分别停止已确认 PID 的 Tunnel、native Core（Docker 模式停止目标容器），检查守护恢复后是否仍能调用；记录新 PID。
3. 模拟断网再恢复，确认近期轮询与真实工具调用成功。
4. 通过安全升级命令升级到指定版本，确认守护不干扰事务和回滚。
5. 确保存在独立远程管理或现场恢复方式，再重启主机、不登录用户桌面，检查自启及真实 MCP 回连。禁止在没有独立恢复路径的远程节点上直接试验重启。

软件开机自启不等于断电来电自动开机；后者需要 BIOS/UEFI 和硬件支持。
