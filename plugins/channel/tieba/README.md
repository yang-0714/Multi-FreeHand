# 百度贴吧渠道

Multi-FreeHand 的百度贴吧渠道插件。插件通过百度贴吧手机版页面、App 协议与贴吧 IM WebSocket 读取贴吧/帖子/热门回复/楼中楼，支持签到、关注、发新楼层、回复楼中楼、回复 @ 通知、发送私信，并增量轮询 @ 我的通知与私信接入绑定 Chat。操作说明与脚本见 `skills/tieba/SKILL.md`（创建 Chat 时复制到 Chat 的 `skills/` 与 `scripts/`），账号配置见 [config.schema.json](config.schema.json)。

## 依赖

只需要 Python 3 标准库、系统 `curl` 和 `openssl`（贴吧会校验 TLS 指纹，HTTP 请求统一交给 curl；私信通过贴吧 IM WebSocket 收发，帧使用每次连接随机密钥派生出的 AES-256-ECB 加密，加解密交给 `openssl`；BDUSS 只从 `0600` 的凭证文件读取，不进入命令行、日志或提示词）。启用插件时会检查 `curl` 和 `openssl` 是否存在，缺失时提示安装。

## 配置

配置文件：`states/plugins/tieba/config.json`

```json
{
  "accounts": {
    "default": {
      "title": "百度贴吧:default",
      "baseURL": "https://tieba.baidu.com",
      "appURL": "https://tiebac.baidu.com",
      "passportURL": "https://passport.baidu.com",
      "imURL": "ws://im.tieba.baidu.com:8000",
      "requestGapMs": 1200,
      "breakerMinutes": 30,
      "poll": {
        "enabled": true,
        "intervalMs": 60000,
        "replayUnread": false,
        "requestTimeoutS": 20
      }
    }
  }
}
```

- `baseURL`：手机版页面地址，默认 `https://tieba.baidu.com`。
- `appURL`：App 接口地址，默认 `https://tiebac.baidu.com`。
- `passportURL`：百度 Passport 扫码登录地址，默认 `https://passport.baidu.com`。
- `imURL`：贴吧私信 IM WebSocket 地址，默认 `ws://im.tieba.baidu.com:8000`。
- `requestGapMs`：相邻贴吧 HTTP 请求的最小间隔（毫秒），默认 `1200`，范围 `0-5000`。请求通过 `states/plugins/tieba/request.lock` 串行化。
- `breakerMinutes`：遇到“百度安全验证”后的持久熔断时长（分钟），默认 `30`，范围 `0-720`。熔断状态写入 `states/plugins/tieba/cooldown.json`，期间所有贴吧 HTTP 请求（包括发送）都会被拒绝，发送返回 `sent=false`。
- `poll.enabled`：是否轮询 @ 通知与私信，默认 `true`。
- `poll.intervalMs`：轮询间隔，默认 `60000` 毫秒。
- `poll.replayUnread`：首次轮询时是否把现有 @ 通知与私信也投递一遍；默认 `false`，只建立游标，不重放历史消息。
- `poll.requestTimeoutS`：单次贴吧 HTTP/IM 请求墙钟上限（秒），默认 `20`，范围 `1-22`。

`tbs`、吧 `fid`、帖子所属吧名、自己的资料会缓存在 `states/plugins/tieba/cache/<account>.json`，减少重复请求。

## 授权

在 Web 的百度贴吧账号弹窗里可以：

1. **扫码登录**：插件调用百度 Passport 二维码通道（二维码 5 分钟有效），在百度 App/贴吧 App 扫码确认后自动换取 BDUSS 并保存；同时尽量读取并缓存 `uid`、昵称。
2. **手动粘贴 BDUSS**：把 Cookie 里的 BDUSS 值（可带 `BDUSS=` 前缀）粘贴到账号表单保存。

凭证保存在：

```text
<home>/states/plugins/tieba/accounts/<account>.json   (0600)
```

字段：`bduss`（必填）、`uid`、`name`、`saved_at`。登录有效期由百度决定，失效后重新扫码或更新 BDUSS，并用 `verify` 或 `whoami` 检查。

## 使用

```bash
cat agents/<chat-id>/skills/tieba/SKILL.md
python3 agents/<chat-id>/scripts/tieba_whoami.py '{"account":"default"}'
python3 agents/<chat-id>/scripts/tieba_verify.py '{"account":"default"}'
python3 agents/<chat-id>/scripts/tieba_list.py '{"kw":"deepseek"}'
python3 agents/<chat-id>/scripts/tieba_thread.py '{"tid":"123456789","pn":1}'
python3 agents/<chat-id>/scripts/tieba_hot.py '{"tid":"123456789","rn":30}'
python3 agents/<chat-id>/scripts/tieba_subs.py '{"tid":"123456789","pid":"987654321"}'
python3 agents/<chat-id>/scripts/tieba_mentions.py '{}'
python3 agents/<chat-id>/scripts/tieba_dms.py '{"limit":20}'
python3 agents/<chat-id>/scripts/tieba_sign.py '{"kw":"deepseek"}'
python3 agents/<chat-id>/scripts/tieba_follow.py '{"kw":"deepseek","action":"follow"}'
```

常用操作：

| 操作 | 说明 |
| --- | --- |
| `whoami` | 实时检查 BDUSS 登录态，返回 `loggedIn`、`uid`、昵称。 |
| `verify` | 校验 BDUSS 并缓存 `uid`/昵称，供账号提示和账号标题使用。 |
| `list` | 读取吧内帖子列表（`/mo/q/m?kw=<kw>&pn=<pn>`）。 |
| `thread` | 读取帖子某页（`/mo/q/m?kz=<tid>&pn=<offset>`，每页 30 层）。 |
| `hot` | 通过 App protobuf 读取热门楼层（含赞数、楼中楼 id）。 |
| `subs` | 通过 App protobuf 读取某层的楼中楼。 |
| `mentions` | 读取最近 @ 我的通知（`/c/u/feed/atme`）。 |
| `dms` | 通过贴吧 IM WebSocket 读取最近私信；`lastMsgId?` 默认 `1`（返回 id 大于它的消息），`limit?` 默认 `50`（范围 `1-200`，保留最新 N 条）。返回消息含 `id`、`type`、`text`、`time`、`sender {id, name, portrait}`；`type` 1 为文本私信、22 为已读事件、30 为系统卡片，包含自己发的消息。 |
| `sign` | 在指定吧每日签到。 |
| `follow` | 关注/取关贴吧，`action` 可选 `follow`/`unfollow`。 |
| `send` | 发新楼层、回复楼中楼、回复 @ 通知或发送私信；只支持文本，1-400 字符。 |
| `login-start` / `login-poll` | 运行期 Web 扫码登录用。 |
| `receive` | 运行期把一条原始 @ 通知或私信事件投递给绑定 Chat。 |

### `send` 目标

| target | 含义 |
| --- | --- |
| `thread:<tid>` | 在帖子 `<tid>` 发新楼层。 |
| `floor:<tid>:<pid>` | 在楼层 `<pid>` 下发楼中楼。 |
| `floor:<tid>:<pid>:<subPid>` | 回复楼层 `<pid>` 下的某条楼中楼 `<subPid>`（自动补全引用格式；也可显式传 `replyUid`、`replyName`、`replyPortrait` 省一次请求）。 |
| `mention:<tid>:<pid>` | 回复一条 @ 通知：`is_floor=1` 时发新楼层；否则尝试定位父楼层并回复楼中楼，定位不到时回退新楼层。 |
| `<uid>` | 向用户 `<uid>` 发送私信。 |
| `dm:<uid>` | 向用户 `<uid>` 发送私信（与裸 `<uid>` 等价）。 |

- `kw`、`fid` 可选：已知吧名/fid 时直接传入，可省去解析帖子的额外请求。
- `floor:<tid>:<pid>` 还支持用 `subPid` 参数指定楼中楼 id。
- 发送返回统一回执：`sent=true|false|"unknown"`。`false` 表示确定未发出（参数校验、熔断、平台拒绝）；`"unknown"` 表示传输阶段未能确认，不会自动重试。

```bash
python3 agents/<chat-id>/scripts/tieba_send.py '{"target":"thread:123456789","text":"hello"}'
python3 agents/<chat-id>/scripts/tieba_send.py '{"target":"floor:123456789:987654321","text":"hello"}'
python3 agents/<chat-id>/scripts/tieba_send.py '{"target":"mention:123456789:987654321","text":"hello"}'
python3 agents/<chat-id>/scripts/tieba_send.py '{"target":"2913164113","text":"hello"}'
```

## 收信与投递

Worker 按 `poll` 配置每 `intervalMs` 轮询一次 `/c/u/feed/atme` 与贴吧 IM 私信接口（同一 tick 内分别捕获错误，互不阻塞）：

**@ 通知**

- 首次轮询只记录游标（最大 `pid`/`time`），不重放已有通知；`poll.replayUnread=true` 时首次会投递当前页通知。
- 新通知通过 `delivery.receive` 入站，peer 为 `mention:<tid>:<pid>`，`sender` 为 `replyer.id`，`scope` 为 `mention`。

**私信**

- 通过贴吧 IM WebSocket（`imURL`）读取账号的私信组（`groupType=6`）。首次轮询只记录游标 `<account>:dm` 的最大 `msgId`，不重放已有私信；`poll.replayUnread=true` 时首次会把现有私信投递一遍。
- 只投递其他用户的 `msgType=1` 文本私信；自己发的消息、已读事件（`msgType=22`）和系统卡片（`msgType=30`）不会投递，但游标仍会推进越过它们。
- 新私信通过 `delivery.receive` 入站：peer 为发送者 UID，`sender` 为发送者 UID，`scope` 为 `dm`，原始消息归一化为 `{"id", "type", "text", "time", "sender": {"id", "name", "portrait"}}`。
- 插件不会代发已读回执，只读取并投递文本私信。

**投递规则与归档（@ 通知与私信共用）**

- 绑定 Chat 的 `agents/<id>/delivery.md` 是一张 Markdown 表格，可按 `peer | sender | mode` 覆盖投递方式（`steer`/`remind`/`queue`/`none`）。@ 通知的 peer 是 `mention:<tid>:<pid>`、sender 是 `replyer.id`；私信的 peer 与 sender 都是对方 UID，例如：

```markdown
| peer | sender | mode |
| --- | --- | --- |
| mention:123456789:987654321 | 10001 | steer |
| 2913164113 | 2913164113 | remind |
```

- 名单优先。`steer` 在运行中的下一步插入消息；`remind` 入队并在 Chat 忙时提醒有待处理消息；`queue` 安静入队；`none` 不入队、不唤醒。
- 名单中没有的发信人：@ 通知按所在吧是否被当前账号关注决定默认投递，通知所在吧在账号关注的贴吧列表（`/c/f/forum/like`）中默认走 `remind`，其他默认走 `queue`；私信没有所在吧，默认走 `queue`。插件将关注贴吧列表保存为 `states/<id>/followings.json`，每 24 小时最多刷新一次；刷新失败时保留旧副本并在 1 小时后重试。尚未绑定 Chat 时未配置通知按 `queue` 投递且不刷新关注列表。
- 发送成功后，插件把目标对话里的发送者记到 `states/<id>/recent-sends.json`（核心在创建 Chat 时初始化）。
- 每条原始入站 @ 通知或私信（包括 `delivery=none`）都会以一行 JSON 追加到 `states/<id>/messages.jsonl`，字段为 `at`、`account`、`id`、`peer`、`sender`、`scope`、`delivery`、`raw`；只保留最近 24 小时。`raw` 对 @ 通知是原始通知 JSON，对私信是归一化后的消息对象。

在 Chat 里回复时，`message` 工具目标使用该对话的频道地址即可：@ 通知为 `channel:tieba:<account>:mention:<tid>:<pid>`，私信为 `channel:tieba:<account>:<uid>`（对端 peer 就是发送者 UID，直接回复即可发私信）；要回复到其他帖子或用户，显式使用 `thread:<tid>`、`floor:<tid>:<pid>` 或 `dm:<uid>`。

## 限制与风控

- 只支持文本，不支持发图/视频；回复与私信均限制 1-400 字符。
- HTTP 请求串行并带默认 1.2 秒间隔；遇到“百度安全验证”会落盘熔断，默认 30 分钟后自动恢复（可手动删除 `states/plugins/tieba/cooldown.json` 提前解除）。
- 私信使用贴吧非公开 IM WebSocket 协议，并依赖 `openssl` 做 AES-256-ECB 加解密；登录态失效、协议变更或 `openssl` 缺失时私信收发会失败并记录在 worker 日志中，不影响 @ 通知轮询。
- 不包含 DSH 专属的人设、日记、风格库、记忆库、自演化、自动回帖配额或客服腔门禁；是否回复、回复什么由 agent 自行判断。
