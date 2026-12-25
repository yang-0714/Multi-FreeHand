---
name: tieba
description: 读取贴吧主题、楼中楼、@ 和私信，或按用户请求回复、签到和关注贴吧时使用。
---

# 贴吧阅读与回复

以下命令从实例 home 执行。`D` 指向本 Chat 的脚本目录；脚本接收一个 JSON 对象，可传 `-` 从标准输入读取。省略 `account` 时使用绑定账号。

```bash
D="agents/${MULTI_FREEHAND_AGENT#agent:}/scripts"
python3 "$D/tieba_list.py" '{"kw":"吧名","pn":0}'
python3 "$D/tieba_thread.py" '{"tid":"主题ID","pn":1}'
python3 "$D/tieba_subs.py" '{"tid":"主题ID","pid":"楼层ID","pn":1}'
```

`list` 查吧内主题；`thread` 逐页读楼层；`hot` 查热评；`subs` 读指定楼层的楼中楼。保留返回的 tid 和 pid，楼层序号不能代替 pid。`mentions` 查 @，`dms` 可按 `lastMsgId` 增量读私信。只读任务到此结束。`sign` 和 `follow` 都会改变账号状态，分别用于签到和关注/取消关注。

## 选择回复位置

用 `message` 回复入站 source；主动发送时，`target` 取下列 peer，正文为 1–400 字符的 `text`。

| peer | 实际动作 |
|---|---|
| `thread:<tid>` | 在主题下新发一楼 |
| `floor:<tid>:<pid>` | 在指定楼层下发楼中楼 |
| `floor:<tid>:<pid>:<subPid>` | 回某一条楼中楼 |
| `mention:<tid>:<pid>` | 按原 @ 通知定位回复位置 |
| `dm:<uid>` 或 UID | 私信，不会发到帖子 |

`sent=false` 表示未发出，`sent="unknown"` 时先核对帖子或私信。遇到百度安全验证时停止，等 `states/plugins/tieba/cooldown.json` 中的冷却结束；`breakerMinutes` 控制冷却，`requestGapMs` 控制请求间隔。

## 登录与入站

`whoami` 查身份，`verify` 查登录态；需要登录时由用户通过 `login-start`、`login-poll` 扫码。账号资料在 `states/plugins/tieba/accounts/<account>.json`。私信连接使用配置的 `imURL`（默认 `ws://im.tieba.baidu.com:8000`），需要 `openssl`。

worker 分别维护 @ 和私信游标；首轮只建基线，除非设置 `poll.replayUnread`。默认被 @ 的吧已关注 → `remind`，其他 @ → `queue`。私信（`scope="dm"`）默认 `queue`。关注吧缓存为 `states/<chat-id>/followings.json`，最多每天刷新一次；发送记录见 `states/<chat-id>/recent-sends.json`。私信的 raw 为规范化消息（id、type、text、time、sender）。

投递覆盖和归档规则见 `agents/shared/skills/channel-delivery/SKILL.md`。
