# AgentDock 宿主机安全升级

本功能仅升级 AgentDock Core，不升级 OpenAI tunnel-client、不重新注册隧道、不生成新 Token，不改项目仓库或工作区业务文件。须在原部署项目的**宿主机独立终端**（或已有可信宿主机运维渠道）执行，不能在待替换的 AgentDock 容器/命令会话中执行。避免在有活动任务时切换。

## 使用

先将每台宿主机的部署项目更新到包含本功能的 Git 提交。保留 config.yaml、.runtime、已有 Docker 镜像/卷；不要执行清理命令或重新 install。先确认 status、工作区及隧道在线。

Windows PowerShell（Docker Desktop 或 WSL Docker）：

    git pull --ff-only
    .\agentdock.cmd status
    .\agentdock.cmd upgrade v1.2.0
    .\agentdock.cmd status

macOS 或 Linux：

    git pull --ff-only
    ./agentdock status
    ./agentdock upgrade v1.2.0
    ./agentdock status

update VERSION 是 upgrade VERSION 的兼容别名。禁止不指定版本、latest 或预发布标签；升级或降级均使用明确版本，降级前需额外判断数据格式兼容性。Python 3.8+ 必须安装在宿主机，Windows 使用 py -3 或 python.exe；macOS/Linux 需要 lsof。命令不会在升级时下载/替换 tunnel-client。

## 平台支持

| 部署模式 | 候选来源 | 实现边界 |
|---|---|---|
| Linux/macOS Docker | 官方 GHCR 固定版本及 digest | 仅现有项目标准 Compose 与两个命名状态卷 |
| Windows Docker Desktop | 同上 | 宿主机绑定路径被 Docker Desktop 转译导致无法严格匹配时拒绝切换 |
| Windows WSL Docker | 同上 | 由 Windows 宿主机调用当前 WSL Docker；WSL 必须保持运行，候选 loopback 端口必须可达 |
| Linux native | 官方版本压缩包，校验 SHA-256 | 独立 Core 进程及现有工作区记录 |
| macOS native | 官方旧 tar.gz 或经 SHA-256、代码签名检查的 DMG 中唯一独立 Core | 不安装桌面 UI；包结构或 Core 依赖不兼容则切换前退出 |
| Windows native | 明确指定可信独立 Core 及其 SHA-256 | 新版官方桌面安装器不是 standalone Core，不能直接当作 Core 替换 |

Windows native 已获得独立 Core 时使用：

    .\agentdock.cmd upgrade v1.2.0 --binary "C:\verified\agentdock.exe" --sha256 <可信SHA256>

macOS/Linux 也接受 --binary 和 --sha256。哈希必须从可信独立来源取得，而不是仅根据不明文件自行计算。没有可信候选时不尝试替换。

## 执行机制

1. 检查运行中的旧版本：使用已有 Bearer Token 执行 MCP initialize、agentdock_context，确认真实版本；核对 tunnel-client 进程身份、指标端口所属 PID、近期 control-plane poll。缺少检查条件时不切换。
2. 获取独立升级锁，备份配置、隧道配置、Token、部署模式；在 .runtime/upgrades/事务ID/ 保存记录。Docker 保留实际运行镜像的本地回滚 tag，提前拉取目标版本并锁定 registry digest；native 保留旧可执行文件，校验候选版本。
3. 用隔离的临时状态和随机 Token 启动候选 Core，执行真实 MCP 调用；Docker 不挂载业务目录或原状态卷，native 使用临时目录。预检查失败不会停止旧服务。
4. 停止旧 Core，备份静止的状态。Docker 只备份标准两个命名卷（不备份/覆盖绑定业务目录），保存 tar 及 SHA-256；native 备份 agentdock-home。停止阶段开始后，MCP 会短暂不可用，时间取决于状态大小。
5. 用现有配置启动候选 Core，保持隧道进程不变；重新核验版本、认证 MCP 以及切换之后的新 control-plane poll。Docker 写入持久化镜像 pin，使后续 start/restart/apply 不会意外切回 latest。
6. 切换、健康检查或提交 pin 失败，恢复旧 Core、旧状态和旧镜像 pin，再验证旧版本与隧道。失败但回滚成功仍返回非零状态，避免误以为升级成功。

注意：本地 MCP 和 tunnel control-plane poll 是两项独立检查，不能替代 ChatGPT 的端到端连接验证。升级成功后应从 ChatGPT 再调用 agentdock_context 确认；如 MCP tool schema 有变更，需刷新连接器。Docker 镜像 pin 不能抵抗管理员主动删除镜像/卷。

## 异常处理

查看终端输出、.runtime/upgrades/事务ID/transaction.json 和 status。备份和解析后的 Compose 可能包含秘密，必须保存在本机受限目录，禁止提交或分享。Windows 应确保部署目录 ACL 仅允许受信任的账户访问。

| state | 含义 |
|---|---|
| preparing / prepared | 尚未停止生产 Core |
| switching | 开始切换，可能处于停机或新版本运行 |
| committed | 新版本本地验证成功 |
| rolling-back | 正在恢复 |
| rolled-back | 旧版本本地验证成功，升级失败 |
| rollback-failed | 自动恢复未验证，保留锁和恢复资料 |

若进程被强制终止、机器断电、Docker Engine 不可用或磁盘故障，自动回滚本身也可能无法执行。此时不得盲目删除 upgrade.lock、重装、清理镜像或删除卷。先在宿主机查阅事务记录和实际状态，恢复 Docker Engine/磁盘；根据 docker-recovery.json、compose.before.json、两个卷归档及校验文件，或 native 旧二进制与 home 备份进行人工恢复。确认无升级进程存活且服务恢复后才解除锁。回滚失败时不要将旧状态覆盖到仍在运行的 Core。已完成的升级若需要日后恢复到历史数据快照，需要单独的人工恢复决策，避免丢失升级后的业务状态。

当前版本不提供跨设备远程升级调度服务或断电后自动恢复守护进程，不承诺零停机。宿主机独立执行是自动回滚能在 MCP 暂时中断时继续工作的前提。生产 Windows/WSL 与各节点的实际切换仍需要逐台验收。
