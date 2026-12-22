---
name: boss
description: Boss 直聘渠道操作规范：登录验证、收件箱/会话读取、发送、同步、恢复、浏览器验证与快照导入；处理 Boss 收件、回复、同步或验证时使用。
---

# boss 渠道

渠道预置脚本已经复制到你的 `scripts/` 目录，对应实例路径是 `agents/<chat-id>/scripts/`（把 `<chat-id>` 替换成当前 Chat 的 id）。
在实例 home 目录（bash 当前目录）运行：

```bash
python3 agents/<chat-id>/scripts/boss_<operation>.py '<JSON arguments>'
```

普通对话回复继续使用 `message` 工具；处理 Boss 收件、回复或安全验证前，先阅读 `skills/boss-risk-control/SKILL.md`。
脚本参数是一个 JSON 对象，省略时默认为 `{}`，传 `-` 可从标准输入读取。输出为 JSON，错误写到 stderr 并以非零退出。
所有脚本都支持 `account`（省略时使用绑定账号或 `default`）。

## 脚本与操作

- `python3 agents/<chat-id>/scripts/boss_verify.py '{"account":"default"}'`
  验证浏览器中的登录态；成功后清除 blocked 并恢复轮询。
- `python3 agents/<chat-id>/scripts/boss_whoami.py '{"account":"default"}'`
  读取登录账号。
- `python3 agents/<chat-id>/scripts/boss_inbox.py '{"account":"default","page":1}'`
  读取会话列表及稳定 `target`，返回 `{items:[{target,...}],hasMore}`；`target` 形如 `dm:<bossId>:<jobId>`。
- `python3 agents/<chat-id>/scripts/boss_thread.py '{"account":"default","target":"dm:<bossId>:<jobId>"}'`
  读取指定 target 的最近消息；命中敏感话题的消息会带 `sensitiveTopic` 标记。
- `python3 agents/<chat-id>/scripts/boss_send.py '{"account":"default","target":"dm:<bossId>:<jobId>","text":"您好","idempotencyKey":"reply-001"}'`
  发送文本并返回标准渠道回执；只支持文本。敏感话题需人工确认后加 `confirmSensitive: true`。
  平台未明确确认时返回 `sent: "unknown"`，不要自动重试；先用 `thread` 核对实际会话。
- `python3 agents/<chat-id>/scripts/boss_sync.py '{"account":"default"}'`
  执行一次增量同步；首轮建立基线，`poll.replayUnread` 可开启旧消息回放。
- `python3 agents/<chat-id>/scripts/boss_resume.py '{"account":"default","acknowledgeUnknown":true}'`
  人工检查不确定回执后恢复轮询/发送；不会重试旧操作。
- `python3 agents/<chat-id>/scripts/boss_browser_close.py '{"account":"default"}'`
  关闭本账号独立浏览器，保留登录资料。
- `python3 agents/<chat-id>/scripts/boss_verification_shot.py '{"account":"default"}'`
  查看账号浏览器当前页面截图与文本，返回 `{url,title,text,verification,image}`。
- `python3 agents/<chat-id>/scripts/boss_verification_click.py '{"account":"default","x":640,"y":420}'`
  转发坐标点击并返回点击后的截图。
- `python3 agents/<chat-id>/scripts/boss_preview.py '{"snapshot":{"items":[...]}}'`
  预览 dsh-boss-job 收件 JSON 快照，不访问 Boss、不读文件。
- `python3 agents/<chat-id>/scripts/boss_import.py '{"snapshot":{...},"select":{"selectionKey":"..."}}'`
  导入明确选择的快照会话到绑定 Chat，标注为快照且无平台发送能力。

## 硬规则

- 必须使用稳定 `dm:<bossId>:<jobId>` 选择会话；不要按姓名、公司名或列表下标定位。
- 命中 code=36、安全验证页、登录态失效等信号时立即停止自动操作，通知用户人工验证；不要绕过验证码。
- 每账号发送配额和最小间隔由插件强制执行；发送结果不确定时先核对会话，确认前不要再次发送。
- 敏感话题必须由人工接管后显式传 `confirmSensitive: true`；不要替用户答应时间、透露薪资或交换联系方式。
- 普通对话回复使用 `message` 工具；`sync` / 入站投递和 `delivery.md` 规则见 `skills/boss-risk-control/SKILL.md`。
