# ABox 后端

在 Mac 上运行 `multi-freehand web`，在 **Plugins → 本机运行后端 → ABox** 填写 Box（例如 `dev/your-box`）、远端源码目录、实例根目录和 runtime 端口，保存后启用。本机需要安装并登录 `abox-cli`，远端源码需要包含本版 `bridge.py` 和核心实例 API。无需部署 ABox Web 应用或开放 Web 端口。

插件只负责远端连接、请求转发和进程启动/停止；聊天、历史、Trace、配置与桌宠状态由核心 runtime 的共用实例 API 处理。每次请求通过 `abox-cli exec` 运行一次性桥接进程，连接远端 loopback runtime；runtime 停止时，核心 API 仍可读取历史、修改配置。Start / Stop 控制独立运行的 runtime，切换后端和关闭本机窗口不会停止远端。桌宠窗口、动作媒体和本机后端选择保留在本机。

默认源码目录 `/root/Desktop/xiaoyu/Multi-FreeHand`、实例根目录 `/root/multi-freehand-live`、runtime 端口 `4318`。源码和配置不自动上传；模型、账号与凭证使用远端已有配置。连接不可用时仍可在本机修改或禁用后端。

也可在远端仓库根目录手动管理：

```bash
python3 plugins/backend/abox/start.py start /root/multi-freehand-live
python3 plugins/backend/abox/start.py status /root/multi-freehand-live
python3 plugins/backend/abox/start.py stop /root/multi-freehand-live
```

`start` 启动 detached runtime，`status` 查询状态，`stop` 停止 runtime 及其渠道 worker，保留配置与会话。端口可用 `MULTI_FREEHAND_ABOX_PORT` 设置，并记入 `launcher.json` 供后续命令使用。没有 watchdog 或自动重启。

升级旧管理服务：在无进行中任务时，先使用旧版 `start.py stop <实例根目录>` 停止旧 Web 及它拥有的 runtime，再更新源码，从本机 Start 或上述命令启动新版 runtime。本机插件安装副本也需更新；原 `app` 配置不再使用，改用源码目录和 runtime 端口。`manager` 命令已移除。旧的 ABox Web 应用可停用，新的流程不访问它。

如果本机还有 `<home>/plugins/workspace/abox`，先将其移到 plugins 目录外备份，再运行 `multi-freehand --home <home> init` 安装新版。ABox 后端默认禁用，不会因安装自动切换实例。
