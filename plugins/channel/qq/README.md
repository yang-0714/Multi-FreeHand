# QQ 渠道

## 依赖

- Python 3.10+，且 `python3` 在 `PATH` 中；插件只使用 Python 标准库，网关 WebSocket 由仓库内置的 `plugins/_shared/ws.py` 实现，不需要额外 pip 包或外部 CLI。
- 需要 QQ 开放平台机器人的 App ID 和 App Secret（通过 Web 账号弹窗配置，保存在 `<home>/states/plugins/qq/accounts/<account>.json`，权限 `0600`）。
- 机器人需启用私聊/群聊能力，并订阅 `C2C_MESSAGE_CREATE`、`GROUP_AT_MESSAGE_CREATE`、`GROUP_MESSAGE_CREATE` 等网关事件。
- 需要网络访问 `https://bots.qq.com/app/getAppAccessToken` 和 `https://api.sgroup.qq.com`（可通过账号配置的 `tokenURL`、`baseURL` 修改）。

插件通过 QQ 网关接收私聊和群聊消息，支持发送文本与媒体、查看群成员和撤回机器人消息。账号配置见 [config.schema.json](config.schema.json)，操作说明与脚本见 `skills/qq/SKILL.md`（创建 Chat 时复制到 Chat 的 `skills/` 与 `scripts/`）。

## 普通消息投递

编辑 QQ Chat 的 agent 文件夹（`current.md` 同目录）下的 `delivery.md`。核心在创建 Chat 时生成 `agents/<id>/delivery.md`（供 Chat 编辑）和 `states/<id>/recent-sends.json`（供插件记录最近 24 小时联系过的发送者）。`delivery.md` 是一张 Markdown 表格，三列依次是会话 peer、发送者和投递方式：群聊依次填 `group_openid`、发送者的 `member_openid`；私聊两列都填对方的 `user_openid`：

```markdown
| peer | sender | mode |
| --- | --- | --- |
| group_example | member_alice | remind |
| user_bob | user_bob | none |
```

名单优先，即使发送者 @ 当前机器人，也按条目投递。`steer` 在运行中的下一步插入消息；`remind` 入队并在 Chat 忙时提醒有待处理消息；`queue` 安静入队；`none` 不入队、不唤醒。上例只忽略 Bob 的私聊，不影响他在群里的消息。

发送者不在名单中时，按以下顺序判定：网关的群内点名事件 `GROUP_AT_MESSAGE_CREATE` → `steer`；机器人最近 1 小时内给该发送者发过消息（私聊或群聊）→ `remind`；私聊 `C2C_MESSAGE_CREATE` → `queue`；普通群消息 `GROUP_MESSAGE_CREATE` 且机器人最近 24 小时内给该发送者发过消息 → `queue`；其他群消息不投递。该名单由插件在发送成功后本地更新，不需要查询远端。新建 QQ Chat 时 `delivery.md` 只有表头。修改从下一条消息生效，删除对应行即恢复默认规则。

## 原始消息归档

QQ 插件收到的每条原始入站消息（包括投递结果为 `none` 的消息）都会以一行 JSON 追加到 `states/<id>/messages.jsonl`。每行字段为 `at`（毫秒时间戳）、`account`、`id`、`peer`、`sender`、`scope`、`delivery`（最终投递方式）和 `raw`（QQ 网关原始帧）。Agent 可直接读取该文件查看历史消息；并发写入由同目录的 `.messages.lock` 保护。记录最多保留 24 小时，超过 1 天的消息会在下次写入归档时被丢弃。
