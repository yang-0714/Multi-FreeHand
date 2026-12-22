# GitHub 插件

Multi-FreeHand 的 GitHub 渠道插件。插件通过 GitHub REST API 校验 classic Personal Access Token（PAT）、读取/轮询 Issue 与 Pull Request 通知、读取会话评论、在 Issue/PR 下发表评论或回复 PR 行内 Review 评论，并将增量通知投递到绑定 Chat。操作说明与脚本见 `skills/github/SKILL.md`（创建 Chat 时复制到 Chat 的 `skills/` 与 `scripts/`），账号配置见 [config.schema.json](config.schema.json)。

运行环境要求 Python 3.10+，只使用 Python 标准库，不需要安装 `gh`、`curl` 或第三方包。

## 配置

配置文件：`states/plugins/github/config.json`

```json
{
  "accounts": {
    "default": {
      "title": "GitHub:octocat",
      "apiURL": "https://api.github.com",
      "poll": {
        "enabled": true,
        "intervalMs": 60000,
        "replayUnread": false,
        "requestTimeoutS": 20,
        "reasons": ["mention", "team_mention", "review_requested", "assign", "comment", "author"],
        "repos": [],
        "ignoreBots": true
      }
    }
  }
}
```

- `apiURL`：GitHub REST API 地址，默认 `https://api.github.com`；GitHub Enterprise 可改为对应地址。
- `poll.enabled`：是否启用通知轮询，默认 `true`。
- `poll.intervalMs`：轮询间隔（毫秒），默认 `60000`；实际等待还会尊重 GitHub 返回的 `X-Poll-Interval`。
- `poll.replayUnread`：首次轮询是否纳入当前未读通知，默认 `false`（首次只建立基线，不重放旧通知）。
- `poll.requestTimeoutS`：单次请求上限（秒），默认 `20`，范围 1-22。
- `poll.reasons`：纳入通知的 reason 集合，默认 `mention`、`team_mention`、`review_requested`、`assign`、`comment`、`author`；留空数组表示全部。
- `poll.repos`：仓库白名单（`owner/name`），默认空数组表示所有仓库。
- `poll.ignoreBots`：忽略 Bot 账号的通知，默认 `true`。

## 授权

推荐在 Web 的 GitHub 账号弹窗里填写 **classic Personal Access Token**，或点击“创建 GitHub Token”打开带 scope 的创建页面：

创建页面：<https://github.com/settings/tokens/new?scopes=notifications,repo>

- `notifications`：读取 Notifications API；
- `repo`：访问私有仓库并发表评论（仅公开仓库时可换成 `public_repo`）。

> GitHub Notifications API 只支持 classic PAT（需要 `notifications` 或 `repo` scope），**不支持 fine-grained PAT**。如果粘贴 fine-grained token，`verify` / 轮询会提示需要 classic PAT；插件仍不打印 token。

凭证保存在：

```text
<home>/states/plugins/github/accounts/<account>.json   (0600)
```

字段：`token`、`login`、`uid`、`name`、`scopes`、`verified_at`。token 只用于内存中的 `Authorization: Bearer` 请求头，不会写入日志、prompt、命令行参数或错误信息；`verify` 会把登录名缓存到凭证，供 Web 账号卡片显示为“当前登录”。

执行校验：

```bash
python3 agents/<chat-id>/scripts/github_verify.py '{"account":"default"}'
```

`verify` 会调用 `GET /user`，再调用一次 `GET /notifications?per_page=1` 确认 Notifications API 可访问；失败时返回明确错误。

## 使用

### 渠道脚本

```bash
cat agents/<chat-id>/skills/github/SKILL.md
python3 agents/<chat-id>/scripts/github_whoami.py '{"account":"default"}'
python3 agents/<chat-id>/scripts/github_verify.py '{"account":"default"}'
python3 agents/<chat-id>/scripts/github_list.py '{}'
python3 agents/<chat-id>/scripts/github_thread.py '{"target":"issue:octocat/Hello-World#7"}'
python3 agents/<chat-id>/scripts/github_poll.py '{}'
```

- `whoami`：实时调用 `GET /user`，返回 `loggedIn`、`login`、`uid`、`name`、`scopes`。
- `verify`：校验 token 与 Notifications API 访问，并缓存登录名。
- `list`：列出通知线程摘要（`all?`、`participating?`、`since?`、`page?`、`perPage?`）。
- `thread`：读取 Issue/PR 基本信息与会话评论，支持：
  - `issue:<owner>/<repo>#<number>`
  - `review:<owner>/<repo>#<number>:<comment_id>`（额外读取该条 Review 评论）
  - `<owner>/<repo>#<number>`
- `poll`：执行一次增量通知轮询，用于手动调试；worker 会在后台按配置轮询。
- `send`：发送评论。

### 发送 `send`

支持纯文本（最多 65536 字符）：

| target | 动作 |
| --- | --- |
| `issue:<owner>/<repo>#<number>` | 在 Issue 或 Pull Request 会话中发表评论（`POST /repos/{owner}/{repo}/issues/{number}/comments`） |
| `review:<owner>/<repo>#<number>:<comment_id>` | 回复 PR 行内 Review 评论（`POST /repos/{owner}/{repo}/pulls/{number}/comments/{comment_id}/replies`） |

```bash
python3 agents/<chat-id>/scripts/github_send.py '{"target":"issue:octocat/Hello-World#7","text":"hello"}'
python3 agents/<chat-id>/scripts/github_send.py '{"target":"review:octocat/Hello-World#7:55","text":"thanks"}'
```

返回统一回执：

```json
{"account": "default", "target": "issue:octocat/Hello-World#7", "text": "hello", "turn": null,
 "at": 1790000000000, "sent": true, "messageId": "9001", "result": {"messageId": "9001", "id": 9001, "url": "..."}}
```

- `sent=true`：平台已创建评论并返回评论 ID。
- `sent=false`：确定未发出（参数校验、熔断/冷却、4xx 权限或校验失败）。
- `sent="unknown"`：传输失败或服务端 5xx，结果未确认，**不会自动重试**。

平台返回 4xx 时直接判 `sent=false`；传输失败或服务端 5xx 判 `sent="unknown"`。只有限流响应（429，或带限流头的 403）会按 `Retry-After` / `X-RateLimit-Reset` 写入 `states/plugins/github/cooldown.json`；冷却期间所有请求直接拒绝，避免继续打 GitHub API。

### 通知轮询与收信

worker 按 `poll.intervalMs` 调用 `GET /notifications`：

- 请求带 `all=true` 与 `since`（带 60 秒重叠并由已见事件 ID 去重），首次基线请求 `all=true` 但只记录游标；`replayUnread=true` 时首次请求未读列表并投递。
- 使用 `If-Modified-Since` / `Last-Modified` 处理 `304 Not Modified`；尊重 `X-Poll-Interval`；分页上限 5 页（每页 50 条）。
- 只处理 `subject.type` 为 `Issue` / `PullRequest` 的线程；默认过滤自身操作、Bot（`ignoreBots`）和配置外的 reason / 仓库。
- 事件 `id`：`<thread_id>:issue_comment:<comment_id>`、`<thread_id>:review_comment:<comment_id>`、`<thread_id>:review:<review_id>` 或 `<thread_id>:subject:<updated_at>`。
- 事件 `peer`：
  - 行内 Review 评论 → `review:<owner>/<repo>#<number>:<comment_id>`
  - Issue/PR 会话评论、Review 总评或仅主题通知 → `issue:<owner>/<repo>#<number>`
- 事件 `sender`：最新评论/Review 的作者 login；`review_requested` / `assign` 等没有明确 actor 的主题事件为空字符串。
- 事件 `scope`：`issue` 或 `review`。
- 不自动把 GitHub 通知标为已读。

### 普通消息投递（对照 bili 规则）

要改变某条对话里某位发信人的投递方式，编辑绑定 Chat 的 agent 文件夹（`current.md` 同目录）下的 `delivery.md`。文件是一张 Markdown 表格，三列依次是 peer、发信人 GitHub login 和投递方式：

```markdown
| peer | sender | mode |
| --- | --- | --- |
| issue:octocat/Hello-World#7 | octocat | remind |
| review:octocat/Hello-World#7:55 | alice | steer |
```

名单优先：`steer` 在运行中的下一步插入消息；`remind` 入队并在 Chat 忙时提醒有待处理消息；`queue` 安静入队；`none` 不入队、不唤醒。

名单中没有的发信人按是否被当前账号关注决定默认投递：发信人在账号的关注列表中（`GET /user/following`）默认走 `remind`，其他默认走 `queue`。插件将关注列表保存为 `states/<id>/followings.json`，每 24 小时最多刷新一次；刷新失败时保留旧副本并在 1 小时后重试。尚未绑定 Chat 时未配置发信人按 `queue` 投递且不刷新关注列表。`agents/<id>/delivery.md` 由核心在创建 Chat 时生成，新建时只有表头；修改从下一条通知生效，删除对应行即恢复默认规则。

与 bili 一致，本插件不使用 `recent-sends.json`。

### 入站归档

每条原始入站通知（包括 `delivery=none`）都会以一行 JSON 追加到绑定 Chat 状态目录下的 `states/<id>/messages.jsonl`，字段为 `at`、`account`、`id`、`peer`、`sender`、`scope`、`delivery`、`raw`；`raw` 是归一化后的 GitHub 事件对象（含 `threadId`、`reason`、`type`、`repo`、`number`、`title`、`body`、`url`、`createdAt`、`updatedAt`，Review 评论还带 `commentId`、`path`、`line`）。只保留最近 24 小时。

在 Chat 里回复收到的通知时，直接使用该对话的频道地址 `channel:github:<account>:<peer>` 即可；要评论到其他 Issue/PR 或 Review 评论，显式使用上表的 target。

## 限流与安全

- 每次请求前检查 `states/plugins/github/cooldown.json`；遇到 `429` 或带限流头的 `403` 时根据 `Retry-After` / `X-RateLimit-Reset` 记录冷却时间（默认 60 秒），期间不发起新请求（包括 `send`）。
- `401` 提示 token 无效/过期；`403` 非限流提示权限不足或 classic PAT scope 问题。
- token 只存在 0600 凭证文件和请求头里；`whoami` / `verify` / 错误信息都不会返回 token。
- 测试离线运行，使用本地 mock HTTP 服务器，不会访问真实 GitHub。
