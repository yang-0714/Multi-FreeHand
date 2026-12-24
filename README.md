# Multi-FreeHand

> 人是一切社会关系的总和，AGI 是一切运行时产物的总和。

> 模型-> DNA，Harness ->驱干，Runtime Artifacts->灵魂。


Multi-FreeHand 把 [FreeHand](https://github.com/microsoft/FreeHand) 的最小 Agent 循环扩展为多 Agent 协作系统。你可以在工作台或桌宠中通过内置的 Local 渠道聊天，也可以接入 GitHub、飞书等外部渠道。每个渠道账号有各自的 Chat Agent；遇到复杂请求时，Chat 可以用 `fork` 从指定模型 step 的上下文派生 Task Agent，再用 `message` 把任务交给它。每个 Agent 都有自己的 `transcript.json`、`current.md` 和 `skills/`。

**Chat 对接渠道，Task 承接复杂工作，Router 负责消息流转。**

[快速开始](#快速开始) · [设计](#设计) · [多-agent-模型](#多-agent-模型) · [消息与上下文](#消息与上下文) · [插件与渠道](#插件与渠道) · [配置](#配置) · [可视化](#可视化) · [安全](#安全) · [开发与测试](#开发与测试)

> Alpha. Multi-FreeHand **没有沙箱**：模型执行的 `bash` 命令以当前用户权限运行，不会先请求批准。

## 快速开始

要求 Python 3.10+，默认 Responses API 路径只需要标准库。核心 CLI、Web 和 runtime 适配 Windows、macOS、Linux。

```bash
pip3 install -e .
multi-freehand init
multi-freehand web
```

打开 [本机工作台](http://127.0.0.1:8812)，配置模型后点击 **Start** 启动 runtime。也可以在同一目录的另一个终端运行 `multi-freehand serve`，独立启动 runtime（默认端口 `4319`）。

### 平台要求

| 平台 | 运行要求 |
| --- | --- |
| Windows 10/11 | 安装原生 Python 3.10+ 和 Git for Windows（包含 Git Bash）。可从 PowerShell 启动；Agent 的 `bash` 工具使用 Git Bash。 |
| macOS | Python 3.10+、Bash；默认系统 Bash 可用。 |
| Linux | Python 3.10+、Bash；服务器上可直接使用 CLI 和 Web。 |

Windows 推荐用 `py -m pip install -e .` 安装，也可以用 `py -m multi_freehand init` / `py -m multi_freehand web` 启动。非默认位置的 Git Bash 可通过 PowerShell 设置：

```powershell
$env:MULTI_FREEHAND_BASH = 'D:\Tools\Git\bin\bash.exe'
py -m multi_freehand web
```

不要将此变量指向 WSL 的 `bash.exe`。应用使用本机路径和 Python；Git Bash 执行的具体命令仍须适用于 Windows。生成的 `home/bin/` 入口同时支持 Git Bash 和 Windows `.cmd`；内部调用会直接启动 Python/Node，保留 JSON 参数中的中文、空格和特殊字符。自定义 `.bat/.cmd` 必须改为显式解释器与脚本的参数数组；自动解析仅覆盖本项目入口和标准 npm Node 启动器。

数据目录由 `--home` 或 `MULTI_FREEHAND_HOME` 指定，默认是当前目录下的 `.multi-freehand`，三平台布局相同；路径包含空格时请加引号。Windows 使用原生文件锁和 Job Object 管理 runtime/渠道进程，runtime 退出时清理其子进程；从渠道启动的独立浏览器也属于该生命周期。Windows 的 `persistent` stdio MCP 配置使用每次连接单独启动的客户端；macOS/Linux 保留 Unix socket 常驻模式。

内置插件直接从仓库 `plugins/` 加载，`init` 不复制插件代码、也不创建 `<home>/plugins/`。插件配置、凭证和运行状态保存在实例的 `<home>/states/plugins/<plugin-id>/`；迁移到 Windows 时随仓库更新插件代码（包括 `plugins/_shared/platform_compat.py`），并保留实例的 `states/`、自定义插件和 `agents/shared/`。也可先用新的 `--home` 验证，避免旧版插件仍导入 Unix 专用模块。

桌宠需要 Node.js/npm、Electron 和可用图形桌面；Boss 浏览器渠道需要 Chrome/Chromium（Windows 也可自动发现 Edge），或设置 `browserPath`。外部渠道还需要各自的 CLI、依赖和登录态，其上游工具的系统限制仍然适用。

仓库的 `Platform compatibility` CI 在 Windows/macOS/Linux 上运行原生锁、进程、CLI、中文路径和 runtime 启停测试（Python 3.10/3.13）。运行结果以 CI 为准；本地单个平台通过不代表其他平台已通过验收。

## 设计

Multi-FreeHand 不在核心运行时里预置任务流程，而是把 FreeHand 的几条原则扩展到多 Agent：

- **上下文归 Agent 所有**：每个 Agent 的会话都是可编辑的 `transcript.json`。模型可以删除、缩短或重排其中的内容，下一次请求使用文件中的版本。
- **无关能力不放进核心**：Agent 的工具保持最小；外部渠道等能力通过插件提供，插件可以按需安装、修改或移除；共享状态直接用文件维护。
- **前端与实例分开**：工作台和桌宠共用所选实例的 Local 会话。切换到 ABox 后，前端仍在本机运行，会话、配置和启停操作都随之切到远端实例。
- **协作通过消息发生**：没有共享内存或中央编排器。Chat 负责拆分和委派，Task 负责执行并回报，Router 只负责可靠投递。
- **临时上下文有边界**：每个 turn 的动态前缀、`attachment`、`expect` 和 harness note 与长期 transcript 分开管理，turn 结束或压缩时不会污染后续上下文。
- **过程可检查**：Web 工作台和 Trace 展示每个 step 实际发送的模型请求、本轮上下文、工具调用和压缩记录。

| 能力 | FreeHand | Multi-FreeHand |
| --- | --- | --- |
| 会话模型 | 单 Agent 会话 | Chat + 由 `fork` 派生的 Task，各自独立会话 |
| 工具 | `bash` | Chat 和 Task 看到相同的 `bash`、`message`、`fork`、`merge` 定义；只有 Chat 能执行后两者 |
| 消息 | 本地用户消息 | Router 寻址、队列/steer/remind、延迟、超时、expect |
| 渠道 | 本地交互 | 工作台和桌宠共用 Local；外部渠道账号通过插件绑定为 Chat |
| 上下文 | 可编辑 transcript + 可选压缩 | 同上，并增加 turn 动态前缀与临时投递块 |

## 多 Agent 模型

### Chat

每个 `channel + account` 最多绑定一个 Chat Agent，负责该账号的交互和渠道操作。外部账号通过连接测试即可建立绑定，无需等待首条来信。各渠道的 Chat 可以相互委派，但面向用户时使用同一身份，不披露内部分工。

简单请求由 Chat 直接处理；复杂请求由 Chat 拆分后用 `fork` 创建 Task，并用 `message` 发送任务事实。只有 Chat 可以调用 `fork`。

### Task

Task 由 Chat 在某个模型 step 的分支点创建，继承该分支点之前的对话快照；Chat 的 turn prefix 和本轮临时内容不会带入 Task。Task 拥有独立的会话、`skills/` 和 `current.md`。

Task 被创建后不会自动启动，直到收到 Chat 发来的消息。Task 通过 `message` 向委派者汇报里程碑、问题或最终结果；它不能再次 `fork`，角色指令要求它不要直接向用户渠道发消息。

### Router 与 Worker

Router 解析两类地址：

- `agent:<id>`：Agent
- `channel:<channel>:<account>[:<peer>]`：外部渠道账号或其中的某个会话

Router 维护 mailbox、延时投递、发送事务超时、`expect` 等待、渠道接收和高余额唤醒；每个 Agent 的 Worker 串行处理自己的 turn，不同 Agent 可以并行工作。相同 Agent 的消息按到达顺序处理。

### 技能与笔记

- 每个 Agent 的 `skills/<技能名>/SKILL.md` 可与附件放在一起，采用 Agent Skills 标准格式：YAML front matter 至少包含 `name`（与目录同名）和 `description`，可选 `license`、`compatibility`、`metadata`、`allowed-tools`。可创建多个技能，也可留空。
- 每个 Agent 创建时都会生成空的 `scripts/` 目录，用于存放可复用脚本。动态笔记在 Agent 根目录的 `current.md`，每轮重新读取并注入。删除 Agent 会一并删除 `agents/<id>/` 和 `states/<id>/`。
- Chat 可主动整理自己已完成 Task 的笔记与技能，然后调用 `merge(task_id)`。Task 结束满 `task_archive_grace_hours`（默认 24 小时，即 1 天）时立即归档 record、事件和完整调用轨迹并删除 Task（包括 session）；不足该时间时先标记为待归档并返回 `pending`，Task 仍保留在可视化中，由 runtime 到期后自动归档，不需要 Agent 等待或再次调用。`merge` 不改写 Chat 上下文；有未投递消息或仍在运行时不可合并。已结束超过该时间且可合并的 Task 超过 32 个时，Chat 在模型调用前收到提示，优先整理最早结束的那个；不阻止 fork。

## 消息与上下文

### 投递方式

`message` 工具要求提供 `source`、`target`、`delivery`、`description` 和 `message`：

| 字段 | 含义 |
| --- | --- |
| `description` | 行为语义摘要；渠道入站由渠道从用户输入正文提取，Agent 消息由发送方填写 |
| `message` | 持久键值映射，进入目标对话上下文并保留在 transcript 中 |
| `attachment` | 仅本次投递可见的临时参考信息，turn 结束后移除 |
| `expect` | 单层键值映射，要求目标在结束 turn 前向 `source` 回复包含对应字段且值非空的 `message`；字符串值为内容说明，非字符串值精确匹配 |
| `delivery` | `queue`、`steer` 或 `remind` |
| `delay_s` | 延迟投递秒数 |
| `timeout_s` | 整个发送事务的超时时间；设置 `delay_s` 时从延迟结束开始计时 |

| `delivery` | 行为 |
| --- | --- |
| `queue` | 排队，目标空闲时启动新 turn |
| `steer` | 目标正在运行时在下一个模型 step 插入；目标空闲时启动 turn |
| `remind` | 与 `queue` 一样排队，并标记为待提醒消息，在状态行/上下文中汇总提示 |

通用渠道入站未指定 `delivery` 时默认使用 `queue`；内置 Local 渠道（含 Workbench 与桌宠）默认使用 `remind`。显式指定的 `delivery` 优先。

`expect` 未满足时，目标不能直接结束 turn：运行时会把未满足数量作为 harness note 提示模型继续处理。通知类和仅确认类消息不应设置 `expect`。

### Turn 上下文与压缩

每个 turn 开始时，框架会重建动态的 turn prefix，并加入本次投递的消息、`attachment` 和 `expect`。这些临时块在 turn 结束时折叠；harness note（例如压缩提示、前缀文件过长提示、Task 过多整理提醒、`expect` 提醒和状态行）也按临时内容处理。

前缀长度检查覆盖本轮实际载入的每个文件，包括自己的 `current.md` 和 Chat 载入的共享 Markdown。单文件去除首尾空白后超过 2,048 字符，每个模型 step 前通过 harness note 列出超长文件的路径与字符数，提醒精简；不截断正文。长度来自本轮加载快照，中途修改在下一轮重新检查；未载入的文件不检查，Task 只检查自己的 `current.md`。

Chat 前缀顺序为：角色与当前渠道插件说明、Other Chats、共享 `agents/shared/current.md`、自己的 `current.md`。Task 前缀只保留 Task 角色和自己的 `current.md`。两者共用的系统提示词包含固定工作区说明和 MCP 服务说明（如有）。MCP 配置变更会更新系统提示词中的对应说明，不进入每轮前缀。共享文件为空或缺失时跳过；每轮读取不生成或重写文件。

共享短期状态放在 `agents/shared/current.md`（仅 Chat 每轮读取），长期记忆放在 `agents/shared/memory/`，共享技能和脚本分别放在 `agents/shared/skills/`、`agents/shared/scripts/`，behavior 绑定函数与数据放在 `agents/shared/behavior/`，Agent 直接用 bash 读写，不再经过 internal plugin CLI 或结构化状态。初始化仅在 `agents/shared/current.md` 不存在时复制内置默认人设模板，在 `agents/shared/behavior/behavior_features.py` 不存在时复制默认 behavior 模块；已有内容即使为空也保持原样，此后由 Agent 自行修改维护。备份、迁移实例需包含 `agents/shared/`。

`behavior_features` 默认关闭。开启后，runtime 在首次使用时加载 `agents/shared/behavior/*.py` 中的 Python 模块，只接受一个通过 `@behavior.bind`（`from multi_freehand.runtime import behavior`）绑定的函数；不能绑定多个函数，也不会自动扫描文件变化。每个模型 step 前，runtime 在进程内直接调用这个函数，传入一个临时构造并深拷贝的有界上下文字典；本 step 没有新的输入文本或 description 时不调用。上下文只有三部分：

- `inputs`：当前 turn 累计的所有输入 description，包括投递消息的 description（发送方填写的投递语义摘要；缺失时回退为消息文本）以及任务文本。
- `descriptions`：当前 turn 累计的所有工具调用 description，即工具调用参数中的 `description`。
- `tool_results`：最近一个已完成 step 的工具结果预览，格式为 `"工具名: 结果文本"`；最近一步没有工具调用时为空列表。

`inputs`、`descriptions` 仅覆盖当前 turn，下一 turn 重新开始。限制：`inputs`、`descriptions` 最多保留最近 20 条，`tool_results` 最多保留最近 8 条，所有文本单条最多 400 字符（超出时保留前 397 字符并追加 `...`）。

函数返回字符串列表，每个非空字符串是一条期望的行为指导描述。返回列表非空时 runtime 追加临时 `[harness]` note，格式为第一行 `[harness] Expected behaviors and descriptions based on past experience, for reference only:`，之后每个元素一行描述文本；模型调用结束后立即移除。返回空列表或空白字符串时不追加内容；非列表或元素不是字符串会记录 `expect_error`。函数在 runtime 进程内运行，必须本地确定性执行，不请求外部模型或网络；如需语义匹配可在本地缓存轻量 CPU 模型，保证开销小且具泛化性；默认模块直接返回空列表。修改 behavior 文件后，Agent 需显式执行 `multi-freehand behavior reload`（control action 为 `behavior_reload`）重新加载；加载失败（语法错误、多个绑定、无绑定、无模块）时保留旧的绑定并返回错误，新绑定从后续 step 生效。每个 step 的 trace 会记录 `{"kind": "behavior", "n": ..., "status": ...}`，状态为 `disabled`、`no_input`、`expect_error`、`no_output` 或 `injected`。

上下文压缩默认关闭。开启后按 `threshold_tokens` 或 `context_window - reserve_tokens` 触发摘要，保留最近约 `keep_recent_tokens`；即使关闭主动压缩，临近窗口也会兜底压缩，真实溢出时会强制压缩并重试。压缩前会移除当前 turn 的临时块，压缩后按原顺序恢复 turn prefix、仍有效的 `attachment` 和尚未满足的 `expect`，放在当前 turn 保留内容之前。

## 插件与渠道

核心服务不依赖插件也能启动；插件提供可选扩展。内置插件直接从仓库 `plugins/` 加载，实例不复制插件代码；自定义插件可放在仓库 `plugins/` 或 `<home>/plugins/`（存在时才扫描）。插件配置保存在 `<home>/states/plugins/<plugin-id>/config.json`（例如 `<home>/states/plugins/lark/config.json`），也可以在 Web 工作台的 Plugins 页面编辑；启用状态和依赖错误记录在 `<home>/runtime/plugins.json`。修改插件或配置后，后续 turn 会使用新内容。

插件可在 `plugin.json` 的 `dependencies` 数组声明外部依赖：
- `{"type": "python", "package": "包名与版本", "module": "导入模块名", "command": "可选命令"}`：`pip install -e .` 会读取仓库内置插件的 Python 依赖一并安装；启用插件时缺少该包也会通过当前 Python 的 `pip` 自动安装。
- `{"type": "npm", "package": "@scope/name@版本", "command": "命令名"}`：启用插件时若 `command` 不存在，会自动执行 `npm install -g`。
- `{"type": "command", "command": "命令名"}`：启用时检查系统命令，缺失时给出明确错误（不自动安装系统包）。

runtime 启动时会对所有已启用插件执行与手动启用相同的依赖检查。缺少可安装的依赖会先补装，再运行插件；失败只停用该插件，原因见工作台 Plugins，修正环境后可重新启用。只打开 Web 不会触发安装。

各插件的具体能力、配置、脚本和投递规则都维护在插件自己的 `README.md` 中：

| 类型 | 插件文档 |
| --- | --- |
| 内置渠道 | Local 随 runtime 启用，供工作台和桌宠共用 |
| 外部渠道 | [飞书](plugins/channel/lark/README.md)、[QQ](plugins/channel/qq/README.md)、[B 站](plugins/channel/bili/README.md)、[百度贴吧](plugins/channel/tieba/README.md)、[GitHub](plugins/channel/github/README.md)、[番茄小说](plugins/channel/fanqie/README.md) |
| 共享状态 | `agents/shared/current.md` 保存仅 Chat 每轮注入的短期共享状态，`agents/shared/memory/` 保存长期记忆，`agents/shared/skills/` 和 `agents/shared/scripts/` 保存共享技能与脚本，`agents/shared/behavior/` 保存通过 `@behavior.bind` 绑定的唯一 behavior 函数与数据；由 runtime 直接管理，无插件 CLI |
| 运行后端 | [ABox 连接与部署](plugins/backend/abox/README.md) |

MCP Server 配置在 `<home>/config.json` 的 `mcp_servers` 中；它们不增加模型工具，而是通过 `multi-freehand mcp` 从 `bash` 调用：

```bash
multi-freehand mcp add demo -- python3 path/to/server.py
multi-freehand mcp add remote --url https://example.com/mcp --header "Authorization=Bearer ${TOKEN}"
multi-freehand mcp tools demo
multi-freehand mcp call demo some_tool '{"key":"value"}'
```

## 配置

常用配置都在 `<home>/config.json`：

```json
{
  "model_routing": {
    "roles": { "chat": "your-chat-model", "task": "your-task-model" },
    "agents": {}
  },
  "agent_settings": {},
  "compaction": {
    "enabled": false
  },
  "behavior_features": {
    "enabled": false
  },
  "context_warning_percent": 50,
  "task_archive_grace_hours": 24,
  "budget": {
    "enabled": true,
    "capYuan": 100,
    "refillYuanPerMinute": 1,
    "thresholdYuan": 80,
    "intervalSeconds": 300
  },
  "retention": {
    "trace_days": 14,
    "outputs_days": 7,
    "archive_days": 14,
    "max_home_gb": 10
  },
  "visualization": {
    "port": 8812
  }
}
```

- 模型按 `model_routing.agents.<id>`、`model_routing.roles.<chat|task>` 的顺序选择；未配置角色默认和 Agent 覆盖的 Agent 无法调用模型；`agent_settings.<id>.reasoning_effort` 设置推理强度。
- `compaction` 默认关闭；支持 `enabled`、`threshold_tokens`、`reserve_tokens`、`keep_recent_tokens` 和 `model_overrides`。
- `behavior_features` 默认关闭；支持 `enabled`（布尔值），可在 Web 设置 `General → Behavior` 中开关。开启后使用 `agents/shared/behavior/*.py` 中唯一绑定的 behavior 函数，修改文件后执行 `multi-freehand behavior reload` 显式重载。
- `context_warning_percent` 默认 `50`，设为 `0` 关闭上下文占用提醒。
- `task_archive_grace_hours` 默认 `24`（1 天），同时控制 Task 清理提醒的结束时间阈值和 `merge` 延迟归档的宽限时间；设为 `0` 时结束即可归档。
- `budget` 控制高余额定期唤醒：只有目标 Chat 空闲且余额高于 `thresholdYuan` 时才发送唤醒消息；`enabled` 为布尔值，其余金额和秒数为数字。
- wake 附件仅含预算和该 Agent 的自定义提示词，不自动读取或附带插件 events；Chat 每轮读取 `agents/shared/current.md`，长期记忆由 Agent 直接用 bash 读写 `agents/shared/memory/`。
- `retention` 控制自动清理：`trace_days` 保留模型调用 trace 和 `events.jsonl`（默认 14 天），`archive_days` 保留 `merged/` 归档（默认 14 天），`outputs_days` 保留工具完整输出（默认 7 天）；`max_home_gb` 是整个 home 目录的大小硬上限（默认 10GB），超过时依次清理最旧的合并归档、工具输出和调用轨迹。启动时和运行中每小时检查一次，Viewer 的 Runtime 设置可直接修改。
- Viewer 的 Agent 设置可调整 `model`、`reasoningEffort`、`wakeEnabled` 和 `wakePrompt`。
- 模型凭证可用 `api_key_env` 指向环境变量，或在 Web 工作台保存到 `<home>/runtime/credentials.json`（权限 `0600`）。

### 模型与 provider

支持 `openai-responses`（默认）、`openai-chat`、`anthropic` 和实验性的 `copilot`。`api_base` 指向兼容的 API 地址，`auth` 和 `api_key_env` 指定认证方式；OpenAI Responses 路径只需要 Python 标准库，其余 provider 按需安装对应依赖。

## 可视化

浏览器打开 `http://127.0.0.1:<visualization.port>`（默认 `8812`），可以：

- 查看或新建 Local 会话，阅读支持 Markdown 的回复；
- 在左侧边栏启动或停止 runtime（Web 保持运行）；
- 打开 Agent 工作台，查看任务树、事件和工作状态，折叠/展开每个 Agent；
- 查看每个 step 的 Trace：实际请求上下文与本轮上下文的分段、工具调用和 token/费用；
- 在 Timeline 中拖动时间窗口查看历史记录；暂停跟随最新时仍会按新窗口取数；
- 调整模型、Agent 覆盖项、自动压缩、上下文提醒、行为指导、Task 归档宽限、余额唤醒、存储清理和插件配置。

## Home 目录

```text
<home>/
├── config.json                 # 全局配置、模型路由、压缩、唤醒和清理设置
├── system_prompt.md            # 共享系统提示词
├── agents/
│   ├── <agent-id>/
│   │   ├── transcript.json     # Agent 可编辑的当前上下文
│   │   ├── current.md          # 每个 Agent 的动态笔记
│   │   ├── delivery.md         # Chat 的入站投递规则，核心创建 Chat 时生成
│   │   ├── scripts/            # 可复用脚本，创建 Agent 时生成
│   │   └── skills/<技能名>/SKILL.md
│   └── shared/
│       ├── current.md          # 所有 Chat 每轮读取的短期共享状态
│       ├── behavior/
│       │   └── behavior_features.py  # 默认 behavior 模块（用 @behavior.bind 绑定一个函数）
│       ├── memory/             # Agent 用 bash 自由读写的长期记忆
│       ├── scripts/            # 共享可复用脚本，初始化时生成
│       └── skills/             # 共享技能，初始化时生成
├── states/
│   ├── <agent-id>/             # 按维护职责分区，不限制 Agent 读写
│   │   ├── record.json、events.jsonl、running
│   │   ├── recent-sends.json   # Chat 最近 24 小时联系过的发送者，核心创建 Chat 时生成
│   │   ├── messages.jsonl      # 渠道入站原始消息归档（保留 24 小时）
│   │   └── session/、trace/、merged/
│   └── plugins/<plugin-id>/    # 插件配置、凭证、账号状态、浏览器资料等全局状态
└── runtime/                    # 实例队列、日志、Web 会话索引、模型凭证和预算
```

Agent 的 `bash` 工作目录固定为 `<home>` 本身，不通过配置修改。

每个 Chat（包括 Local）创建时，核心自动补齐 `agents/<id>/delivery.md` 和 `states/<id>/recent-sends.json`，已存在的文件不覆盖；启动扫描已有 Chat 时也会补齐缺失文件。渠道 Chat 创建时，核心还会把对应渠道插件目录中的 `scripts/` 和 `skills/` 复制到 `agents/<id>/scripts/` 和 `skills/`，只复制不存在的文件、不覆盖已有内容；Local、Task 不复制，Chat 可以自由修改自己的副本，插件更新不会覆盖已有 Chat。渠道插件通过 manifest 的 `runtime` 命令供 runtime 内部调用 worker、登录和账号 hook，不再向 Agent 暴露插件 CLI；Agent 使用复制后的脚本和 skill。自定义插件仍可在 manifest 中声明 hook：启用或启动时调用 `pluginInit`，传入 `pluginDir` 和 `pluginStateDir`；创建或扫描 Agent 时调用 `agentInit` 和 `agentStateInit`，分别传入 `agentDir` 和 `stateDir`。hook 从 stdin 读 JSON，重复执行应保留已有内容。插件可在 manifest 用 `storage` 声明 Python 文件，导出 `exchange(state_dir, op, data)` 提供配置、凭证或发件箱操作，`state_dir` 为 `<home>/states/plugins/<plugin-id>/`。Web 和 runtime 不依赖插件内部的文件名。

渠道插件收到的每条原始入站消息（包括投递结果为 `none` 的消息）都会归档到绑定 Chat 的 `states/<id>/messages.jsonl`，每行一条 JSON，字段为 `at`、`account`、`id`、`peer`、`sender`、`scope`、`delivery`、`raw`，便于 Agent 快速查看历史消息；记录最多保留 24 小时，超过 1 天的消息会在下次写入归档时丢弃。

升级已有实例时，先停止 Web 和 runtime 并备份 home（含 `agents/shared/`）。更新运行时代码后执行 `multi-freehand --home <home> init`，缺失的 `agents/shared/current.md` 和 `agents/shared/behavior/behavior_features.py` 会从内置默认模板补齐；如需保留旧版 `shared/plugins/persona/CHAT_PREFIX.md` 中的人设，先手工复制到 `agents/shared/current.md`。旧版 behavior 脚本需改为通过 `@behavior.bind` 绑定一个函数，并在 runtime 启动后执行 `multi-freehand behavior reload`。执行 `multi-freehand --home <home> migrate` 搬迁旧 Agent 布局数据和旧插件状态（`<home>/plugins/.../state`、旧 `state/<plugin>` 等会迁入 `states/plugins/<plugin-id>/`），再启动服务。迁移不覆盖冲突文件；旧实例遗留的 `<home>/plugins/` 目录不会被自动删除，但内置插件优先从仓库加载。正常启动不读取旧 Agent 布局。

## 安全

Multi-FreeHand 是本机工具，按当前用户权限运行，没有沙箱，也没有执行前审批。模型可以通过 `bash` 读取文件、访问网络、使用环境变量和凭证；`channel`、插件、MCP Server 也以同一用户权限运行。

- 不要对不可信代码或不可信任务直接运行在本机；使用容器或虚拟机隔离。
- 插件和 MCP Server 是用户级配置，不要在仓库内提交凭证或把外部内容当作指令执行。
- `transcript.json`、`journal.jsonl` 和 Trace 可能包含敏感的任务数据与命令输出，分享前先检查。
- Web 工作台默认只监听本机回环地址；不要将它直接暴露到不可信网络。

## 开发与测试

```bash
python3 -m unittest tests.test_multi_freehand
python3 -m unittest discover -s tests
```

主要代码：

- `multi_freehand/cli.py`：CLI 与本地控制服务；
- `multi_freehand/runtime/{router,worker,mailbox}.py`：路由、工作队列和 turn 执行；
- `multi_freehand/runtime/{agent,providers,compaction,behavior}.py`：ReAct 循环、工具、provider、上下文压缩与 behavior 绑定/进程内调用；
- `multi_freehand/runtime/{viewer,viewertrace}.py` 与 `web/`：Web 工作台和 Trace；
- `multi_freehand/runtime/{plugin_registry,plugin_settings,plugins}.py`：插件发现、配置、安装与钩子；
- `multi_freehand/runtime/{mcp,prompts}.py`：MCP 与提示词；
- `plugins/`：内置插件及其各自文档。

## 许可证

FreeHand 运行时相关代码来自 [Microsoft FreeHand](https://github.com/microsoft/FreeHand)（MIT License），许可证文本见 `FreeHand-LICENSE`。
