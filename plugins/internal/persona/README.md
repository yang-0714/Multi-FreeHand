# 人设、心情与表达学习

Chat 每轮只读取实例的 `shared/plugins/persona/CHAT_PREFIX.md`，不从 JSON 动态生成；插件目录里的同名文件是初始模板。Task 前缀不加载插件内容，仍可按需查询插件。`revise`、`feel`、试行和晋升只更新历史记录；需要影响 Chat 共享状态时显式编辑共享 Markdown，使用带版本检查的 `prefix-read chat` / `prefix-write chat`。初始化仅为缺失的共享文件复制初始内容，已有文件（包括空文件）不覆盖，之后由 Agent 自行维护。旧安装目录里的编辑会在共享文件缺失时优先迁入。见[共享状态协议](../../_shared/PREFIX_STATE.md)。

下文的规则查询、试行与反馈机制仍可按需调用；`chat_turn_prefix` 仅保留为旧记录的显式预览，文中“预览”均不表示自动进入模型上下文。

`read` 查看人格档案、修订记录、心情和表达学习规则。`revise` 修订稳定人设时记录来源和理由；`feel` 记录带触发因素的短期心情。

表达学习采用保守闭环：`observe` 只创建 candidate；经过多轮证据和明确确认后，`promote` 才变为 active，可用 `select` 显式查询；`feedback` 记录实际应用后的 positive/negative/unknown 结果；`retire` 可撤回规则，但不修改手工维护的共享文件。观察不等于事实，单次沉默不等于正面反馈，active 规则也不应机械套用于所有场景。

不记录或模仿个人隐私、攻击性表达、歧视、阴阳挑衅、装懂和营销腔。已生效的旧全局习惯仍可展示或撤回；不再允许用 `promote` 从未绑定的候选创建全局习惯。参数见 `multi-freehand plugin persona --help`。

## 让观察进入试行，而不是直接变成人设

参考 [LongMemEval](https://arxiv.org/abs/2410.10813)（[代码](https://github.com/xiaowu0162/LongMemEval)）的证据检索与缺证据时保留未知，以及 [Reflexion](https://arxiv.org/abs/2303.11366)（[代码](https://github.com/noahshinn/reflexion)）的基于反馈复盘。这里不运行论文基准，也不自动提炼或提升规则。

1. `attach_evidence` 把候选关联到 1 至 5 个仍可读的全局记忆观察/经验，并指定 `share`、`help`、`correction` 或 `task` 场景。调用者须先脱敏；只存 ID，不把记忆正文放进提示词。规则从此只属于当前 Chat。 草稿经验只能挂在候选上，不能用它开启试行；全局事件可以直接作为观察依据，仍不等于已验证的结论。
2. `start_trial` 用 `confirm: true` 开始 1–72 小时的试行（默认 24 小时）。当前 Chat 可通过 `select` 查询匹配场景的一条规则；不做自动分类。如果引用的是经验，试行、查询、旧投影预览、新应用和晋升都复用 Memory 的评审与来源检查；经验原始来源到期、删除或不可再用时，不再返回可用规则，但不改写历史，已登记的同一应用仍可读。
3. `applied` 只在真实回应或行动后登记，使用稳定的 `reference`（不要存正文或凭据）。无明确反馈为 `unknown`。`feedback` 用 `applicationId` 对应那次应用；明确正负反馈另需用 `source` 提供该条反馈的稳定消息或事件定位符（不是整段会话的 ID）。插件不代替人核实反馈内容。
4. `promote` 仍需显式确认；要求规则已经关联证据并绑定当前 Chat，且最近一轮试行至少有一条明确正面应用反馈、没有明确负面应用反馈。仅有 `observe` 或 `confirm: true` 不能跳过这两步；晋升后的规则也只在所属 Chat 的查询与显式预览中可用。已生效的旧全局习惯可继续预览或 `retire`，不补造历史试行记录。不从外部帖子推断用户身份或个人偏好。

## 同一条反馈重试不改写结论

在同一条已绑定 Chat 的规则内，同一 `source`、`applicationId` 与 `outcome` 重试只返回现状，不追加、改备注、挪动顺序或覆盖应用的后续结果。用同一来源换应用或改正负结果会被拒绝；确有后续评价时，使用那条新评价自己的定位符。举例：正面 A、负面 B，重试 A 后应用上最后登记的结果仍是负面。即使后来独立登记另一条正面 C，同一轮仍保留 B，不会晋升。插件不解析消息时间，不凭处理顺序证明用户何时说过这些话，也不重写旧日志。

晋升按最近一轮的全部明确反馈判断，不按接收或登记先后排谁覆盖谁。即使负面与正面指向不同应用，也不能合并为一次成功。先复核负面发生的场景；若要再验，等本轮结束并获明确同意开启新试行，用新应用和新反馈验证。旧反馈仍可查、仍可登记到原应用，不算进新试行。单个应用上 `outcome` 字段仍是上次登记的明确结果，不等于这轮的晋升结论；已启用规则不被此改动自动撤回，应另行核查或用 `retire` 撤回。

每条绑定规则最多保存 50 条明确反馈；达到上限后拒绝新来源并暂停晋升：既然不能登记新的反对意见，就不能靠一条旧好评晋升。保留旧定位符供重试，不靠删证据腾位置。`unknown` 只留最近 20 条，不改变应用的明确结果，也不挤掉明确反馈。未绑定的旧日志沿用原保留方式，不能据此晋升。跨渠道回执、已读状态、回放或静默都不是用户评价；不为补记录而另发消息。

## 查这轮实际改了哪一步

`trial_report {"ruleId":"rule-…"}` 只读查当前 Chat 已绑定的单条规则，不读聊天正文，也不把报告塞进每轮前缀。`phase` 分为 `not_started`、`running`、`ended`、`active`、`retired`；`active` 表示习惯已晋升，下面列的仍是最近**试行**的登记，不含晋升后的应用。阶段以登记时的规则状态为准；如果实际动作发生在试行期、晋升后才登记，就不会事后补算成试行。旧登记无阶段字段时，仅能通过晋升时间区分；同毫秒或未记时间的旧应用不在此报告认作试行，可从 `read` 查原记录。

- `applications` 逐条给应用 ID、产物 `reference`、脱敏的 `change`，并区分反馈 `unknown` / `positive` / `negative` / `mixed`。列表空只表示本报告没有可归入该试行的登记；不要推断从未实际用过。`change: null` 表示那条登记没有具体改动说明。不展示反馈原文或来源定位符。
- `feedbackGate` 是反馈条件：未处于试行规则状态(`not_trial`)、未登记应用(`no_application`)、无明确反馈(`no_explicit_feedback`)、有负面(`negative_feedback`)、反馈已满(`feedback_limit`)或有正面无负面(`positive_without_negative`)。它与 `promote` 共用判断，但不等于确认晋升。
- `sourcesAvailable` 独立表示当前能否通过经验评审和原始来源检查。依据失效不删除历史应用，单条好评也不替代依据。报告不会登记应用、授权试行或核验交付与用户认可。

## 让试行告诉回答者下一步做什么

给 `attach_evidence` 增加可选的 `practice`：

```json
{"when":"用户分享一件刚做成的事，没有请我提建议", "action":"先接住对方提到的一个具体细节，不顺手教学", "check":"第一句接的是对方的原话吗？我有没有给他没要的建议？"}
```

分别限 100、160、100 字；换行折叠。仍需 `scenario` 和 `memoryIds`。同一场景补证据可以省略 `practice`，保留原行动提醒；已有 `practice` 的候选如果换场景，必须同时明确提交新场景适用的 `practice`，否则整次修改拒绝。插件不判断文字是否确实合适。匹配 Chat 内，通过原有试行/启用检查后，`select` 返回这三个字段和规则 ID，不带观察总结或记忆正文。答复时按实际请求查询，不为了应用规则另发消息。

对于这种规则，真实应用后，`applied` 还需 `change`（最多 200 字，脱敏，只写实际改了什么）。同一 `reference` 不会产生第二次应用，也不能用不同描述覆盖；状态仍为 `unknown`，直到明确反馈。前缀构建和回放不产生应用。插件保存的是操作者登记的定位符与改动摘要，不解析聊天正文、不验证交付或用户是否满意。旧的非结构化规则不强制提供 `change`。

每次开启试行都会生成新的 `trialId`。规则有试行编号时，显式预览与结构化 `select` 都会给出这个编号，晋升后仍沿用。新的 `applied` 登记必须传入**行动时看到的** `trialId`；试行已结束或操作取自前一轮而尚未登记时，不补写为本轮应用。不要事后查一个新编号给旧行动。已登记的同一 `reference` 仍可读取原记录，不改归属；若同时提供了编号或改动说明，必须与原记录一致。旧应用对应的反馈仍可记，但不计入新一轮晋升。规则未带编号的旧记录不要求补造试行。匹配编号不能证明真的用了规则，仍需实际产物和明确反馈。

设计参考：[Agentic Context Engineering §3.1](https://arxiv.org/html/2510.04618v2#S3.SS1) 的逐条增量更新，以及一个[社区实现的固定版本](https://github.com/kayba-ai/agentic-context-engine/blob/3a319831785ede6ba4a3a4002756233095c59e17/ace/implementations/skill_manager.py) 中对进入提示的条目 ID 和后续更新操作的区分。这里不采用自动更新或评测结论，只保留逐条可撤回、可追踪的做法。

`select {"scenario":"correction"}` lets the answering agent fetch at most one structured rule when it has already recognized the current scene. It checks Chat ownership and live evidence, prefers a matching trial over a matching active rule, and returns only the short practice, rule ID, evidence IDs, status, selection basis and `trialId` when present. Use `unknown` when there is no clear match; an empty result is not a claim that the catalog is empty. It neither writes the learning state nor counts as an application. It does not change turn-prefix display or read conversation history. Design reference: [LangMem's explicit search within a namespace](https://github.com/langchain-ai/langmem/blob/fe6d15e70d8bb0747683be4ac251f7841d8fafad/src/langmem/knowledge/tools.py#L362) and [LongMemEval](https://arxiv.org/abs/2410.10813)'s distinction between retrieval and use; this implementation has no semantic ranker or new dependency.
