---
name: github
description: 处理 GitHub 通知、读取 Issue 或 PR、回复普通评论或行内评审评论，以及核对账号权限时使用。
---

# GitHub 通知与评论

**先确定评论落点。** Issue 或 PR 的主讨论区用 `issue:<owner>/<repo>#<number>`；回复某条行内评审评论用 `review:<owner>/<repo>#<number>:<comment_id>`。收到通知后用 `message` 回复其完整 source，可以保留原讨论位置。

以下命令从实例 home 执行。`D` 指向本 Chat 的脚本目录；脚本接收一个 JSON 对象，可传 `-` 从标准输入读取。省略 `account` 时使用绑定账号。

```bash
D="agents/${MULTI_FREEHAND_AGENT#agent:}/scripts"
python3 "$D/github_list.py" '{"participating":true,"perPage":20}'
python3 "$D/github_thread.py" '{"target":"issue:octocat/Hello-World#7"}'
```

`list` 列通知，默认只列未读，可用 `all`、`since`、`page` 筛选或翻页。`thread` 返回标题、正文、评论，行内目标还返回 reviewComment。`send` 接受上述目标与 1–65536 字符的 `text`。检查回执：`sent=false` 表示未发布，`sent="unknown"` 表示结果未确认，先读讨论再决定下一步。

## 账号和轮询

`whoami` 验证当前身份；`verify` 另外检查通知权限。通知接口需要带 notifications 或 repo 权限的 classic personal access token，不支持 fine-grained token。凭据在 `states/plugins/github/accounts/<account>.json`。遇到 429 或耗尽配额的 403，等待 `states/plugins/github/cooldown.json` 记录的冷却结束。

`poll` 执行一次增量同步；通常由 worker 定时执行。首轮建立基线，除非设置 `poll.replayUnread`。轮询遵守 `X-Poll-Interval`，用 `If-Modified-Since` 查询变化；不会把平台通知标为已读。通知缺失时检查账号配置的仓库、原因和机器人过滤条件。

peer 填上述讨论地址，sender 填 GitHub login。默认关注的人 → `remind`，其他人 → `queue`。关注列表缓存在 `states/<chat-id>/followings.json`，最多每天刷新一次。

投递覆盖和归档规则见 `agents/shared/skills/channel-delivery/SKILL.md`。
