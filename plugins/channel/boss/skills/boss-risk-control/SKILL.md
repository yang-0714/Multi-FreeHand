---
name: boss-risk-control
description: Boss 直聘渠道的防风控与安全操作规范：code=36/安全验证页处理、暂停与恢复、发送节奏与每日配额、会话身份与回执核对、敏感话题人工接管、专用浏览器资料隔离。处理 Boss 收件、回复或 verify 报错时先读本 skill。
---

# Boss 直聘渠道防风控规范

本 skill 用于 Boss 渠道的收件、读会话、回复、登录与风控恢复。目标：降低触发 Boss 风控（code=36、安全验证页、频繁操作）的概率，并在命中时立即停下等待人工处理。

## 硬规则

1. **风控优先，命中即停**
   - 出现以下任一信号，立即停止自动轮询和发送，不要反复调用 `verify` / `inbox` 刷请求：
     - 接口返回 `code=36` 或 `您的账户存在异常行为`
     - 页面跳转到 `/web/passport/zp/verify.html`（标题“安全验证 - BOSS直聘”）
     - 页面文案包含 `安全验证`、`请完成验证`、`验证身份`、`滑块验证`、`账号异常`、`操作过于频繁`、`行为异常`、`今日沟通...上限`
     - 登录态失效：`.header-login-btn` 可见、缺少 `wt2` cookie、跳转 `/web/user/`
   - 命中后先通知用户人工完成验证。Worker 会自动进入 `paused/blocked`，后续轮询只读本地状态，不再访问 Boss。
   - 人工验证完成后，执行一次 `verify` 或 `inbox`；成功后会自动清除暂停并恢复轮询。不要绕过暂停状态强行 `sync`。

2. **发送节奏与每日配额**
   - 插件代码强制每账号每日默认最多 40 条（硬顶 80），两次确认成功发送之间按 4–8 秒随机冷却；收到 `Boss 每日发送已达上限` 或 `Boss 发送过于频繁` 时停止重试并告知用户，等待后再发。
   - 能合并成一条就合并，不要连续发多条短消息试探。
   - 发送前确认目标为 `dm:<bossId>:<jobId>`，并核对 `thread` 的最新消息；不要按姓名、公司或列表下标定位。
   - `send` 返回不确定结果（`clicked: true` 但无 `messageId`，或超时）时，先 `thread` 核对是否已送达；确认前不要再次发送，也不要自动重试。需要继续时由人工检查后执行 `resume {acknowledgeUnknown: true}`。

3. **敏感话题人工接管**
   - 入站 HR 消息或 `thread` 结果带有 `sensitiveTopic` 标记时，先不直接回复，记录并交给用户确认。
   - 以下内容由插件确定性分类：面试邀约/时间安排、具体薪资/Offer/年包/底薪/提成/流水、微信/手机号/身份证/婚育/背调、单休/大小周/加班/出差/驻场/外包合同/试用期打折、明确不合适/已招满/岗位关闭。
   - 出站文本命中上述敏感话题时，插件会拒绝发送；人工确认并接管后，显式传入 `confirmSensitive: true` 才能发送。不要替用户答应时间、透露薪资或交换联系方式。

4. **登录与浏览器资料**
   - 只使用插件管理的专用 Chrome profile；不要读取、复制或导出用户日常浏览器的 cookie。
   - 需要人工验证码或扫码时，在有桌面环境的机器把账号 `headless` 设为 `false`，执行 `browser-close` 后重新 `login-start` / `login-poll`，由用户在浏览器窗口完成。
   - 无桌面环境（如 abox headless）需要在该账号浏览器内完成验证时，先用 `verification-shot` 查看当前页面截图与文本，再用 `verification-click {x,y}` 转发点击并查看返回截图；完成后执行 `verify`。
   - 插件不会绕过验证码；遇到验证页就交给人工。

5. **轮询与同步**
   - Worker 仅在会话最新消息变化时打开会话；未变化的会话不会重复读取。
   - 首轮基线只记录最新消息位置；需要回放未读时由账号配置 `poll.replayUnread` 显式开启。
   - 普通轮询失败会指数退避；连续 3 次失败后账号自动暂停并进入 `blocked`，检查后执行一次成功的 `verify` 或 `inbox` 恢复。
   - 不要直接调用 `dsh` / `dsh-boss-job` / `boss-job` 命令；Boss 插件会拒绝这些调用。

## 常用操作

```bash
# 查看账号登录态；成功后清除 blocked 并恢复轮询
python3 agents/<chat-id>/scripts/boss_verify.py '{"account":"account1"}'

# 查看收件箱与会话
python3 agents/<chat-id>/scripts/boss_inbox.py '{"account":"account1","page":1}'
python3 agents/<chat-id>/scripts/boss_thread.py '{"account":"account1","target":"dm:<bossId>:<jobId>"}'

# 发送文本（单条，支持 idempotencyKey；敏感话题需人工确认后加 confirmSensitive）
python3 agents/<chat-id>/scripts/boss_send.py '{"account":"account1","target":"dm:<bossId>:<jobId>","text":"...","idempotencyKey":"reply-001"}'

# 无桌面环境查看/操作账号浏览器中的安全验证页
python3 agents/<chat-id>/scripts/boss_verification_shot.py '{"account":"account1"}'
python3 agents/<chat-id>/scripts/boss_verification_click.py '{"account":"account1","x":640,"y":420}'

# 发送结果不确定、人工核对会话后恢复
python3 agents/<chat-id>/scripts/boss_resume.py '{"account":"account1","acknowledgeUnknown":true}'
```

## 与 dsh-boss-job 对齐的参考参数

- 详情/列表类操作间隔 2.5–4.5 秒，打招呼 8–15 秒，回复 4–8 秒。
- 每日回复上限默认 40（硬顶 80），打招呼默认 30（硬顶 50）。
- 连续 3 个会话或页面加载失败视为疑似风控，停止本轮并告知用户。
- 写操作先预演、显式确认后执行，并保留发送记录。

> 本 skill 提供操作规范。插件代码已强制执行 code=36/验证页/登录态检测、风控自动暂停、发送回执不确定保护、每日发送配额与随机发送间隔、出站敏感话题确认、入站敏感话题标记、连续轮询失败退避/暂停、仅变化会话打开与专用浏览器隔离；敏感话题的最终决策和 `confirmSensitive` 确认由 Agent 与用户按本规范完成。
