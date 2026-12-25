---
name: boss
description: 查看 Boss 直聘收件箱和会话、回复招聘消息、同步账号或导入离线快照时使用。
---

# Boss 直聘：从收件箱到回复

先读同级技能 `../boss-risk-control/SKILL.md`，尤其是回执未知和敏感话题的处理。普通回复用 `message` 发到入站 source；只支持文本。

## 查找会话

在实例 home 执行。省略 `account` 时使用绑定账号；脚本接收 JSON，传 `-` 可从标准输入读取。

```bash
D="agents/${MULTI_FREEHAND_AGENT#agent:}/scripts"
python3 "$D/boss_whoami.py" '{}'
python3 "$D/boss_inbox.py" '{"page":1}'
python3 "$D/boss_thread.py" '{"target":"dm:<bossId>:<jobId>"}'
```

从 inbox 的 `items[].target` 复制地址，`hasMore` 为真时可翻页。姓名、公司和列表序号都不能唯一标识职位会话。读 thread 的最新消息，核对职位和对方的问题；遇到 `sensitiveTopic` 交给用户决定。

## 发送、同步和快照

- 发一条文本后以 `sent` 为准。通过 `boss_send.py` 发送时传 `target`、`text`，可用稳定的 `idempotencyKey` 标识同一次发送。已经用 `message` 发送时，无需再调脚本。
- `boss_sync.py` 增量收件，首次只建基线；回放旧未读由账号配置 `poll.replayUnread` 控制。`boss_verify.py` 检查登录态。
- 离线快照用 `boss_preview.py` 传 `snapshot` 预览，再用 `boss_import.py` 传同一份快照及用户选定的 `select.selectionKey`。导入的是参考记录，不会因此获得向该快照会话发送的能力。
