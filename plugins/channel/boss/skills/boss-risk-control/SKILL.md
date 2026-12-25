---
name: boss-risk-control
description: 处理 Boss 账号暂停、安全验证、未知发送回执、发送限额或敏感招聘话题时使用。
---

# Boss 直聘：何时停止，如何恢复

| 信号 | 下一步 |
|---|---|
| `code=36`、安全验证页、账号异常或登录失效 | 停止收取和发送，请用户在本账号的专用浏览器内完成验证或扫码。不要反复运行 `verify` 或 `sync`。 |
| 点击发送后超时、没有 messageId 或返回 `sent="unknown"` | 打开原 `dm:<bossId>:<jobId>` 的 thread，核对最新消息；不要重发。人工确认后才可恢复。 |
| 频率或每日上限提示 | 停止本次发送，遵守插件冷却和账号额度。不要拆成多条消息试发。 |
| 面试时间、薪酬或 Offer、个人联系方式、身份信息、劳动条件、岗位关闭等敏感话题 | 把原问题交给用户。只有用户确认了具体回复，才可用 `confirmSensitive: true` 发送；不要替用户承诺或披露资料。 |

## 分清两种恢复

从实例 home 运行 `agents/<chat-id>/scripts/` 下的脚本，使用原账号。风控或连续轮询失败进入 blocked 后，先让用户处理原因，再运行一次 `boss_verify.py` 或 `boss_inbox.py`；成功后恢复轮询。使用渠道专用 Chrome profile，不读取或复制日常浏览器的 Cookie。无桌面时可用 `boss_verification_shot.py` 向用户展示页面，由用户判断并操作。切换浏览器模式先用 `boss_browser_close.py` 关闭原窗口。

未知回执需要**单独核对**。人工检查原会话后，用 `boss_resume.py '{"acknowledgeUnknown":true}'` 解除暂停；恢复不会重试旧消息。发送前重新核对目标和最新对话。
