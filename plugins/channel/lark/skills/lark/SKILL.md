---
name: lark
description: 在飞书 Chat 中回复消息、发送媒体、查询聊天或排查机器人收件时使用。
---

# 飞书消息

回复当前会话用 `message`：将入站 `source` 原样用作 `target`（`channel:lark:<account>:<chat_id>`）。正文用 `text` 或 `markdown`；图片和文件可传 URL、平台 key 或路径。视频同时传 `videoCover`。原生消息用 `content` 和可选的 `msgType`。

多个内容字段会拆开发送，顺序是 text、markdown、image、file、video、audio、content。检查回执的 `sent`；多段消息还要看 `parts`、`messageIds`，不要因一段失败重发整批。

## 查询与诊断

以下命令从实例 home 执行。`D` 指向本 Chat 的脚本目录；脚本接收一个 JSON 对象，可传 `-` 从标准输入读取。省略 `account` 时使用绑定账号。

```bash
D="agents/${MULTI_FREEHAND_AGENT#agent:}/scripts"
python3 "$D/lark_verify.py" '{}'
lark-cli im --help
```

`verify` 检查租户令牌和机器人身份。查历史、成员等使用绑定账号环境中的 `lark-cli`。直接发送脚本 `lark_send.py` 使用 `lark-cli im +messages-send --as bot --chat-id <chat_id>`；已经用 `message` 回复过时，无需再执行脚本。

## 没收到消息时

先区分入口：`listen` 从 CLI 事件流读取消息和用户表情，`receive` / `webhook` 接收原生事件，要求 `event.message.message_id` 和 `chat_id`。两种载荷不可混用。机器人自己的事件被忽略；`duplicate` 表示已经处理。监听由 worker 管理。

Webhook 默认监听 `127.0.0.1:4320/events`，端口由 `webhookPort` 设置；配置了 `verificationToken` 时校验事件 token。账号资料位于 `states/plugins/lark/accounts/<account>.json`，无需把凭据抄入消息。

飞书使用 chat_id 和发送者 open_id 匹配，表情沿用消息规则。

投递覆盖和归档规则见 `agents/shared/skills/channel-delivery/SKILL.md`。
