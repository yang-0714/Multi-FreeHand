---
name: bili
description: 哔哩哔哩渠道操作规范：私信/评论发送、轮询、登录态验证与外部 bili/bili-python 工具；处理 B 站私信、评论、查询或账号验证时使用。
---

# bili 渠道

渠道预置脚本已经复制到你的 `scripts/` 目录，对应实例路径是 `agents/<chat-id>/scripts/`（把 `<chat-id>` 替换成当前 Chat 的 id）。
在实例 home 目录（bash 当前目录）运行：

```bash
python3 agents/<chat-id>/scripts/bili_<operation>.py '<JSON arguments>'
```

普通对话回复继续使用 `message` 工具；下面的脚本用于查询、媒体、验证等辅助操作。
脚本参数是一个 JSON 对象，省略时默认为 `{}`，传 `-` 可从标准输入读取。输出为 JSON，错误写到 stderr 并以非零退出。

Operation details:
  Common:
    Each script takes one JSON object argument (pass "-" to read from stdin). Output is JSON on stdout; errors go to stderr
    with exit 1. account? defaults to the current Chat's account on bili, otherwise "default".

  send
    Send a private message to a Bilibili UID, or post a comment/comment reply on a video or other comment resource.
    args:
      target   string (required) - one of: a Bilibili UID (<uid> or "channel:bili:<account>:<uid>"),
               "comment:<video>" for a new top-level video comment, "comment:<video>:<root>" to reply to root
               comment <root>, or "comment:<video>:<root>:<parent>" to reply to sub-comment <parent> under
               <root>. <video> is a BVID (BV...), av ID (av123), or numeric aid.
               Non-video comment resources use "comment:<kind>:<id>" to post directly, or
               "comment:<kind>:<id>:<root>[:<parent>]" to reply. <kind> is one of dynamic, dynamic_draw,
               article, audio, audio_list, activity, black_room, manga, cheese, or type<business_id>; <id> is the
               positive numeric resource ID (e.g. opus/dynamic ID, cvid, auid).
      text?    string - message or comment text; required for comment targets, optional with image for private
               messages.
      image?   string | object - private messages only: Bilibili image-hosted URL, or {"url": "...", "width"?,
               "height"?, "imageType"?, "original"?, "size"?}; text and image may be combined.
      account? string - account name.
    returns receipt JSON:
      {"account", "target", "text", "turn", "at", "sent": true|false|"unknown", "messageId"?, "result"?, "error"?};
      combining text and image also returns "messageIds" and "parts".
      sent=false or "unknown" means failed/unconfirmed; it is not retried automatically. The script still exits 0
      for a receipt, so always inspect sent.
    Comment targets normalize "@ " to "@", reject level-0 accounts before sending, verify the posted comment
    through x/v2/reply/detail (state 0 = public; state 17 = self-only), and expose visibility/state on the
    receipt. A self-only comment returns sent="unknown" and pauses comment writes for 2 hours; risk-control
    codes -352/-412/-509/12015 pause writes for 30 minutes; consecutive comments need at least 10 seconds apart.
    example: python3 agents/<chat-id>/scripts/bili_send.py '{"target":"123456","text":"hello"}'
    example: python3 agents/<chat-id>/scripts/bili_send.py '{"target":"comment:BV1...:123456:234567","text":"hello"}'
    example: python3 agents/<chat-id>/scripts/bili_send.py '{"target":"comment:dynamic:123456789:123456","text":"hello"}'

  poll
    Run one incremental poll for private messages and comment reply/@ notifications across video and other
    comment resources (/x/msgfeed/reply and /x/msgfeed/at), persisting cursors in states/plugins/bili/state.json.
    args: {"account?": "..."}.
    The first poll only initializes cursors unless account config poll.replayUnread is true; later polls deliver
    messages, replies, and @ mentions newer than the stored cursors. Inbound video comment notification events use
    peer "comment:<video>:<root>[:<parent>]"; non-video resources use "comment:<kind>:<id>:<root>[:<parent>]",
    so replying through the message tool is symmetric with receiving. Delivery mode follows the bound Chat's
    delivery.md rules first; without a rule, senders followed by this account default to remind and everyone
    else to queue.
    returns: {"received": [...], "initialized": true}; pollHealth.<account> in state.json records the last
    phase/reason/time for diagnostics only and never clears an uncertain inbound marker.
    example: python3 agents/<chat-id>/scripts/bili_poll.py '{}'

  receive
    Runtime operation: deliver one raw Bilibili private-message or comment-notification event unchanged to the bound Chat.
    Delivery mode follows delivery.md rules first, then defaults by whether the sender is followed by this account.
    args: account? string; event? object (or top-level fields) with "id" or "msg_key", and "target" or
      "talker_id" (or comment notification item identifiers); optional sender/sender_uid and scope.
    returns runtime channel_receive response, {"duplicate": true, "id": "..."}, or {"ignored": true} when dropped.

  listen
    Foreground listener: polls the configured account on poll.intervalMs for private messages and comment
    reply/@ notifications across video and other comment resources, persists incremental state, and pushes each
    new raw event to the Router through channel_receive. Stops on SIGTERM.
    args: {"account?": "..."}.

  verify
    Test the current account's saved login against the account info API.
    args: {"account?": "..."}. returns {"ok": true, "account", "uid", "uname"}.

  login-start / login-poll
    Runtime operations for QR login: generate a QR image, then poll the login key until it is pending, scanned,
    expired, or done. On success the account credential is saved to states/plugins/bili/accounts/<account>.json.
    args: {"account?": "..."} for login-start; {"account?": "...", "key": "<qrcode_key>"} for login-poll.

Channel actions:
  Full Bilibili capabilities come from two external tools. The Web QR login credentials in
  states/plugins/bili/accounts/<account>.json authorize both; no separate `bili login` is required.
  - `bili` (bilibili-cli): run `bili --help` / `bili <command> --help` for videos, users, dynamics, search,
    favorites, history, watch-later, rankings, hot, like/coin/triple, etc. The `bili` shim resolves the current
    Chat account's sandbox credential automatically. Read video comments with `bili video <BV or URL> --comments --json`.
  - `bilibili_api` (bilibili-api-python): run Python with `bili-python <args...>` (configured account python)
    and call `from bili_auth import credential` to construct the current account Credential. This exposes SDK
    capabilities not covered by this plugin's scripts or the bili CLI, such as reading/deleting/liking comments, danmaku,
    user relations, uploads, creator center, live, etc. The plugin's own send posts comments and comment
    replies (video, dynamic, article, audio, etc.) through this same account credential.
    example: bili-python -c 'import asyncio; from bili_auth import credential; from bilibili_api import user; print(asyncio.run(user.get_self_info(credential())).get("name"))'
    comment example:
      bili-python - <<'PY'
      import asyncio
      from bili_auth import credential
      from bilibili_api import comment
      from bilibili_api.utils.aid_bvid_transformer import bvid2aid
      asyncio.run(comment.send_comment(text="hello", oid=bvid2aid("BV1..."), type_=comment.CommentResourceType.VIDEO, credential=credential()))
      PY
  The plugin itself implements private-message and comment/comment reply send, private-message, comment reply,
  and @ notification polling, QR login, and account verify. The message tool targets
  channel:bili:<account>[:<peer>]. UID peers accept any combination of {"text": "..."} and
  {"image": "<Bilibili image URL>"} (optionally with width/height), sent in that order through the
  private-message API. Video and other comment peers accept {"text": "..."} and post or reply through
  bilibili_api. Links can be sent in text.
  A channel target has no expect map; timeout_s bounds how long the send may take before delivery.

Configuration:
  states/plugins/bili/config.json accounts.<account>: {title, baseURL, apiURL, passportURL, navURL, cli, python, poll: {enabled,
    intervalMs, replayUnread, requestTimeoutS}}.
  Credentials live in states/plugins/bili/accounts/<account>.json with keys sessdata, bili_jct, ac_time_value, buvid3,
  buvid4, dedeuserid, saved_at. The account `python` interpreter must provide the qrcode and bilibili_api
  modules; `bili-python` runs that interpreter with a per-account credential sandbox. `cli` (default `bili`)
  is the external bilibili-cli command.

Runtime-only operations: system, worker (not agent commands).

Inbound message delivery:
  Edit delivery.md (a Markdown table) in the bound Chat's agent folder (beside current.md). Table columns:
  | peer | sender | mode |. Keys: peer -> sender UID; peer is the DM UID or the symmetric comment:<...>
  address shown as the inbound message source.
  Example row: | comment:123:50 | 431369758 | queue |
  A sender rule takes priority: steer (inject at the next step), remind (queue with a pending-message reminder),
  queue (queue quietly), none (drop without waking).
  Without a rule: sender followed by this account -> remind; everyone else -> queue.
  The account following list is mirrored locally at states/<chat-id>/followings.json inside the bound Chat's
  state folder and refreshed at most once per day (failed refreshes keep the previous copy and retry after one hour).
  Without a bound Chat, unconfigured senders default to queue and the list is not refreshed. Changes apply to the next
  message; remove a row to restore defaults. An empty table means no overrides.

Inbound message archive:
  Every raw inbound message (including delivery=none) is appended as one JSON line to
  states/<chat-id>/messages.jsonl inside the bound Chat's state folder. Each line has
  at, account, id, peer, sender, scope, delivery and raw. Records older than 24 hours are discarded
  when the archive is next written.
