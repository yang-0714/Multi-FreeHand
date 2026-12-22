# ABox 后端

在 Mac 上运行 `multi-freehand web`，在 **Plugins → 本机运行后端 → ABox** 填写 Box（例如 `dev/your-box`）、远端源码目录、实例根目录和 runtime 端口，保存后启用。本机需要安装并登录 `abox-cli`，远端源码需要包含本版 `bridge.py` 和核心实例 API。无需部署 ABox Web 应用或开放 Web 端口。

插件只负责远端连接、请求转发和进程启动/停止；聊天、历史、Trace、配置与桌宠状态由核心 runtime 的共用实例 API 处理。首次请求通过 `abox-cli exec` 在指定仓库创建临时 wsh Web 会话，运行 `bridge.py`。它只监听 ABox 回环地址，不提供工作台页面，也无需注册 Web App。本机 Web 通过已认证的 ABox HTTPS 网关访问这个会话，复用连接；并发请求可使用不同连接，复用前会检查空闲连接是否过期或被网关关闭，失效连接会丢弃并新建。bridge 对每次请求检查会话密钥，只操作启动时绑定的实例目录和 runtime 端口。

Start / Stop 与数据请求共用 bridge。runtime 独立运行，关闭本机 Web、切换后端或 bridge 退出都不会停止它；没有请求进行时，bridge 空闲约三分钟后自行退出。读请求遇到断线会重新建链并重试一次。写请求（含 Start / Stop）没有收到确定回执时不自动重放，应先刷新核对状态。runtime 停止后仍可通过核心 API 读取历史或修改配置。

长连接使用 `环境/Box` 的本机 CLI 登录文件，并由 `abox-cli api --dry-run` 确定 HTTPS 网关。使用简写 Box、缺少该登录文件、非 HTTPS 网关或需要系统代理时，保留原先的单次 CLI 转发。更新时请同时更新本地已安装的 `backend.py` 和 ABox 仓库中的 `bridge.py`。桌宠窗口、动作媒体和本机后端选择保留在本机。

默认源码目录 `/root/Desktop/xiaoyu/Multi-FreeHand`、实例根目录 `/root/multi-freehand-live`、runtime 端口 `4318`。源码和配置不自动上传；模型、账号与凭证使用远端已有配置。连接不可用时仍可在本机修改或禁用后端。

也可在远端仓库根目录手动管理：

```bash
python3 plugins/backend/abox/start.py start /root/multi-freehand-live
python3 plugins/backend/abox/start.py status /root/multi-freehand-live
python3 plugins/backend/abox/start.py stop /root/multi-freehand-live
```

`start` 启动 detached runtime，`status` 查询状态，`stop` 停止 runtime 及其渠道 worker，保留配置与会话。端口可用 `MULTI_FREEHAND_ABOX_PORT` 设置，并记入 `launcher.json` 供后续命令使用。没有 watchdog 或自动重启。

`start` 创建 runtime 时，通过子进程环境传入 `ABOX_INIT=1` 和 `ABOX_NO_UPDATE_CHECK=1`，关闭 Agent 执行 bash 时的 ABox 欢迎横幅和升级提醒；保留登录环境加载、命令 stdout/stderr 和退出码。这两个变量仅随进程继承，不写入实例配置，也不修改启动器自身环境。普通启动入口不添加 ABox 变量。已运行的 runtime 继续复用原有环境，需停止后通过 ABox `start` 启动才会采用新设置。自定义 `shell_environment_policy` 仍按其规则过滤或覆盖继承的变量。

升级旧管理服务：在无进行中任务时，先使用旧版 `start.py stop <实例根目录>` 停止旧 Web 及它拥有的 runtime，再更新本机与 ABox 远端仓库的源码，从本机 Start 或上述命令启动新版 runtime。原 `app` 配置不再使用，改用源码目录和 runtime 端口。`manager` 命令已移除。旧的 ABox Web 应用可停用，新的流程不访问它。

内置插件直接从仓库 `plugins/` 加载，不再使用实例内的安装副本。如果本机还有 `<home>/plugins/workspace/abox`，可将其移到 plugins 目录外备份；旧实例的插件状态可用 `multi-freehand --home <home> migrate` 迁入 `states/plugins/<plugin-id>/`。ABox 后端默认禁用，不会因安装自动切换实例。
