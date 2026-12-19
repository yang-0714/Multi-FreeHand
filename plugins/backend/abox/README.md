# ABox 后端

在 Mac 上运行 `multi-freehand web`。打开 **Plugins → 本机运行后端 → ABox**，填写 Box（例如 `dev/your-box`）、ABox 工作台 URL 中 `/_a/` 后面的应用名，以及远端实例根目录（例如 `/root/multi-freehand-live`）。先保存，再启用。本机需要安装 `abox-cli` 并已登录对应的 Box。

启用后工作台和桌宠立即读取该实例；Start / Stop 控制它的 runtime。禁用后回到本机。切换和关闭本机窗口不会启停远端。远端不可用时，在本机 Plugins 中仍可修改连接或禁用插件。应用入口须提供实例管理 API 和 `/healthz`，其中的 `home` 必须对应配置的 `<实例根目录>/home`。不查询版本，不上传源码。模型、账号和凭证使用远端实例已有的配置；本机登录凭证由 ABox CLI 管理。

**在 ABox 上部署管理服务**：从远端仓库根目录执行（已运行的管理服务可直接连接）：

```bash
python3 plugins/backend/abox/start.py manager /root/multi-freehand-live
```

`manager` 只启动管理 Web，让 runtime 停止时也能查看历史或点 Start。`start` 同时启动管理服务和 runtime；`status` 查询状态；`stop` 关闭整个远端实例，保留配置与会话。所有命令的最后一个参数都是同一个实例根目录。控制端口默认 `4318`，管理端口默认 `8812`，可以分别设置 `MULTI_FREEHAND_ABOX_PORT` 和 `MULTI_FREEHAND_ABOX_WEB_PORT`。新部署的远端管理服务始终使用自身 home，不再选择后端。

**升级旧的本机安装**：如果 `<home>/plugins/workspace/abox` 已存在，先将其移到 `<home>/plugins/` 之外作为备份，再运行 `multi-freehand --home <home> init` 安装新版。保留原有实例和普通插件。ABox 后端默认禁用，不会因为升级自动切换实例。
