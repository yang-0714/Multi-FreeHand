---
name: bili
description: 处理 B 站私信、视频或动态评论、增量收件、账号验证及 B 站内容查询时使用。
---

# B 站私信与评论

**先分清私信和公开评论。** 普通回复用 `message`，将入站 source 原样作为目标。另选目标时，根据要做的事构造 peer：

| 落点 | peer | 内容 |
|---|---|---|
| 私信 | 用户 UID | `text`、`image` 或两者；图片用 B 站托管地址。 |
| 视频评论 | `comment:<video>` | 文本；video 可用 BVID、av ID 或数字 aid。 |
| 回复评论 | `comment:<video>:<root>[:<parent>]` | root 是根评论；回复子评论时保留 parent。 |
| 动态等资源 | `comment:<kind>:<id>[:<root>[:<parent>]]` | 保留原资源类型，如 `dynamic` 或 `article`。 |

检查 `send` 回执。脚本退出 0 仍可能返回 `sent=false` 或 `sent="unknown"`；多段查看 `parts`。评论仅自己可见时会暂停评论写入，不能报为公开送达，也不要立即重发。

## 账号与查询

以下命令从实例 home 执行。`D` 指向本 Chat 的脚本目录；脚本接收一个 JSON 对象，可传 `-` 从标准输入读取。省略 `account` 时使用绑定账号。

```bash
D="agents/${MULTI_FREEHAND_AGENT#agent:}/scripts"
python3 "$D/bili_verify.py" '{}'
bili --help
bili-python -c 'import asyncio; from bili_auth import credential; from bilibili_api import user; print(asyncio.run(user.get_self_info(credential())).get("name"))'
```

查询可用配置的 bilibili-cli（默认命令 `bili`）或绑定账号的 `bili-python`。扫码用 `login-start`、`login-poll`；凭据如 `sessdata` 保存在 `states/plugins/bili/accounts/<account>.json`。接口地址 `apiURL` 等在插件账号配置里。

## 收件与投递

`poll` 同步私信、评论回复和 @（msgfeed/reply、msgfeed/at）；默认首轮只建游标，`poll.replayUnread` 才回放未读。worker 已在轮询时，普通读消息无需另开监听。

peer 填私信 UID 或评论地址，sender 填发送者 UID。默认关注的人 → `remind`，其他人 → `queue`；关注缓存见 `states/<chat-id>/followings.json`。

投递覆盖和归档规则见 `agents/shared/skills/channel-delivery/SKILL.md`。
