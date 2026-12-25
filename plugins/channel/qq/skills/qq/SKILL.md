---
name: qq
description: 在 QQ Chat 中发送消息或媒体、查询用户及群成员、撤回机器人消息或检查入站投递时使用。
---

# QQ 消息与群成员

普通回复用 `message`，目标沿用入站 `channel:qq:<account>:<peer>`。用户 openid 对应 `scope=user`，群 openid 对应 `scope=group`；新目标请明确 scope。被动回复的 `replyTo` 填入站 msg_id，序号由插件生成。

## 选择操作

以下命令从实例 home 执行。`D` 指向本 Chat 的脚本目录；脚本接收一个 JSON 对象，可传 `-` 从标准输入读取。省略 `account` 时使用绑定账号。

```bash
D="agents/${MULTI_FREEHAND_AGENT#agent:}/scripts"
python3 "$D/qq_verify.py" '{}'
python3 "$D/qq_members.py" '{"target":"群openid","limit":50}'
```

| 任务 | 脚本操作和参数 |
|---|---|
| 查身份 | `bot` 查机器人；`user`、`group` 的 `target` 为对应 openid。 |
| 查群成员 | `members` 用 `after` 续页；`member` 传群 `target` 和成员 `user`。 |
| 发消息 | `send` 需要 `target`，可组合 text、image、video、audio、file、fileInfo，按此顺序分别发送。URL 上传可带 `fileName`。 |
| 复用媒体 | `upload` 传 `target`、`fileType` 和 `url` 或 `fileData`，只上传；`media` 用上传结果的 `file_info` 作 `fileInfo` 发送。 |
| 撤回 | `recall` 传原会话的 `target`、`scope` 和机器人回执中的 `messageId`。 |

脚本名为 `qq_<操作>.py`。发送脚本退出 0 表示拿到了回执；检查 `sent` 和多段回执的 `parts`。遇到 `unknown`，先核实送达情况。

## 入站投递

群聊按群 openid 和成员 openid 匹配，私聊两列都填用户 openid。

投递覆盖和归档规则见 `agents/shared/skills/channel-delivery/SKILL.md`。
