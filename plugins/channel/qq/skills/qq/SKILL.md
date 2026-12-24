---
name: qq
description: QQ 渠道操作规范：消息发送、资料查询、群成员、媒体上传与入站投递规则；处理 QQ 消息发送、资料/群成员查询或入站投递时使用。
---

# qq 渠道

渠道预置脚本已经复制到你的 `scripts/` 目录，对应实例路径是 `agents/<chat-id>/scripts/`（把 `<chat-id>` 替换成当前 Chat 的 id）。
在实例 home 目录（bash 当前目录）运行：

```bash
python3 agents/<chat-id>/scripts/qq_<operation>.py '<JSON arguments>'
```

普通对话回复继续使用 `message` 工具；下面的脚本用于查询、媒体、验证等辅助操作。
脚本参数是一个 JSON 对象，省略时默认为 `{}`，传 `-` 可从标准输入读取。输出为 JSON，错误写到 stderr 并以非零退出。

Operation details:
  Common:
    Each script takes one JSON object argument (pass "-" to read from stdin). Output is JSON on stdout; errors go to stderr
    with exit 1. account? defaults to the current Chat's account on qq, otherwise "default".
    target is the platform peer id: a user openid when scope="user", or a group openid when scope="group".
    scope? is "user" (default, or remembered from the last inbound conversation for account:target) or "group".
    send/media return a receipt with sent=true|false|"unknown"; exit code is still 0 for a receipt, so always
    inspect sent. "unknown" means unconfirmed and is not retried automatically.

  send
    Send QQ text and/or rich-media messages.
    args: target (required); any combination of text, image (URL), video (URL), audio (URL), file (URL),
      fileInfo (already uploaded media), sent as separate messages in that order; optional scope?
      ("user"|"group"), replyTo? (msg_id for a passive reply; msg_seq is generated automatically),
      fileName? (for URL uploads).
    returns receipt:
      {"account", "target", "text", "turn", "at", "sent", "messageId"?, "result"?/"error"?, "replyTo"?};
      multiple content fields also return "messageIds" and "parts".
    example: python3 agents/<chat-id>/scripts/qq_send.py '{"target":"<openid>","text":"hello","scope":"user"}'

  receive
    Runtime operation: deliver one raw QQ gateway event unchanged to the bound Chat.
    args: account? string; event? object (or raw top-level fields) with "id" and "target"; optional sender/scope.
    returns runtime channel_receive response, {"ignored": true} for none, or {"duplicate": true, "id": "..."}.

  listen
    Runtime operation: connect to the QQ gateway websocket and emit inbound inbox events until SIGTERM.
    args: {"account?": "..."}.

  verify
    Test the QQ bot credentials against the token and gateway APIs.
    args: {"account?": "..."}. returns {"ok": true, "account", "appId", "gateway": true}.

  bot
    Read the bot profile. args: {"account?": "..."}.

  user
    Read a user profile. args: {"account?": "...", "target": "<user openid>"}.

  group
    Read a group profile. args: {"account?": "...", "target": "<group openid>"}.

  members
    List group members. args: {"account?": "...", "target": "<group openid>", "limit?": 100, "after?": "<cursor>"}.

  member
    Read one group member. args: {"account?": "...", "target": "<group openid>", "user": "<member openid>"}.

  recall
    Recall a bot message.
    args: {"account?": "...", "target": "<openid>", "messageId": "<msg id>", "scope?": "user"|"group"}.

  upload
    Upload media without sending it. args: {"account?": "...", "target": "<openid>", "scope?": "user"|"group",
      "fileType": <platform file_type>, "url?": "...", "fileData?": "<base64>", "fileName?": "..."}.
    Returns platform JSON containing file_info.

  media
    Send previously uploaded media. args: {"account?": "...", "target": "<openid>", "scope?": "user"|"group",
      "fileInfo": "<file_info>", "replyTo?": "<msg_id>"}. Returns a send receipt.

Configuration (states/plugins/qq/config.json):
  accounts.<account>: {title, baseURL, tokenURL}.
  Credentials live in states/plugins/qq/accounts/<account>.json: {appId, appSecret}.

Message tool notes:
  Target channel:qq:<account>[:<peer>] with a structured message map containing any combination of text,
  image, video, audio, file (URLs) or fileInfo; optional scope, replyTo, fileName.
  The channel worker sends each content field through QQ in that order, uploading URL media first.
  A channel target has no expect map; timeout_s bounds how long the send may take before delivery.

Runtime-only operations: system, worker (not agent commands).

Inbound message delivery:
  Edit delivery.md (a Markdown table) in the bound Chat's agent folder (beside current.md).
  Table columns: | peer | sender | mode |. Keys: group_openid -> member_openid; in direct chats user_openid -> user_openid.
  Example row: | group_openid_here | member_openid_here | remind |
  The sender rule takes priority even over an explicit @ of this bot: steer (inject at the next step),
  remind (queue with a pending-message reminder), queue (queue quietly), none (drop without waking).
  Without a sender rule, messages and reactions use the same defaults:
  explicit @ of this bot -> steer; sender messaged by this bot within 1 hour -> remind;
  direct message -> queue; group message from a sender messaged by this bot within 24 hours -> queue;
  other group messages -> none.
  Recipients messaged by this bot are recorded locally at states/<chat-id>/recent-sends.json.
  Changes apply to the next message; remove a row to restore defaults. An empty table means no overrides.

Inbound message archive:
  Every raw inbound message (including delivery=none) is appended as one JSON line to
  states/<chat-id>/messages.jsonl inside the bound Chat's state folder. Each line has
  at, account, id, peer, sender, scope, delivery and raw. Records older than 24 hours are discarded
  when the archive is next written.
