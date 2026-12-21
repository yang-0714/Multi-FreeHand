# 插件事件查询

插件保留 `events` 查询命令及 `plugin.json` 中的命令声明，供主动查询和追溯；Router 不自动调用。命令从 stdin 读取 `{"agent": {...}}`，返回 `{"events": [...]}`，包含该 Agent 可见的保留事件，按递增 `seq` 排序。每条只有：

```json
{"id":"event-unique-id","seq":1,"at":1797800000000,"actor":"agent:alice","type":"memory.add","resourceId":"memory-id"}
```

`id` 必须稳定且唯一；`seq` 在插件内递增，`at` 为 Unix 毫秒。查询不消费事件。插件应记录已发生的重要业务变化，不返回推荐内容或正文摘要。内置 Memory/Social 与业务状态在同一事务中写入事件，读取、失败和无变化重试不新增事件。

Web 设置支持 `pluginEvents.retain`（默认 10000），为正整数、对每个插件分别生效，保存在实例 `config.json`。每个插件只保留最近 `retain` 条事件，与业务记录保留期限独立；内置插件写入时裁剪，降低配置后下次主动读取事件也会裁剪。

例如，查询当前 Chat 可见的 Memory 事件（将 Agent 信息替换为实际值）：

```bash
multi-freehand plugin memory events <<'JSON'
{"agent":{"id":"chat-local-default","kind":"chat","channel":"local","account":"default"}}
JSON
```

wake 只发送唤醒消息及预算、自定义提示词附件，不附带 `events` 或 `facts`，不执行插件事件命令，不筛选或标记事件投放。Chat 每轮通过 shared Markdown 获取共享状态，需要详情时主动调用插件；需要明确处理的事项通过消息或任务交付。事件记录本身不保证已被注意或处理。

旧配置中的 `pluginEvents.perWake` 兼容忽略，设置界面和 API 不再提供该字段；更新事件设置时将其移除。旧 `runtime/plugin-event-seen.json` 不再读写，已有文件留在磁盘。历史记忆与人物资料仍可通过 `find/get/profile` 主动查询。wake 附件仍为临时上下文，回合结束后折叠。
