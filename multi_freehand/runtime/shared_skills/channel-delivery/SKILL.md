---
name: channel-delivery
description: 设置 Chat 的入站投递规则，或检查渠道消息为什么被推迟、忽略或归档。
---

# 入站消息与回复

Local 渠道回复使用 `message`，正文放在 `text`，入站有 `conversation_id` 时原样带回。其他渠道的消息格式见该 Chat 的渠道 skill。

## 修改入站投递

编辑 `agents/<chat-id>/delivery.md` 的 `peer | sender | mode` 表。明确的发送者规则优先；删除对应行即恢复默认，下次入站生效。各渠道的 peer 和 sender 格式见各自的 skill。

| mode | 收到消息时 |
|---|---|
| steer | 在当前 turn 的下一步送达；空闲时开始新 turn。 |
| remind | 排队，给正在运行的 Chat 一次未读提醒。 |
| queue | 等下一轮；空闲时唤醒，不打断当前工作。 |
| none | 不唤醒 Chat，仍记录入站事件。 |

飞书和 QQ 的默认顺序：明确 @ 机器人 → steer；机器人 1 小时内联系过此人 → remind；私聊或 24 小时内联系过的群成员 → queue；其他群消息 → none。最近发送记录在 `states/<chat-id>/recent-sends.json`。其他渠道的默认规则见对应 skill。

## 排查未送达

先在 `states/<chat-id>/messages.jsonl` 查事件的 peer、sender 和 delivery，再对照规则。这里包括 `delivery=none` 的入站原文；下次写入时会清除超过 24 小时的记录。
