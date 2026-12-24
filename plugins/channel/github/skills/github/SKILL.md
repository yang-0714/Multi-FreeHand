---
name: github
description: GitHub 渠道操作规范：Token 验证、通知、Issue/PR 评论与轮询；处理 GitHub 通知、Issue/PR 评论或账号验证时使用。
---

# github 渠道

渠道预置脚本已经复制到你的 `scripts/` 目录，对应实例路径是 `agents/<chat-id>/scripts/`（把 `<chat-id>` 替换成当前 Chat 的 id）。
在实例 home 目录（bash 当前目录）运行：

```bash
python3 agents/<chat-id>/scripts/github_<operation>.py '<JSON arguments>'
```

普通对话回复继续使用 `message` 工具；下面的脚本用于查询、媒体、验证等辅助操作。
脚本参数是一个 JSON 对象，省略时默认为 `{}`，传 `-` 可从标准输入读取。输出为 JSON，错误写到 stderr 并以非零退出。

Operation details:
  Common:
    Each script takes one JSON object argument (pass "-" to read from stdin). Output is JSON on stdout; errors go to stderr
    with exit 1. account? defaults to the current Chat's account on github, otherwise "default".
    Requests go to apiURL (default https://api.github.com) with the stored token only in the Authorization
    header. The token is never placed in logs, prompts, process arguments, or error text.
    Credentials live in states/plugins/github/accounts/<account>.json (0600):
    {token, login?, uid?, name?, scopes?, verified_at?}.
    Rate limit responses (HTTP 429 or 403 with Retry-After / x-ratelimit-remaining: 0) trip a persistent
    cooldown stored in states/plugins/github/cooldown.json; requests (including sends) are refused
    until it expires.

  send
    Post a comment as the signed-in GitHub account. Text is required, supports text only, and is limited to
    65536 characters.
    args:
      target   string (required) - one of:
               issue:<owner>/<repo>#<number>          comment in an issue or pull request conversation
                                                     (POST /repos/{owner}/{repo}/issues/{number}/comments);
               review:<owner>/<repo>#<number>:<comment_id>  reply to an inline pull request review comment
                                                     (POST /repos/{owner}/{repo}/pulls/{number}/comments/{comment_id}/replies).
               A channel address "channel:github:<account>:<target>" is also accepted; its peer is used.
      text     string (required) - comment body, 1-65536 characters.
      idempotencyKey? string - replay protection handled by the send contract.
    returns receipt JSON:
      {"account", "target", "text", "turn", "at", "sent": true|false|"unknown", "messageId"?, "result"?,
       "error"?}. sent=false means definitely not posted (validation, cooldown, or platform 4xx rejection);
      sent="unknown" means the outcome is unconfirmed after a transport failure or server error and is never
      retried automatically. The script still exits 0 for a receipt, so always inspect sent.
    example: python3 agents/<chat-id>/scripts/github_send.py '{"target":"issue:octocat/Hello-World#7","text":"hello"}'
    example: python3 agents/<chat-id>/scripts/github_send.py '{"target":"review:octocat/Hello-World#7:55","text":"hello"}'

  whoami
    Check the stored token live with GET /user.
    returns {"account", "loggedIn": true, "login", "uid", "name", "scopes"} or
    {"account", "loggedIn": false, "error"?}.

  verify
    Verify the stored token with GET /user and GET /notifications?per_page=1, then cache login/uid/name/scopes
    for the Web account hint. The Notifications API requires a classic personal access token with the
    notifications or repo scope; fine-grained personal access tokens are not supported by that endpoint and
    fail with a clear error. args: {"account?": "..."}.
    returns {"ok": true, "account", "login", "uid", "name", "scopes"}.

  list
    List recent GitHub notification threads without enriching them.
    args: all? (boolean, default false, include read notifications), participating? (boolean, default false),
    since? (ISO 8601 timestamp), page? (default 1, >=1), perPage? (default 50, 1-50).
    returns {"account", "count", "threads": [{"id", "repo", "type", "number", "title", "reason", "unread",
    "updatedAt", "url", "apiUrl"}]}.

  thread
    Read an issue or pull request with its conversation comments.
    args: target (required) - issue:<owner>/<repo>#<number>, review:<owner>/<repo>#<number>:<comment_id>,
    or <owner>/<repo>#<number>.
    returns {"repo", "number", "kind", "title", "state", "author", "body", "url", "createdAt", "updatedAt",
    "comments": [{"id", "author", "body", "createdAt", "url"}], "reviewComment"?}.

  poll
    Run one incremental poll of GET /notifications manually. The first poll establishes a cursor without
    replaying existing notifications unless poll.replayUnread is true. Normal polls request all=true with a
    since cursor (60 second overlap), send If-Modified-Since using the stored Last-Modified header (304 keeps
    the cursor unchanged), and honor X-Poll-Interval. Only subject.type Issue and PullRequest threads are
    processed. poll.reasons filters notification reasons (default mention, team_mention, review_requested,
    assign, comment, author; an empty list means all), poll.repos is an optional owner/repo allowlist, and
    poll.ignoreBots (default true) skips Bot accounts; the account's own operations are always skipped.
    returns {"baseline": true|false, "count", "received": [...], "pollIntervalS"}.

  receive
    Runtime operation: deliver one GitHub notification event unchanged to the bound Chat.
    args: account? string; event? object (or top-level fields). The event may be a raw GitHub notification
    thread (enriched with its latest comment/review/issue), or an already normalized event
    {id, peer, sender, scope, ...}. Delivery follows delivery.md rules first, then defaults by whether the
    sender is followed by this account.
    returns the runtime channel_receive response, {"ignored": true} for delivery=none, or {"duplicate": true}.

  Worker polling:
    The worker polls notifications every poll.intervalMs (respecting X-Poll-Interval). Events are enriched
    from the latest comment, review, or issue/pull request and delivered with peer
    "issue:<owner>/<repo>#<number>" or "review:<owner>/<repo>#<number>:<comment_id>", sender = comment/review
    author login (empty for subject-only notifications such as review_requested or assign), and scope
    "issue" or "review". Notification threads are never marked as read on GitHub.

Configuration (states/plugins/github/config.json):
  accounts.<account>: {title, apiURL, poll: {enabled (default true), intervalMs (default 60000),
    replayUnread (default false), requestTimeoutS (default 20, 1-22), reasons (default list above; empty = all),
    repos (default []; owner/repo allowlist), ignoreBots (default true)}}.
  apiURL defaults to https://api.github.com (set it for GitHub Enterprise).

Message tool notes:
  Target channel:github:<account>:<peer> with a structured message map {"text": "..."}; text is required.
  Inbound notifications arrive with peer issue:<owner>/<repo>#<number> or
  review:<owner>/<repo>#<number>:<comment_id>, so replying to the same channel peer comments on the same
  issue/PR or replies to the same inline review comment; to post elsewhere use target issue:... or review:...
  explicitly. A channel target has no expect map; timeout_s bounds how long the send may take before delivery.

Inbound message delivery:
  Edit delivery.md (a Markdown table) in the bound Chat's agent folder (beside current.md). Table columns:
  | peer | sender | mode |. Keys: peer "issue:<owner>/<repo>#<number>" or
  "review:<owner>/<repo>#<number>:<comment_id>" -> sender GitHub login.
  Example row: | issue:octocat/Hello-World#7 | octocat | remind |
  The sender rule takes priority: steer (inject at the next step), remind (queue with a pending-message
  reminder), queue (queue quietly), none (drop without waking).
  Without a rule: the sender is followed by this account -> remind; everyone else -> queue.
  The account following list (GET /user/following) is mirrored locally at
  states/<chat-id>/followings.json inside the bound Chat's state folder and refreshed at most once per
  day (24 hours); failed refreshes keep the previous copy and retry after one hour. Without a bound Chat,
  unconfigured senders default to queue and the list is not refreshed. No recent-sends file is used.
  Changes apply to the next message; remove a row to restore defaults. An empty table means no overrides.

Inbound message archive:
  Every raw inbound notification event (including delivery=none) is appended as one JSON line to
  states/<chat-id>/messages.jsonl inside the bound Chat's state folder. Each line has
  at, account, id, peer, sender, scope, delivery and raw. Records older than 24 hours are discarded
  when the archive is next written.

Runtime-only operations: system, worker (not agent commands).
