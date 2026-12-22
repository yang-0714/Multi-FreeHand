# 飞书渠道

## 依赖

- Python 3.10+，且 `python3` 在 `PATH` 中；插件自身只使用 Python 标准库，不需要额外 pip 包。
- 需要可执行的 `lark-cli` 命令（默认从 `PATH` 查找，或使用 `/usr/local/bin/lark-cli`；也可在账号配置 `cli` 中指定命令数组/绝对路径），并用 `cliEnv` 补充其运行环境。启用插件时会检查该命令，若缺失且系统有 `npm`，会自动执行 `npm install -g @larksuite/cli@1.0.50`。`lark-cli` 需支持：
  - `config bind --source lark-channel --identity bot-only`
  - `im +messages-send --as bot --chat-id <chat_id> ...`
  - `event consume`（消费 `im.message.receive_v1` 和 `im.message.reaction.created_v1`）
  - `api GET /open-apis/im/v1/messages/<message_id> --as bot`
  - `api GET /open-apis/bot/v3/info --as bot`
- 需要飞书机器人应用的 App ID 和 App Secret（使用原生 Webhook 时可选 Verification Token）；机器人需具备收发消息、读取消息/会话和接收事件订阅的权限。
- 需要网络访问飞书 API（默认 `https://open.feishu.cn`，可通过账号 `baseURL` 修改）以及 `lark-cli` 事件长连接所需服务。

插件通过 `lark-cli` 长连接接收消息和用户的表情回应，也支持通过原生 webhook 接收消息。Chat 以绑定的机器人账号向飞书会话发送消息。账号配置见 [config.schema.json](config.schema.json)，操作说明与脚本见 `skills/lark/SKILL.md`（创建 Chat 时复制到 Chat 的 `skills/` 与 `scripts/`）。

## 普通消息投递

要改变某人在某个会话里的投递方式，编辑飞书 Chat 的 agent 文件夹（`current.md` 同目录）下的 `delivery.md`。文件是一张 Markdown 表格，三列依次是会话 `chat_id`、发送者 `open_id` 和投递方式：

核心在创建 Chat 时生成 `agents/<id>/delivery.md`（供 Chat 编辑）和 `states/<id>/recent-sends.json`（供插件记录最近 24 小时联系过的发送者）。

```markdown
| peer | sender | mode |
| --- | --- | --- |
| oc_chat | ou_alice | remind |
| oc_chat | ou_bob | none |
```

名单优先，即使发送者 @ 当前机器人，也按条目投递。`steer` 在运行中的下一步插入消息；`remind` 入队并在 Chat 忙时提醒有待处理消息；`queue` 安静入队；`none` 不入队、不唤醒。上例中，Bob 在该会话里即使 @ 机器人也不会触发投递。

发送者不在名单中时，消息和表情回应都按以下顺序判定：结构化提及中包含当前机器人的 `open_id` → `steer`；机器人最近 1 小时内给该发送者发过消息（私聊或群聊）→ `remind`；私聊 → `queue`；群消息且机器人最近 24 小时内给该发送者发过消息 → `queue`；其他群消息不投递。该名单由插件在发送成功后本地更新，不需要查询远端。只 @ 其他人或在正文中打出机器人的名字都不算点名。长连接事件不包含结构化 `mentions` 字段时，插件会按 `message_id` 调用飞书消息接口读取原生 `mentions`；查询失败时按未点名处理并记录错误日志。表情回应的会话 `p2p`/`group` 以及发送者都取自被回应消息所在会话。

新建飞书 Chat 时 `delivery.md` 只有表头。修改从下一条消息生效，删除发送者所在行即恢复默认规则。

## 原始消息归档

飞书插件收到的每条原始入站消息（包括投递结果为 `none` 的消息和表情回应）都会以一行 JSON 追加到 `states/<id>/messages.jsonl`。每行字段为 `at`（毫秒时间戳）、`account`、`id`、`peer`（会话 `chat_id`）、`sender`、`scope`、`delivery`（最终投递方式）和 `raw`（平台原始负载）。Agent 可直接读取该文件查看历史消息；并发写入由同目录的 `.messages.lock` 保护。记录最多保留 24 小时，超过 1 天的消息会在下次写入归档时被丢弃。
