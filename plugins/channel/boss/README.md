# Boss 直聘渠道

遵循与 bili、tieba 相同的 external channel 契约：账号配置、扫码登录、`verify`、
`_account`、标准 Worker、发送回执、`delivery.md` 和 24 小时消息归档。
Web 从 `plugin.json` 读取 `channel.login = "qr"` 和账号信息，**无需 Boss 专属前端代码**。

## 启用

1. 在运行 Multi-FreeHand 的机器安装 Chrome 或 Chromium。插件只用 Python 标准库，
   不依赖 dsh、Playwright，也不读取用户日常浏览器资料。
2. 在 Web 插件页添加 Boss 账号，扫码登录，完成手机确认，再点连接测试绑定 Chat。
3. 登录后标准 supervisor 自动发现账号并启动 Worker。默认每 60 秒轮询；
   首轮只记录各会话最新消息位置作为基线，不打开历史会话、不推送历史消息；后续仅在会话最新消息变化时打开该会话读取新消息。
   `poll.replayUnread: true` 可接收首次扫描中的未读消息。

示例配置：

```json
{
  "accounts": {
    "default": {
      "title": "Boss直聘",
      "headless": true,
      "timeoutMs": 12000,
      "poll": {"enabled": true, "intervalMs": 60000, "replayUnread": false},
      "safety": {"maxDailySends": 40, "minSendIntervalMs": 4000, "maxSendIntervalMs": 8000}
    }
  }
}
```

## Agent Skill

`skills/` 目录包含 `boss/SKILL.md`（渠道操作说明）和 `boss-risk-control/SKILL.md`（防风控与安全操作规范）。
创建 Boss Chat 时，这两个 skill 以及 `scripts/` 下的渠道脚本会一起复制到 Chat 的 `skills/`、`scripts/` 目录，
Agent 可直接读取并自由修改自己的副本；插件源仍保留在 `plugins/channel/boss/` 下随仓库更新，
之后修改插件不会覆盖已有 Chat。规范覆盖 code=36/安全验证处理、发送节奏与每日配额、
会话身份与回执核对、敏感话题人工接管和专用浏览器资料隔离。

Linux 自动查找 `google-chrome`、`chromium`、`chromium-browser`；macOS 支持标准
Chrome/Chromium 安装位置。其他安装位置配置 `browserPath`。浏览器须以支持其沙箱的普通用户运行。
无显示器服务器使用默认 `headless: true`。浏览器以普通桌面 Chrome 指纹启动（覆盖
HeadlessChrome UA 与自动化标记），仍可能触发平台风控；接口返回 `code=36`（账户异常行为）
或安全验证页时自动暂停该账号轮询，完成人工验证并成功执行 `verify` / `inbox` 后恢复。
平台要求人工验证时，在有桌面环境的机器将
`headless` 设为 `false`，运行 `browser-close` 后重开扫码登录，手动完成该账号浏览器中的验证。
无桌面环境可用 `verification-shot` 查看账号浏览器当前页面截图与文本，再用
`verification-click {"x":..,"y":..}` 转发点击并查看点击后的截图，完成验证后执行 `verify`。
插件不会绕过验证码。

每个账号使用私有目录 `states/plugins/boss/browser/<account>/profile`，
Chrome 的调试端口仅绑定回环地址。目录权限 0700；扫码 session 文件 0600。
Cookie 留在浏览器资料中；标准 credential 只保存 `provider: browser-cdp-v1` 和显示名，
用于 Worker 的账号发现。资料目录应当按登录凭证保护，迁移账号需同时迁移它。
`browser-close` 关闭该账号浏览器、保留资料；删除账号配置不会自动销毁浏览器资料。

## 渠道脚本

下面各脚本都支持 `account`（省略时使用绑定账号或 `default`）；扫码登录由 Web 运行时处理。

```bash
python3 agents/<chat-id>/scripts/boss_verify.py '{"account":"default"}'
python3 agents/<chat-id>/scripts/boss_inbox.py '{"account":"default","page":1}'
python3 agents/<chat-id>/scripts/boss_thread.py '{"account":"default","target":"dm:bossId:jobId"}'
python3 agents/<chat-id>/scripts/boss_send.py '{"account":"default","target":"dm:bossId:jobId","text":"您好","idempotencyKey":"reply-001"}'
python3 agents/<chat-id>/scripts/boss_sync.py '{"account":"default"}'
python3 agents/<chat-id>/scripts/boss_browser_close.py '{"account":"default"}'
python3 agents/<chat-id>/scripts/boss_verification_shot.py '{"account":"default"}'
python3 agents/<chat-id>/scripts/boss_verification_click.py '{"account":"default","x":640,"y":420}'
```

`inbox` 返回可直接使用的 `target`，其组成 ID 使用 URL 编码。读取和发送必须使用稳定的
Boss ID + 职位 ID；姓名、公司名、列表下标不会用来选择收件人。页面 DOM/Vue 数据无法唯一
映射到该身份时明确报错，避免同名 HR 或异步会话切换造成错发。
`thread` 读取当前页面已加载的消息，不承诺完整历史；平台未向页面暴露稳定消息 ID 时停止同步，
不会拿文本和时间生成假消息 ID。Worker 每轮推进一个收件箱分页，完成后回到第一页。
页面未加载的侧栏会话会明确报错，因此超大/虚拟滚动列表需要先在该账号浏览器加载目标会话。

只支持文本发送；图片、附件、简历提交和投递职位不在渠道消息契约内。
发送采用共享 `send_receipt` 契约：只有出现新的平台消息 ID 和明确成功状态才返回成功；
点击发送按钮或本地乐观回显不算成功。页面没有明确成功状态时返回 `sent: "unknown"`，
即使消息可能已经送达，也不会重复点击。
同一账号的 `idempotencyKey` 可重放已有回执；不同账号互不干扰。

发送侧由插件强制执行风控策略：每账号每日默认最多 40 条（硬顶 80），两次确认成功发送之间
按 `safety.minSendIntervalMs`–`safety.maxSendIntervalMs` 随机冷却（默认 4–8 秒），过快或
达到每日上限时直接返回错误。出站文本命中面试、薪资、隐私联系方式、合同/排班、拒绝等
敏感话题时，必须由人工接管后显式传入 `confirmSensitive: true`；入站 HR 消息和 `thread`
结果命中同一规则时会附带 `sensitiveTopic` 标记，便于 Chat 识别并交给人工。

## 收件、归档和恢复

新入站消息默认 `queue` 到绑定 Chat，自己的消息和系统通知不触发 Agent。
规则文件是 Chat agent 文件夹下的 `delivery.md`：

```markdown
| peer | sender | mode |
| --- | --- | --- |
| dm:bossId:jobId | bossId | remind |
```

支持 `steer`、`remind`、`queue`、`none`；规则优先于默认值。
原始消息（包括 `none`）归档到 `states/<chat-id>/messages.jsonl`，
写入时清理超过 24 小时的记录。轮询使用平台消息 ID 去重，保留最近 10000 个已观察 ID；
这不是全量历史镜像或离线消息补偿服务。

发送/入站投递前持久化 pending 标记。进程中断或 Router 未返回明确回执时，
该账号对应方向暂停，其他账号不受影响。人工检查实际 Boss 会话及绑定 Chat 后可执行：

```bash
python3 agents/<chat-id>/scripts/boss_resume.py '{"account":"default","acknowledgeUnknown":true}'
```

恢复会跳过不确定的旧入站消息，不重试旧发送；若需补发，用新的显式请求。
普通网络错误、扫码进行中、登录过期会记录 Worker 错误并指数退避重试；连续 3 次失败后
该账号暂停轮询，检查后执行一次成功的 `verify` 或 `inbox` 自动恢复。
暂停期间 Worker 仍响应发送任务和恢复后的轮询。扫码期间不会让 Worker 导航走登录页。

## 兼容原快照模式

保留 `preview {snapshot:{items:[...]}}`、`import {snapshot,select:{selectionKey}}`。
导入内容仍标明“快照”，没有平台发送能力，不与真实消息混淆。
已有 `providerCommand` 账号继续使用原本地 JSON provider 协议，凭证
`provider: local-json-v1`；该模式只在显式 `poll.enabled: true` 时启动收件，禁止发送。
移除 `providerCommand` 并扫码后切换到浏览器渠道。

## 参考与验证范围

参考 `dsh-boss-job@0.8.1` 的 Chrome/CDP 思路、登录路径、站内会话列表接口和选择器，
没有运行其插件，也没有依赖其按姓名/下标发送的实现。
本地测试覆盖真正 Chrome 中的扫码截图、会话复用、同名隔离、发送确认/不确定回执、
旧消息切换竞态，以及渠道层的基线、分页、去重、投递、暂停恢复和现有快照兼容性。
测试平台页面为受控 fixture。Boss 登录后的真实 DOM、风控及发送成功状态仍需使用账号联调；
平台改版后适配器可能明确拒绝读取/发送，不能把本地测试当作线上验收。
