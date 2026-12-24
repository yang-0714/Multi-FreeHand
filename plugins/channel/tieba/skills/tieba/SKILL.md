---
name: tieba
description: 百度贴吧渠道操作规范：帖子/楼中楼读取、回复、私信、签到关注与入站投递规则；处理贴吧帖子/楼中楼、回复、私信或签到关注时使用。
---

# tieba 渠道

渠道预置脚本已经复制到你的 `scripts/` 目录，对应实例路径是 `agents/<chat-id>/scripts/`（把 `<chat-id>` 替换成当前 Chat 的 id）。
在实例 home 目录（bash 当前目录）运行：

```bash
python3 agents/<chat-id>/scripts/tieba_<operation>.py '<JSON arguments>'
```

普通对话回复继续使用 `message` 工具；下面的脚本用于查询、媒体、验证等辅助操作。
脚本参数是一个 JSON 对象，省略时默认为 `{}`，传 `-` 可从标准输入读取。输出为 JSON，错误写到 stderr 并以非零退出。

Operation details:
  Common:
    Each script takes one JSON object argument (pass "-" to read from stdin). Output is JSON on stdout; errors go to stderr
    with exit 1. account? defaults to the current Chat's account on tieba, otherwise "default".
    Tieba requests are serialized and spaced by requestGapMs (default 1200 ms); tbs, forum fids, and thread
    forum lookups are cached under states/plugins/tieba/cache/<account>.json. A Baidu security
    verification page ("百度安全验证") trips a persistent cooldown for breakerMinutes (default 30), stored in
    states/plugins/tieba/cooldown.json; requests (including sends) are refused until it expires.

  send
    Reply as the signed-in Tieba account. Text is required and limited to 1-400 characters.
    args:
      target   string (required) - one of:
               thread:<tid>                 post a new floor in thread <tid>;
               floor:<tid>:<pid>            post a sub-reply (楼中楼) under floor <pid>;
               floor:<tid>:<pid>:<subPid>   reply to sub-reply <subPid> under floor <pid>;
               mention:<tid>:<pid>          reply to a recent @ notification (new floor when is_floor=1,
                                            otherwise a sub-reply under the parent floor when locatable);
               <uid>                        send a private message to user <uid>;
               dm:<uid>                     same as <uid> (explicit private-message target).
               A channel address "channel:tieba:<account>:<target>" is also accepted; its peer is used.
      text     string (required) - reply body, 1-400 characters.
      kw?      string - forum name hint, avoids an extra thread page lookup for thread/floor targets.
      fid?     string - forum fid hint, avoids an extra forum list lookup for thread/floor targets.
      subPid?  string - sub-reply id for floor targets (alternative to the fourth target segment).
      replyUid?, replyName?, replyPortrait? - author metadata for floor:<tid>:<pid>:<subPid>; when omitted,
               the plugin reads the floor's sub-replies to find that sub-reply author.
      idempotencyKey? string - replay protection handled by the send contract.
    returns receipt JSON:
      {"account", "target", "text", "turn", "at", "sent": true|false|"unknown", "messageId"?, "result"?,
       "error"?}. sent=false means definitely not posted (validation, cooldown, or platform rejection);
      sent="unknown" means the outcome is unconfirmed after a transport failure and is never retried
      automatically. The script still exits 0 for a receipt, so always inspect sent.
    example: python3 agents/<chat-id>/scripts/tieba_send.py '{"target":"thread:123456","text":"hello"}'
    example: python3 agents/<chat-id>/scripts/tieba_send.py '{"target":"floor:123456:789012","text":"hello"}'
    example: python3 agents/<chat-id>/scripts/tieba_send.py '{"target":"mention:123456:789012","text":"hello"}'
    example: python3 agents/<chat-id>/scripts/tieba_send.py '{"target":"2913164113","text":"hello"}'

  list
    List threads in a forum using /mo/q/m?kw=<kw>&pn=<pn>.
    args: kw (required), pn? (default 0).
    returns {"kw", "fid", "threads": [{"id", "title", "reply"}]}.

  thread
    Read one page of a thread using /mo/q/m?kz=<tid>&pn=<offset>; each page is 30 floors.
    args: tid (required), pn? (page number, default 1; converted to the floor offset).
    returns {"tid", "title", "kw", "fid", "floors", "floorNos", "floorIds", "page", "pages", "replyNum",
    "hotFloors", "images", "imageCount"}.

  hot
    Read App protobuf hot replies (/c/f/pb/page?cmd=302001), sorted by likes.
    args: tid (required), rn? (default 30, 1-200), pn? (default 1), sort? (default 1),
    pid? (optional floor id), withComments? (boolean, default false).
    returns {"tid", "count", "posts": [{"id", "floor", "authorId", "likes", "replies", "subIds", "text"}]}.

  subs
    Read sub-replies (楼中楼) of a floor (/c/f/pb/floor?cmd=302002).
    args: tid (required), pid (required floor id), pn? (default 1).
    returns {"tid", "pid", "count", "subs": [{"id", "text", "floor", "agree", "time", "author"}]}.

  mentions
    List recent @ mentions from /c/u/feed/atme.
    args: pn? (default 1). returns {"account", "pn", "count", "mentions": [...]}; each mention has fname, fid,
    tid, pid, quotePid, time, isFloor, type, content, title, and replyer {id, name, nameShow, portrait}.

  dms
    List recent private messages from the account's Tieba IM private group through the WebSocket endpoint
    (ws://im.tieba.baidu.com:8000 by default; config imURL; frames are encrypted with openssl).
    args: lastMsgId? (integer >= 0, default 1; messages with id greater than lastMsgId are returned),
    limit? (integer, default 50, range 1-200; keeps the latest N messages).
    returns {"account", "count", "messages": [{"id", "type", "text", "time",
    "sender": {"id", "name", "portrait"}}]}. type 1 is a text private message, type 22 is a read event,
    and type 30 is a system card. Includes the account's own messages.

  sign
    Sign in to a forum once per day (or return the platform message if already signed).
    args: kw (required). returns {"ok": true, "kw", "count"?} or {"ok": false, "kw", "msg"}.

  follow
    Follow or unfollow a forum through the App API.
    args: kw (required), action? ("follow" default, or "unfollow"), fid? (optional to skip lookup).
    returns {"ok": true, "kw", "fid"}.

  whoami
    Check the stored BDUSS live. args: {"account?": "..."}.
    returns {"account", "loggedIn": true, "uid", "name", "nameShow"} or {"account", "loggedIn": false, "error"?}.

  verify
    Verify the stored BDUSS with /dc/common/tbs and /mo/q/newmoindex?need_user=1; caches uid/nickname for the
    account hint. args: {"account?": "..."}. returns {"ok": true, "account", "uid", "uname"}.

  login-start / login-poll
    Runtime QR login through Baidu Passport (used by the Web channel dialog; manual BDUSS entry also works).
    login-start creates a QR PNG (5 minute TTL) and returns {"key", "image": "data:image/png;base64,..."}.
    login-poll takes {"account?", "key"} and returns {"status": "pending"|"scanned"|"expired"|"done", "uid"?}.
    Confirming on the phone exchanges the QR token for BDUSS and writes the credential file.

  receive
    Runtime operation: deliver one raw @ mention or private message event unchanged to the bound Chat.
    Mention events use thread_id/tid and post_id/pid; private message events are normalized maps with id, type,
    text, time, and sender {id, name, portrait}. Mention delivery follows delivery.md rules first, then
    defaults by whether the mention's forum is followed by this account; private messages use the same
    delivery.md rule and default to queue.
    args: account? string; event? object (or raw top-level fields).
    returns the runtime channel_receive response, {"ignored": true} for delivery=none, or {"duplicate": true}.

  Worker polling:
    The worker polls /c/u/feed/atme and the Tieba IM private-message endpoint every poll.intervalMs (both run
    each tick; an error in one does not block the other). The first poll of each feed establishes a cursor
    without replaying existing items unless poll.replayUnread is true. Each new mention is delivered with peer
    "mention:<tid>:<pid>", sender = replyer.id, scope="mention". Delivery follows the sender rule in
    delivery.md rules first; without a rule, mentions in a forum followed by this account default to remind
    and everyone else to queue.
    Private messages use cursor key <account>:dm storing the highest msgId seen. Only msgType=1 text messages
    from other users are delivered; the account's own messages, read events (type 22), and system cards
    (type 30) are skipped while the cursor still advances. Each private message is delivered with peer = sender
    uid, sender = sender uid, scope="dm", and raw {"id", "type", "text", "time",
    "sender": {"id", "name", "portrait"}}. Without a rule, private messages default to queue. Successful sends
    update recent-sends.json.

Configuration (states/plugins/tieba/config.json):
  accounts.<account>: {title, baseURL, appURL, passportURL, imURL, requestGapMs, breakerMinutes,
    poll: {enabled (default true), intervalMs (default 60000), replayUnread (default false),
           requestTimeoutS (default 20, 1-22)}}.
  baseURL defaults to https://tieba.baidu.com, appURL to https://tiebac.baidu.com, passportURL to
  https://passport.baidu.com, imURL to ws://im.tieba.baidu.com:8000.
  Private messages use the same BDUSS over the Tieba IM WebSocket; frames are encrypted with AES-256-ECB using
  the `openssl` command dependency. Credentials live in states/plugins/tieba/accounts/<account>.json
  (0600): {bduss, uid?, name?, saved_at}. BDUSS is never put in logs, prompts, or process arguments; curl reads
  it from a 0600 cookie jar (states/plugins/tieba/accounts/<account>.jar). Scan the QR code or paste the
  BDUSS cookie value in the Web account dialog; verify with `verify`.

Message tool notes:
  Target channel:tieba:<account>:<peer> with a structured message map {"text": "..."}; text is required.
  Inbound @ mentions arrive with peer mention:<tid>:<pid> and private messages arrive with peer <uid>, so
  replying to the same channel peer replies to the mention or sends a private message to that user; to reply
  elsewhere use target thread:<tid>, floor:<tid>:<pid>, or dm:<uid> explicitly.
  A channel target has no expect map; timeout_s bounds how long the send may take before delivery.

Inbound message delivery:
  Edit delivery.md (a Markdown table) in the bound Chat's agent folder (beside current.md). Table columns:
  | peer | sender | mode |. Keys: peer "mention:<tid>:<pid>" -> replyer uid (the mention sender);
  <uid> -> sender uid for private messages.
  Example rows: | mention:123456:789012 | 10001 | remind |
                | 2913164113 | 2913164113 | steer |
  The sender rule takes priority: steer (inject at the next step), remind (queue with a pending-message
  reminder), queue (queue quietly), none (drop without waking).
  Without a rule: the mention's forum is followed by this account -> remind; everyone else -> queue.
  Private messages without a rule -> queue.
  The account followed-forum list (/c/f/forum/like) is mirrored locally at
  states/<chat-id>/followings.json inside the bound Chat's state folder and refreshed at most once per
  day (failed refreshes keep the previous copy and retry after one hour). Without a bound Chat, unconfigured
  mentions default to queue and the list is not refreshed.
  Recipients messaged by this bot are recorded locally at states/<chat-id>/recent-sends.json.
  Changes apply to the next message; remove a row to restore defaults. An empty table means no overrides.

Inbound message archive:
  Every raw inbound @ mention or private message (including delivery=none) is appended as one JSON line to
  states/<chat-id>/messages.jsonl inside the bound Chat's state folder. Each line has
  at, account, id, peer, sender, scope, delivery and raw. raw is the original @ notification JSON, or the
  normalized private-message map {id, type, text, time, sender {id, name, portrait}}. Records older than
  24 hours are discarded when the archive is next written.

Runtime-only operations: system, worker (not agent commands).
