# 番茄小说渠道

Multi-FreeHand 的番茄小说渠道插件，按渠道插件范式维护账号和登录态。参考 DeepSeek Harness 社区插件 [`fysh1010/mcp-server-fanqie`](https://github.com/fysh1010/mcp-server-fanqie)（`dsh-fanqie-reader`）移植为纯 Python（标准库）实现，直接访问番茄官方站点，不依赖 Node.js 或外部签名服务。

## 能力

- **公开查询**：小说/听书/漫画/短剧搜索、书籍详情、分页目录、官网可见章节正文（含字体解密）、整本书书评、同书批量章节读取。
- **本人账号**（扫码登录后）：官方书架、阅读进度、有收藏的书籍、收藏划线原文、完整导出划线（Markdown/JSON）。
- **本地资料**：本地书架与续读位置、本地书签/划线/想法、活跃阅读统计、备份导出/预览/合并恢复、追更基线、基于标签/关键词/作者的候选找书。本地资料与官方账号数据分开保存。
- **Agent 接入**：插件属于 `external` 渠道类型，绑定到 Chat 后系统提示词的渠道段落会说明调用方式；任何 Agent 都可以通过 bash 运行 `multi-freehand plugin fanqie <operation> '<JSON>'`。详细参数见 [skills/fanqie/SKILL.md](skills/fanqie/SKILL.md)。

## 启用与使用

`init` 不复制插件代码，需要时可在 Web 的 Plugins 页面启用或停用 `fanqie`。所有操作通过插件运行时调用：

```bash
multi-freehand plugin fanqie search '{"key":"书名"}'
multi-freehand plugin fanqie detail '{"book_id":"书籍ID"}'
multi-freehand plugin fanqie directory '{"book_id":"书籍ID","offset":0,"limit":50}'
multi-freehand plugin fanqie chapter '{"item_id":"章节ID"}'
multi-freehand plugin fanqie capabilities '{}'
multi-freehand plugin fanqie --help
```

参数是一个 JSON 对象，省略时默认为 `{}`，传 `-` 可从标准输入读取；结果输出 JSON，错误写到 stderr 并以非零退出。完整参数、分页/游标规则与注意事项见 [skills/fanqie/SKILL.md](skills/fanqie/SKILL.md)。

## 账号配置与扫码登录

在 Web 的 Plugins → fanqie → 账号弹窗中可以：

1. 添加账号（`states/plugins/fanqie/config.json` 的 `accounts`）。
2. 点击“扫码登录”，用番茄小说 App 扫描二维码并确认。
3. 点击“测试连接”校验登录态并绑定 Chat。
4. 也可以手动粘贴 Cookie 中的 `sessionid` 作为凭证。

命令行等价操作：

```bash
multi-freehand plugin fanqie verify '{"account":"default"}'
multi-freehand plugin fanqie login-start '{"account":"default"}'
multi-freehand plugin fanqie login-poll '{"account":"default","key":"<login_id>"}'
multi-freehand plugin fanqie account-status '{"account":"default"}'
```

`login-start` 返回 `login_id`/`key`、`qrcode_path` 和 `qrcode`（PNG data URL），把二维码展示给用户扫码；`login-poll` 每约 3 秒查询一次，状态为 `pending`/`scanned`/`done`/`expired`，成功后把凭据写入：

```text
<home>/states/plugins/fanqie/accounts/<account>.json   (0600)
```

凭据包含 `sessionid`（渠道凭证字段）和 `cookies`；不进入 Agent 文件、提示词或仓库；`logout` 只清除本机凭据，不修改官方数据。该渠道是只读的，不参与外部消息收发。

## 本地数据

本地书架、笔记、统计和备份保存在 `<home>/states/plugins/fanqie/reading/<profile>.json`，通过 `multi-freehand plugin fanqie local-reading '{"action":"..."}'` 访问，支持 `profile` 隔离。具体 action 与参数见 [SKILL.md](skills/fanqie/SKILL.md)。

## 限制

- 正文只包含官网可见内容；付费/锁定章节返回 403 `ACCESS_REQUIRED`，未知字体或页面改版会明确报错，不编造正文。
- 听书、漫画、短剧只提供搜索和基本元数据，不支持播放或阅读。
- 官方接口、字体和匿名设备参数可能变化；App 分类搜索/书评使用匿名设备参数，可通过环境变量 `FANQIE_DEVICE_ID`、`FANQIE_INSTALL_ID` 覆盖。
- 429 限流返回 `retry_after` 秒数，同一实例内会短暂冷却；连接失败最多重试一次。

## 代码

- `fanqie_client.py`：官网页面/接口客户端、账号登录与个人数据客户端。
- `fanqie_sign.py`：App 接口请求签名（SM3/SIMON/AES）。
- `fanqie_font.py`：官网字体映射与正文解密。
- `fanqie_reading.py`：本地书架、笔记、统计、备份、追更与候选找书。
- `runtime.py`：插件运行时与操作分发。
- 第三方许可与来源见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
