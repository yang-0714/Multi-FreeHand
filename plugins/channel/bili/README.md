# Bilibili 插件

Multi-FreeHand 的 B 站渠道插件。插件自身提供 B 站私信、视频/动态/专栏等资源的评论与评论回复发送，以及私信、评论回复与 @ 通知的增量轮询、账号校验和聊天账号接入；更完整的 B 站能力依赖下面两个外部能力，并用同一份渠道账号凭证统一授权。

运行环境要求 Python 3.10+，且 `python3` 在 `PATH` 中；插件的运行时脚本、私信收发和轮询逻辑只使用 Python 标准库。以下外部能力按功能需要准备：扫码登录需要 `qrcode`，回复 `comment:*` 目标需要 `bilibili_api`，完整 `bili` CLI 能力需要 `bilibili-cli`。

## 外部依赖

| 外部能力 | 上游 | 本插件中的用途 | 版本 |
| --- | --- | --- | --- |
| `bilibili-cli`（命令 `bili`） | https://github.com/jackwener/bilibili-cli（PyPI 包 `bilibili-cli`） | 视频、用户、动态、搜索、收藏、历史、稍后再看、排行、热门、点赞/投币/三连等完整 CLI 能力 | 0.6.2 |
| `bilibili-api-python`（模块 `bilibili_api`） | https://github.com/Nemo2011/bilibili-api（PyPI 包 `bilibili-api-python`） | `bili-python` 下供 agent 直接调用评论发送/读取/删除、弹幕、私信会话、投稿、直播等 SDK 能力 | 17.4.2 |
| `qrcode` | PyPI 包 `qrcode` | `native.py qr` 生成扫码登录 PNG | 随 `bilibili-cli` 安装 |

`bilibili-api-python` 和 `qrcode` 是 `bilibili-cli` 的依赖；正常通过 `uv tool install bilibili-cli` 安装时会被一起装好。如果单独给账号配置了 Python 解释器，该解释器必须能 `import qrcode, bilibili_api`。

## 安装

在仓库执行 `pip install -e .` 会安装上面三个 Python 依赖。启动 runtime 或手动启用 B 站插件时，还会检查外部 `bili` 命令，以及每个账号实际使用的 Python 是否能导入 `qrcode` 和 `bilibili_api`。缺包时使用对应解释器补装；失败原因会显示在 Plugins 中，处理后可重新启用。也可以手动安装：

### 1. 安装 `bilibili-cli`

```bash
uv tool install bilibili-cli
```

安装后确认命令可用：

```bash
bili --version
bili --help
```

如果 `uv tool` 的 bin 目录不在 `PATH`，可以在账号配置的 `cli` 中填写绝对路径；如果账号配置了 `python`，插件还会自动查找该解释器同目录下的 `bili`。`bili` 缺失时，会把 `bilibili-cli` 安装到账号配置的 Python 环境。

`uv tool` 的安装目录可用 `uv tool dir` 查看，解释器通常位于 `<tool-dir>/bilibili-cli/bin/python`（部分环境为 `/opt/uv-tools/bilibili-cli/bin/python`）。

### 2. 准备 `bilibili_api` Python 解释器

如果直接使用 `bilibili-cli` 的 Python 环境，确认模块存在：

```bash
"$BILI_PYTHON" -c 'import qrcode, bilibili_api'
```

如果使用单独的解释器/虚拟环境，安装两个依赖：

```bash
python3 -m venv /opt/bili-python
/opt/bili-python/bin/pip install 'bilibili-api-python>=17.4.2,<18' qrcode
/opt/bili-python/bin/python -c 'import qrcode, bilibili_api'
```

ABox 当前实例的对应路径：

- 外部 CLI：`/root/xiaoyu-runtime-live/bili-python/bin/bili`（与账号 `python` 同目录，自动发现）
- SDK Python：`/root/xiaoyu-runtime-live/bili-python/bin/python`

ABox 重启后 `/usr` 和 `/opt` 下的内容不会保留，`bili` 与依赖放在 `/root` 下的虚拟环境中可以继续使用。

### 3. 配置账号（`states/plugins/bili/config.json`）

```json
{
  "accounts": {
    "<account>": {
      "title": "Bilibili:昵称",
      "cli": ["bili"],
      "python": "/root/xiaoyu-runtime-live/bili-python/bin/python",
      "poll": {
        "enabled": true,
        "intervalMs": 30000,
        "replayUnread": false
      }
    }
  }
}
```

- `cli`：外部 `bilibili-cli` 命令数组，默认 `["bili"]`；也可填绝对路径。未配置或不在 `PATH` 时，会查找账号 `python` 同目录下的 `bili`。
- `python`：运行 `bili-python` 和二维码生成的 Python 解释器；未填写时会读取 `cli` 命令的 Python shebang。
- `baseURL`、`apiURL`、`passportURL`、`navURL`：私信 API、Web API（评论回复与 @ 通知等）、Passport 扫码、账号信息地址，默认官方地址。
- `poll`：B 站私信、视频评论回复与 @ 通知的轮询配置。

## 授权

在 Web 的 B 站账号弹窗扫码登录后，插件只写一份凭证文件：

```text
<home>/states/plugins/bili/accounts/<account>.json   (0600)
```

字段：`sessdata`、`bili_jct`、`ac_time_value`、`buvid3`、`buvid4`、`dedeuserid`、`saved_at`。设备标识单独保存在同目录的 `<account>.device.json`（0600），由评论发送或 `bili-python` 首次需要时自动补齐。

这一次登录会同时授权两个外部能力，不需要再单独执行 `bili login`：

1. **外部 `bili` CLI**：`<home>/bin/bili` 是插件 shim（`auth.py`）。运行时会解析当前 Chat 的 B 站账号，把同一份凭证写到账号沙箱
   `<home>/states/plugins/bili/cli-home/<account>/.bilibili-cli/credential.json`（0600），设置 `HOME` 为该沙箱后执行真实 `bilibili-cli`。外部 CLI 从 `~/.bilibili-cli/credential.json` 读取凭证。
2. **`bilibili_api` SDK**：`<home>/bin/bili-python` 是插件 shim（`sdk.py`）。运行时同样解析账号并准备上述沙箱，设置 `HOME`、`BILI_CREDENTIAL_FILE` 和 `PYTHONPATH` 后执行账号配置的 `python` 解释器。脚本里通过 `bili_auth.credential()` 获取当前账号的 `bilibili_api.utils.network.Credential`，不需要也不应该把密钥写进命令行或源码。

插件自身的私信收发/轮询、账号校验和二维码生成也读取同一份 `states/plugins/bili/accounts/<account>.json`。

如果登录失效，在 Web 账号弹窗重新扫码即可同时刷新上述两边；不要在 agent 里另行执行 `bili login` 覆盖沙箱凭证。

## 使用

### 渠道脚本

```bash
cat agents/<chat-id>/skills/bili/SKILL.md
python3 agents/<chat-id>/scripts/bili_verify.py '{"account":"<account>"}'
```

`send` 的 `target` 支持：

| target | 含义 |
| --- | --- |
| `<uid>` | 向该 UID 发送私信（支持 `text` / `image`） |
| `comment:<video>` | 在视频下发表新评论（`text`） |
| `comment:<video>:<root>` | 回复视频根评论 `<root>` |
| `comment:<video>:<root>:<parent>` | 回复视频楼中楼中的 `<parent>`（属于根评论 `<root>`） |
| `comment:<kind>:<id>` | 在动态/专栏/音频等资源下发表新评论（`text`） |
| `comment:<kind>:<id>:<root>` / `comment:<kind>:<id>:<root>:<parent>` | 回复该资源的根评论 / 楼中楼 |

`<video>` 支持 BVID（`BV...`）、`av` 号和数字 aid。非视频资源的 `<kind>` 支持 `dynamic`（17）、`dynamic_draw`（11）、`article`（12）、`audio`（14）、`audio_list`（19）、`activity`（4）、`black_room`（6）、`manga`（22）、`cheese`（33）或 `type<business_id>`；`<id>` 是对应的数字资源 ID（如动态/opus ID、cvid、auid）。评论与评论回复通过账号 `python` 环境中的 `bilibili_api.comment.send_comment` 发送，只支持文本。

评论发送会做以下保护：

- 发送前检查账号等级；LV0 账号直接拒绝并提示先完成 B 站等级测试。
- 自动把 `@` 后的空白去掉（`@ 昵称` → `@昵称`），避免 @ 只成为普通文字。
- 发完后通过 `x/v2/reply/detail` 复核评论状态：`state=0` 为公开；`state=17` 等非零状态视为仅自己可见，回执 `sent` 记为 `"unknown"` 并暂停评论写操作 2 小时。
- 遇到 B 站风控错误码 `-352`、`-412`、`-509`、`12015` 时暂停评论写操作 30 分钟；连续评论之间至少间隔 10 秒。
- 设备标识（`buvid3`、`buvid4`、`b_nut`、`_uuid`、`bili_ticket`）持久化在 `states/plugins/bili/accounts/<account>.device.json`，评论发送、`bili` CLI 沙箱和 `bili-python` 共用同一套设备标识。

```bash
python3 agents/<chat-id>/scripts/bili_send.py '{"target":"<uid>","text":"hello"}'
python3 agents/<chat-id>/scripts/bili_send.py '{"target":"comment:BV1...","text":"hello"}'
python3 agents/<chat-id>/scripts/bili_send.py '{"target":"comment:BV1...:<root>:<parent>","text":"hello"}'
python3 agents/<chat-id>/scripts/bili_send.py '{"target":"comment:dynamic:<id>:<root>","text":"hello"}'
```

### 收信与对称回复

`poll` / `listen` 会同时增量轮询：

- 私信会话（`/session_svr/v1/session_svr/get_sessions` + `fetch_session_msgs`）：入站 peer 为对方 UID。
- “回复我的”评论回复通知（`/x/msgfeed/reply`）：入站 peer 为 `comment:<aid>:<root>[:<parent>]`（视频）或 `comment:<kind>:<id>:<root>[:<parent>]`（动态/专栏等）。通知原始负载原样进入 Chat，直接对收到的地址使用 `message` 工具即可回复该条评论；`send` 会按 peer 中的资源类型 / ID / `root` / `parent` 调用 `comment.send_comment`，与私信一样来回对称。
- “@我的”评论通知（`/x/msgfeed/at`）：入站 peer 同样为上述对称地址（顶层评论 @ 时 `<root>` 为被 @ 的那条评论 ID），回复方式与评论回复一致。

首次轮询只为历史建立游标，不重放旧消息/旧回复/旧 @ 通知；`poll.replayUnread` 为 true 时首次会纳入当前列表中的内容。

轮询还会在 `state.json` 的 `pollHealth.<account>` 保留最近阶段、原因、`lastProgressAt`、有界 `progressCount` 与 `incomplete` 标记，便于诊断请求超时或进程重启。该记录仅用于观测，不推进游标、不清除 `pollInFlight`，也不会触发自动重放。

### 普通消息投递

要改变某个会话里某位发信人的投递方式，编辑 B 站 Chat 的 agent 文件夹（`current.md` 同目录）下的 `delivery.md`。文件是一张 Markdown 表格，三列依次是会话 peer（私信为对方 UID，评论为 `comment:<...>` 对称地址）、发信人 UID 和投递方式：

```markdown
| peer | sender | mode |
| --- | --- | --- |
| 431369758 | 431369758 | remind |
| comment:123:50 | 431369758 | queue |
```

名单优先。`steer` 在运行中的下一步插入消息；`remind` 入队并在 Chat 忙时提醒有待处理消息；`queue` 安静入队；`none` 不入队、不唤醒。

名单中没有的发信人按是否被当前账号关注决定默认投递：发信人在账号的关注列表中（`/x/relation/followings`）默认走 `remind`，其他默认走 `queue`。插件将关注名单保存为 `states/<id>/followings.json`，每 24 小时最多刷新一次；多页刷新会记录断点以便轮询进程重启后继续，刷新失败时保留旧副本并在 1 小时后重试。尚未绑定 Chat 时未配置发信人按 `queue` 投递且不刷新关注名单。`agents/<id>/delivery.md` 由核心在创建 Chat 时生成，新建时只有表头；修改从下一条消息生效，删除对应行即恢复默认规则。

B 站插件收到的每条原始入站消息（私信、评论回复、@ 通知，包括投递结果为 `none` 的消息）都会以一行 JSON 追加到 `states/<id>/messages.jsonl`。每行字段为 `at`（毫秒时间戳）、`account`、`id`、`peer`、`sender`、`scope`、`delivery`（最终投递方式）和 `raw`（B 站接口返回的原始消息行）。Agent 可直接读取该文件查看历史消息；并发写入由同目录的 `.messages.lock` 保护。记录最多保留 24 小时，超过 1 天的消息会在下次写入归档时被丢弃。

### 外部 `bili` CLI

当前 Chat 的 `PATH` 中 `bili` 会指向账号 shim，直接使用即可：

```bash
bili --help
bili video BV1... --comments --json
bili search "关键词" --json
bili user <uid> --json
```

### `bilibili_api` SDK

在 B 站 Chat 中通过 `bili-python` 执行脚本，解释器由账号 `python` 配置决定，并自动带上当前账号沙箱：

```bash
bili-python - <<'PY'
import asyncio
from bili_auth import credential
from bilibili_api import user

async def main():
    me = await user.get_self_info(credential())
    print(me.get("name"))

asyncio.run(main())
PY
```

插件 `send` 已覆盖视频、动态、专栏等资源的评论和评论回复；需要更细的 SDK 控制（例如带图评论、删除、点赞评论）时也可直接用 SDK：

```bash
bili-python - <<'PY'
import asyncio
from bili_auth import credential
from bilibili_api import comment
from bilibili_api.utils.aid_bvid_transformer import bvid2aid

async def main():
    result = await comment.send_comment(
        text="hello",
        oid=bvid2aid("BV1..."),
        type_=comment.CommentResourceType.VIDEO,
        credential=credential(),
    )
    print(result)

asyncio.run(main())
PY
```

`send_comment` 的 `root` / `parent` 用于回复楼中楼；写操作是一次性副作用，超时或结果未知时不要自动重试，先检查对应评论区。

- `bili-python <args...>` 的参数原样传给配置的 Python 解释器，例如 `bili-python -c '...'`、`bili-python script.py`。
- 只有在已配置的 B 站 Chat 账号上下文中可用；账号或凭证缺失会拒绝回退，不会使用其他账号或全局凭据。

## 能力边界

- `bilibili-cli` 和 `bilibili-api-python` 调用的是 B 站 Web 端 HTTP 接口，不是官方开放平台 API；接口和风控可能变化，升级上游包后需要重新验证。
- 只读公开能力（视频信息、搜索、排行榜、公开评论等）不强制登录；账号私有读取需要 `sessdata`；评论/私信/动态/点赞/投币/弹幕/投稿等写入操作通常还需要 `bili_jct`，由 `sessdata` + `bili_jct` 共同完成 CSRF 校验。
- 发送评论、私信、动态等是真实平台写操作，可能受频率限制或风控拒绝；不要把 `bili-python` 或外部 CLI 用于未经确认的批量操作。
