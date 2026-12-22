# 共享状态

实例共享状态都在 `<home>/agents/shared/` 下，不经过 internal plugin 或 CLI：

- `agents/shared/current.md`：所有 Chat 每轮都会读取的短期共享状态，可放当前人设、近期事项和需要跨会话同步的简短信息。应保持简短，不按渠道自动隔离。
- `agents/shared/memory/`：跨 Chat 共享的长期记忆，目录和文件格式由 Agent 用 bash 自由维护，不自动进入上下文。

各 Agent 的私有笔记仍在自己的 `AGENT.md`，删除 Agent 不会删除 `agents/shared/`。

Chat 每轮按以下顺序重建上下文：

1. Chat 角色、当前渠道插件使用说明和 Other Chats。
2. `## Shared md`：说明 `agents/shared/current.md` 的路径，并附上文件内容（去除首尾空白）。
3. 当前 Chat 自己的 `AGENT.md`。

Task 前缀只保留 Task 角色和自己的 `AGENT.md`，不加载共享状态；Task 仍可通过 bash 直接读取 `agents/shared/current.md` 和 `agents/shared/memory/`。委派所需事实由 Chat 明确传入。

缺失或空白文件安静跳过；没有内容时省略整个 Shared md 段。读取失败只显示安全的缺失提示，不暴露原始错误。文件每轮读一次，本轮中途修改在下一轮生效；已经开始的其他 Chat 不会同步刷新。

框架对本轮实际载入前缀的文件逐个检查长度，包括 `agents/shared/current.md` 和自己的 `AGENT.md`。按去除首尾空白后的 Unicode 字符数计量，单文件超过 2,048 字符时，每个模型 step 前的 harness note 会列出所有超长文件的路径及字符数，提醒提炼成熟内容到 skills、删除过时或重复内容；正文不截断。长度检查复用本轮加载快照，不额外读取文件，中途修改在下一轮生效。缺失、空白、读取失败等未载入文件不触发长度提醒；Task 只检查自己的 `AGENT.md`。

Chat 和 Task 共用系统提示词：其中包含固定的工作区说明（含 `agents/shared/current.md` 与 `agents/shared/memory/` 的位置），不随共享内容或插件启停变动；MCP 服务说明也只随 MCP 配置变化更新。

## 初始化与编辑

首次初始化（`init`、Web 启动、runtime 启动等调用 `ensure_layout` 的流程）在 `agents/shared/current.md` 不存在时，从内置模板 `multi_freehand/runtime/current_template.md` 复制默认人设；已有内容原样保留，包括空文件。之后由 Agent 自行修改维护，更新模板不会覆盖它。每轮上下文装配只读取文件，不负责补建或重写。

Agent 直接用 bash 读、写、编辑 `agents/shared/current.md` 和 `agents/shared/memory/`；框架不再提供 `prefix-read` / `prefix-write` 或 internal plugin CLI。直接编辑不参与额外锁或版本检查。

备份、迁移实例时保留 `agents/shared/` 即可；旧的 `shared/plugins/<plugin-id>/CHAT_PREFIX.md` 和 `<home>/memory/` 不再读取。
