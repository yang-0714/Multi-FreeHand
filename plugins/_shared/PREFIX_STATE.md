# 内在插件的共享状态

每个启用的 `kind: internal` 插件的实例共享状态位于 `<home>/shared/plugins/<plugin-id>/CHAT_PREFIX.md`，与 `plugins/` 中的插件代码、初始模板分开。文件可写当前状态、身份摘要或需要跨会话保留的简短信息，不限于行为指导。所有 Chat 共享同一文件，不按渠道自动隔离，应只放适合跨 Chat 共享的内容。各 Agent 的私有笔记仍在自己的 `AGENT.md`，删除 Agent 不会删除共享文件。

Chat 每轮按以下顺序重建上下文：

1. Chat 角色、当前渠道插件使用说明和 Other Chats。
2. `## Shared md`：简要说明下方是所有 Chat 共享的插件 Markdown，给出 `<home>/shared/plugins/<plugin-id>/CHAT_PREFIX.md` 的真实路径前缀，由 Agent 维护且修改须精炼；随后按插件 ID 排序拼入内容。
3. 当前 Chat 自己的 `AGENT.md`。

Task 前缀只保留 Task 角色和自己的 `AGENT.md`，不加载插件说明、共享 Markdown 或 MCP 服务说明，不执行插件前缀加载器。Task 仍可通过系统提示词里的 CLI 入口按需查询插件。委派所需事实由 Chat 明确传入；fork 继承的历史对话仍可能包含相关内容，这不等于每轮注入。

缺失或空白文件安静跳过，既无插件内容也无读取错误提示时省略整个 Shared md 段；读取失败只显示安全的缺失提示。运行时不再执行前缀钩子；旧安装的 `chatTurnPrefix` / `taskTurnPrefix` 注册也被忽略。文件每轮读一次，本轮中途修改在下一轮生效；已经开始的其他 Chat 不会同步刷新。

框架对本轮实际载入前缀的文件逐个检查长度，包括插件共享 Markdown 和自己的 `AGENT.md`。按去除首尾空白后的 Unicode 字符数计量，单文件超过 2,048 字符时，每个模型 step 前的 harness note 会列出所有超长文件的路径及字符数，提醒提炼成熟内容到 skills、删除过时或重复内容；正文不截断。长度检查复用本轮加载快照，不额外读取文件，中途修改在下一轮生效。禁用、缺失、空白、读取失败等未载入文件不触发长度提醒；Task 只检查自己的 `AGENT.md`。提醒随 turn 结束折叠，不写入持久对话。

Chat 和 Task 共用系统提示词：其中 memory、persona、social 描述与 CLI 入口写死，不随插件启停、状态文件或安装清单变动；MCP 服务说明也放在系统提示词中，仅随 MCP 配置变化更新，没有配置时省略。实际可用插件以 `multi-freehand plugins` 为准。外在渠道插件的绑定说明仍在对应 Chat 的动态上下文。

## 并发编辑

```bash
multi-freehand plugin persona prefix-read chat
# 返回 {"content":"…","sha256":"…"}；缺失文件的 sha256 为 null。

multi-freehand plugin persona prefix-write chat < update.json
# update.json: {"expectedSha256":"刚读到的 sha256","content":"完整的新 Markdown"}
```

读写命令仅支持 `chat`，传入 `task` 会被拒绝。命令只读写 `shared/plugins/<plugin-id>/CHAT_PREFIX.md`，不修改插件代码或模板。写入必须提供版本；同一共享目录的 `.prefix.lock` 串行校验，再原子替换文件，初始化也使用同一把锁。冲突时重新读取、合并自己的修改并重试，不可盲目覆盖别人的更新。`content: ""` 可清空；只有文件不存在时才能用 `expectedSha256: null`。也可用编辑器直接改共享文件，但直接编辑不参与锁和版本检查。

内在插件随代码提供初始版本的 `CHAT_PREFIX.md`。初始化实例时（包括 `init`、Web 启动、runtime 启动和插件启用时的初始化），只在 `shared/plugins/<plugin-id>/CHAT_PREFIX.md` 不存在时复制初始内容；已有内容原样保留，包括 Agent 清空后的空文件。Web 启动仅为已启用的内在插件补建共享文件，不运行插件初始化钩子或安装依赖。此后由 Agent 自行修改维护，更新插件代码或模板不覆盖共享文件。每轮上下文装配只读取共享目录，不负责补建，也不回退读取模板；删除共享文件后，再次初始化会重新补齐。没有提供初始文件的插件不自动创建该文件。

兼容旧实例：共享文件缺失时，优先复制已安装插件目录中的 `CHAT_PREFIX.md`，保留此前的 Agent 编辑和空文件；原文件不删除。该文件不存在时，才使用仓库内置插件的模板。已有共享文件始终优先，不与旧文件自动合并。旧初始化标记不再影响是否补齐。升级旧实例应先用新运行时初始化、确认共享文件迁移，再替换插件代码和模板。

初始内容完全来自插件的 Markdown 模板，不再从旧 JSON 人设、修订历史、心情或学习规则生成。Persona 提供默认人设；Memory、Social 提供空白模板。旧 JSON 记录保留。

安装不覆盖已有插件目录。备份、迁移实例时需保留 `shared/` 和插件 `state/`；本项目没有自动替换已安装插件目录的升级器。旧安装中的 `TASK_PREFIX.md` 留在磁盘，不再读取或修改；新安装不创建该文件。

旧 JSON 保留查询与业务记录用途。`revise`、`feel`、`promote`、`share_practice` 等命令不修改这些 Markdown，也不自动影响下一轮前缀。需要共享的状态必须显式编辑 Markdown。旧 `chat_turn_prefix` CLI 仅保留为人工调用的历史投影预览，不由运行时调用；其中的证据校验不自动作用于手工写入的 Markdown，过期状态需要显式更新或删除。
