---
name: mcp
description: 通过 bash 查询当前实例已配置的 MCP 服务、查看工具输入并调用工具。
---

# 调用 MCP 服务

使用系统提示词列出的服务名。先查看可用工具，再读取目标工具的输入 schema；参数由服务定义。

```bash
multi-freehand mcp tools <server>
multi-freehand mcp tools <server> <tool>
multi-freehand mcp call <server> <tool> '<JSON arguments>'
```

把占位符替换为实际名称和 JSON 对象。参数较长时可用 `-` 从标准输入读取。
