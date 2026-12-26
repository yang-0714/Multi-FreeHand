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

每个 turn 开始时，框架会重建动态的 turn prefix，并加入本次投递的消息、`attachment` 和 `expect`。每步先追加可见步号，再追加本步提醒；命中的记忆路径只在本次模型调用中可见。模型返回并执行工具后，状态行列出本步用量、耗时、费用和行为记忆查询结果。实例空间显示 home 已用量 / 配置的清理阈值（GiB），用量每分钟最多采样一次。命中时显示路径数，以及实际动作与候选第一跳之间最高的余弦相似度；无法比较时显示 `n/a`。结束状态归入本步 trace（包括最后的 `finish`），同一 turn 的后续步骤也能看到，turn 结束后从模型上下文清除。关闭 `status_line` 只保留开头步号，不影响记忆建议或反馈。

实例空间用量严格超过清理阈值的 80% 时，正在执行的 Chat 或 Task 会在模型调用前收到一次清理提醒；同一 turn 持续超限不重复，观测到回落后再超限才重新提示。新 turn 重新判断。提醒不依赖状态行开关，不会唤醒空闲 Agent，也不触发自动归档。

本轮载入的笔记去除首尾空白后超过 2,048 字符时，turn 前缀末尾列出路径和字符数，不截断正文。同一轮不重复追加，中途修改在下一轮重新检查。

操作流程放在按需读取的 skill；工具的参数、适用条件和返回值放在工具定义。Chat 和 Task 共享系统提示词中的工作区约定和角色职责。配置了 MCP 时，系统提示词只列服务名和共享 skill 路径。

Chat 的 turn 前缀标明自身身份、渠道地址、渠道 skill 路径和其他 Chat，并载入共享及个人笔记。Task 前缀标明身份并载入个人笔记。内置渠道不在前缀展开操作手册。运行时 note 用于当前状态、实际召回的路径或需纠正的请求；持续超过同一上下文阈值时，同一轮内不逐步追加相同告警。

共享笔记放在 `agents/shared/current.md`，技能和脚本分别放在 `agents/shared/skills/` 与 `agents/shared/scripts/`。

只有单独调用 `finish(steps, description)` 且满足所有 expect 才正常收尾。选的是动作值得复用的工具步骤，`[]` 表示不写入。例如选 `1.4`，runtime 异步保存「1.3 的工具动作和 1.4 新收到的消息，在各自的工具结果和消息内容下 → 1.4 自身的工具动作描述」。并行调用的每个动作各记一条；不需要等 1.5，也不会自动补一条通往 finish 的边。数据库位于 `states/memory/graph.sqlite3`。压缩后可见步骤重新编号，trace 保留原始的「压缩轮次.turn.step」。

行为记忆回答“遇到这个结果，下一步怎么做”。Agent 可从 bash 主动学习：`multi-freehand memory add '动作' '观察结果' '下一步'` 同步写入自构三元组，无需引用自己的步骤。给新情境找参照，用 `multi-freehand memory cases '要做的决定和眼下的条件'` 按相似度查看最多五条已存三元组；根据已知动作和结果推演路径，用 `multi-freehand memory query '动作' '观察结果'`。实例初始化时会把用法复制到 `agents/shared/skills/memory/SKILL.md`，供 Chat 和 Task 共用。

内容记忆由 Agent 显式写入：`multi-freehand memory store '用户希望周报按项目分组'` 保存原文及向量；`multi-freehand memory search '周报怎么组织？'` 按相似度返回已保存的原文。同一实例的 Chat 和 Task 共用 `states/memory/content.sqlite3`。笔记和技能文件不参与检索；内容检索不受行为记忆开关控制。

内容原文失效时，先用 `memory search` 核对，再用 `memory replace '完整旧原文' '完整新原文'` 精确修订。同一规则若有两种写法，可用 `memory replace '旧原文一' '旧原文二' '唯一新原文'` 合并。只替换明确列出的旧原文；相似的其他条目保留，均未命中时不新增。行为分支的删除仍使用 `memory forget ID`。

`memory cases` 供 Agent 主动检索行为案例。收到渠道消息时，runtime 不自动注入历史三元组。

模型调用前用与保存时相同的始态查询：合并本步新收到的外部消息和同一 turn 紧邻上一步的工具调用，以描述匹配起点，以消息内容和工具结果匹配条件。首步可以只凭新消息查询；两种来源都没有就不查，也不写样本。首跳用样本可信度加权求条件向量，按匹配度打分，再乘边内平均可信度；后续跳按各输出簇的样本权重总和估计转移概率。输出簇中心为未加权均值归一化；围绕中心补全、命名节点，再沿节点中输入样本的真实出边展开。

默认返回最多三条、每条最多三跳，仅当步显示。模型选择工具后，memory 将实际 description 与每个展示路径的第一跳输出中心比较（并行工具取最接近者）。同一请求每条真实转移最多更新一次：`w += learning_rate × s × (y − w)`；`s` 是样本输出与中心的相似度，`y` 是实际选择与中心的相似度，两者截在 [0,1]。不完整响应、被拒绝的收尾及无有效动作不更新。`memory query`、案例提示、内容搜索本身不提供选择反馈。

Web「记忆」可设初始可信度、学习率、删除线、保护线和 TTL 倍率。默认新样本权重 0.5，低于 0.1 删除，达到 0.9 免于 TTL 删除。从保护区跌回时重新计时。未保护样本的保留天数在基础天数的 0.25～1.75 倍间随权重线性增长；基础值默认为 30 天。内容记忆独立按基础天数计时。可信度衡量能否预测下一步，不衡量结果质量。`plugins/tool/bekko` 提供中英文 CPU 编码，模型目录可通过 `MFH_BEKKO_DIR` 指定。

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
| 共享状态 | 共享笔记、技能和脚本位于 `agents/shared/`；行为记忆由 runtime 管理。 |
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
  "memory": {
    "enabled": true, "ttl_days": 30, "input_radius": 0.18, "output_radius": 0.16, "neighbors": 64, "width": 3, "depth": 3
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
- `memory.enabled` 和检索参数均可在 Web 设置的「记忆」中修改。
- `context_warning_percent` 默认 `50`，设为 `0` 关闭上下文占用提醒。
- `task_archive_grace_hours` 默认 `24`（1 天），同时控制 Task 清理提醒的结束时间阈值和 `merge` 延迟归档的宽限时间；设为 `0` 时结束即可归档。
- `budget` 控制高余额定期唤醒：只有目标 Chat 空闲且余额高于 `thresholdYuan` 时才发送唤醒消息；`enabled` 为布尔值，其余金额和秒数为数字。
- wake 附件仅含预算和该 Agent 的自定义提示词，不自动读取或附带插件 events；Chat 每轮读取 `agents/shared/current.md`。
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

实例使用上图的目录布局。运行 `multi-freehand --home <home> init` 会补齐缺失的共享笔记和目录。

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
- `multi_freehand/runtime/{agent,providers,compaction}.py`：ReAct 循环、工具、provider、上下文压缩；
- `multi_freehand/runtime/trajectory.py`：可见步号、决策前的始态和所选步骤的动作；`memory.py` 管理异步写入，`memory_graph.py` 负责轨迹存储和检索；
- `multi_freehand/runtime/{viewer,viewertrace}.py` 与 `web/`：Web 工作台和 Trace；
- `multi_freehand/runtime/{plugin_registry,plugin_settings,plugins}.py`：插件发现、配置、安装与钩子；
- `multi_freehand/runtime/{mcp,prompts}.py`：MCP 与提示词；
- `plugins/`：内置插件及其各自文档。

## 许可证

FreeHand 运行时相关代码来自 [Microsoft FreeHand](https://github.com/microsoft/FreeHand)（MIT License），许可证文本见 `FreeHand-LICENSE`。
