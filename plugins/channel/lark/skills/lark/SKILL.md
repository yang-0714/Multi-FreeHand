---
name: lark
description: 飞书渠道操作规范：消息发送、账号状态、lark-cli 能力与入站投递规则；处理飞书消息发送、入站事件或 lark-cli 操作时使用。
---

# lark 渠道

渠道预置脚本已经复制到你的 `scripts/` 目录，对应实例路径是 `agents/<chat-id>/scripts/`（把 `<chat-id>` 替换成当前 Chat 的 id）。
在实例 home 目录（bash 当前目录）运行：

```bash
python3 agents/<chat-id>/scripts/lark_<operation>.py '<JSON arguments>'
```

普通对话回复继续使用 `message` 工具；下面的脚本用于查询、媒体、验证等辅助操作。
脚本参数是一个 JSON 对象，省略时默认为 `{}`，传 `-` 可从标准输入读取。输出为 JSON，错误写到 stderr 并以非零退出。

Operation details:
  Common:
    Each script takes one JSON object argument (pass "-" to read from stdin). Output is JSON on stdout; errors go to stderr
    with exit 1. account? defaults to the current Chat's account on lark, otherwise "default".
    These receive/listen/webhook operations are runtime entry points; agents normally use lark-cli for channel actions.

  send
    Send a message through `lark-cli im +messages-send --as bot --chat-id <chat_id>`.
    args: target (required) - chat_id or "channel:lark:<account>:<chat_id>"; any combination of text, markdown,
      image (url/key/path), file (url/key/path), video (requires videoCover), audio, content (JSON object,
      optional msgType), sent as separate messages in that order.
    returns receipt {"account", "target", "text", "at", "sent": true|false|"unknown", "messageId"?, "result"?/"error"?};
      multiple content fields also return "messageIds" and "parts".

  receive
    Deliver one native Feishu event envelope unchanged to the Chat bound to account.
    args: account? string; event? object (if omitted, the JSON object itself is treated as the event).
    This native-protocol entry requires event.message.message_id and event.message.chat_id.
    It does not accept CLI consume output or legacy id/target payloads. Bot/app senders are ignored.
    returns: runtime channel_receive response, {"ignored": true} for none, or {"duplicate": true, "id": "..."}.

  listen
    Foreground listener: runs `lark-cli event consume ... --as bot` for `im.message.receive_v1` and
    `im.message.reaction.created_v1`, prints one JSON inbox result per inbound message or reaction, and stops on
    SIGTERM. args: {"account?": "..."}.
    Message events accept only flat type=im.message.receive_v1 payloads with top-level message_id and chat_id;
    metadata reads sender_id and chat_type; when the long-connection payload lacks structured mentions, the
    native Feishu message API is read by message_id to resolve them.
    Reaction events accept only the V2 im.message.reaction.created_v1 envelope from user operators; the target
    chat and its p2p/group scope are resolved from the reacted message_id before delivery, then sender rules and
    the same default delivery rules as ordinary messages apply.
    Reads cli / cliEnv from states/plugins/lark/config.json; cli defaults to ["lark-cli"]. App credentials come from
    states/plugins/lark/accounts/<account>.json and are injected as LARKSUITE_CLI_APP_ID / LARKSUITE_CLI_APP_SECRET.

  webhook
    Run a local HTTP native Feishu webhook receiver in the foreground and deliver events unchanged.
    This entry parses the native event.message envelope independently from the CLI-only listener.
    It does not accept CLI output or legacy id/target payloads.
    args: account? string; port? number (overrides config webhookPort).
    Defaults: host 127.0.0.1, port 4320, path /events (webhookHost / webhookPort / webhookPath).
    If verificationToken is configured in states/plugins/lark/accounts/<account>.json, event header.token (or token)
    must match it.
    Answers {"challenge": "..."}; encrypted events are rejected. Prints {"listening": [host, port]} when ready.

  verify
    Test the Lark bot credentials against the tenant access token and bot info APIs.
    args: {"account?": "..."}. returns {"ok": true, "account", "appId", "botName"}.

Channel actions (messages, chats, history, members, etc.):
  Use `lark-cli` directly; lark-cli runs in the current Lark Chat account's configured environment (cli/cliEnv).
    bash: lark-cli --help ; lark-cli im --help ; lark-cli im <subcommand> --help
    example: lark-cli im +messages-send --as bot --chat-id <chat_id> --text "hello"
  The message tool targets channel:lark:<account>[:<chat_id>] with a structured message map containing
  any combination of text, markdown, image, file, video (+ videoCover), audio, or content (+ msgType);
  the channel worker sends each content field through lark-cli in that order.
  A channel target has no expect map; timeout_s bounds how long the send may take before delivery.

Configuration (states/plugins/lark/config.json):
  accounts.<account>: {title, cli (default ["lark-cli"]), cliEnv, webhookHost, webhookPort,
    webhookPath, baseURL}.
  Account defaults to the current Chat's account on lark, otherwise "default".
  Credentials live in states/plugins/lark/accounts/<account>.json: {appId, appSecret, verificationToken?}.

Runtime-only operations: system, worker (not agent commands).

Inbound message delivery:
  Edit delivery.md (a Markdown table) in the bound Chat's agent folder (beside current.md).
  Table columns: | peer | sender | mode |. Keys: chat_id -> sender open_id.
  Example row: | oc_chat | ou_sender | remind |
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
