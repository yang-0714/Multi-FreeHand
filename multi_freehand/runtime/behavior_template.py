"""默认 behavior 模块：绑定唯一的 step 级行为指导函数。

运行时加载方式
--------------
- 开启 `behavior_features` 后，运行时在首次使用时加载
  `agents/shared/behavior/*.py` 中的 Python 文件。
- 整个 behavior 目录只能绑定一个函数：使用 `@behavior.bind`，或直接调用
  `behavior.bind(fn)`；导入方式为 `from multi_freehand.runtime import behavior`。
- 修改本目录文件后不会自动热重载，需执行
  `multi-freehand behavior reload`（或触发 control action `behavior_reload`）；
  重载成功后从下一个模型 step 生效。
- 重载失败（语法错误、绑定多个函数、没有绑定、目录下没有模块）会保留旧的
  绑定并返回错误。不要在函数执行期间调用 `behavior.bind`。

函数签名
--------
`expect_behavior(inputs: list[dict]) -> list[dict]`

输入 `inputs`
-------------
每个元素为 `{"type": str, "description": str}`，只包含本 step 净增的行为：
- `type == "input"`：本 step 新投递的消息；`description` 是渠道用户正文或
  发送方填写的投递语义摘要。
- `type == 工具名`（例如 `"bash"`、`"message"`）：上一步的模型工具调用；
  `description` 是该工具调用参数中的 `description`。
- 不包含消息正文细节、工具输出、turn prefix、status line 等临时内容；
  有效输入为空时运行时不会调用本函数。

输出返回值
----------
返回与输入同结构的列表：`[{"type": str, "description": str}, ...]`。
- `type`：`"output"` 表示纯文本回复；也可以是工具名，表示期望调用该工具。
  不能是 `"input"`，不能为空字符串。
- `description`：非空字符串，应简短、具体、可执行，例如
  `"先确认用户意图再回答"` 或 `"需要实时数据时先调用对应工具"`。
- 返回 `[]`、空描述或无法确定时不会注入任何提示；非列表、元素结构错误、
  空 `type` 或 `type == "input"` 会记录 `expect_error`，本 step 不使用行为提示。
- 返回非空列表时，运行时会把这些项拼成一条临时 `[harness]` 提示注入当前
  step 的上下文，模型调用结束后立即移除，不会写入 transcript。
- 本函数在 runtime 进程内直接执行，必须本地、确定性、无副作用；不要请求
  外部大模型或网络。异常会被运行时捕获并记录，但不会中断模型循环。

Trace 与历史数据
----------------
运行时不会把 behavior 的输入数组和输出数组作为独立字段持久化，但可以用历史
产物复盘和离线构建映射：
- `states/<agent-id>/trace/requests.jsonl`：每个模型请求的 trace 记录；
  `{"kind": "behavior", "n": 请求编号, "status": ...}` 记录本 step 的 behavior
  状态（`disabled`、`no_input`、`expect_error`、`no_output`、`injected`）。
- `states/<agent-id>/trace/blobs.jsonl`：请求体和响应体快照。状态为 `injected`
  时，注入的临时 `[harness]` 行为提示（即函数返回的指导文本）保存在对应请求体
  中；工具调用参数里的 `description` 和消息正文也在请求体中。该提示只存在于
  trace 快照，不会写入 `transcript.json`。
- `states/<agent-id>/session/log/journal.jsonl`：保存 `behavior_error`（加载或
  函数错误文本）和 `behavior_expect`（输出条数）等日志；trace 本身只记录
  `expect_error` 状态，不保存具体错误文本。
- `states/<agent-id>/events.jsonl`：`turn_start.inputs[].description` 保存每条
  消息投递时的 description，可配合请求体还原 `{type: "input", description}`
  输入。
- 输入列表本身不是独立 trace 字段，需要从上述请求体、事件日志重建；
  `disabled`、`no_input`、`no_output` 状态没有输出产物。
- 历史数据受 `retention.trace_days` 等清理策略限制（默认约 14 天），会随时间
  被清理。标准布局 `<home>/agents/shared/behavior/*.py` 下可用
  `Path(__file__).resolve().parents[3]` 定位 home 目录；但不要在每次模型 step
  的热路径里扫描 trace，历史数据应离线抽样、清洗后生成种子样本或映射表，再
  由运行中的轻量模型/索引加载和缓存。

实现建议
--------
1. 轻量优先：目标是 CPU 上毫秒级返回，不依赖 GPU、网络、子进程或重型框架。
   尽量在模块顶层或首次调用时一次性加载小模型、词表或索引并缓存；不要在每个
   step 里重复加载模型、读取大文件或做批量推理；限制输入长度和候选数量。
2. 优先使用文本规则和传统方法，不要依赖 embedding 或深度模型：把
   `type + description` 映射到输出 `type` 与简短 `description`，例如：
   - 规则/符号方法：正则、关键词与短语词典、同义词/否定词表、前缀/后缀与
     工具名规则、标点/大小写/空白归一化；决策表/决策列表、产生式规则与优先级
     冲突消解、有限状态机/状态转移表、Trie/Aho-Corasick 多模式匹配；
   - 传统 NLP：分词（中文可用 `jieba`）、词袋、词/字符 n-gram、TF-IDF/BM25、
     词干提取/词形还原、停用词与同义/上下位词典、词性标注与浅层句法、疑问词/
     祈使句特征、编辑距离与 Jaccard 模糊匹配（`rapidfuzz`/`difflib`）、
     HMM/CRF 序列标注、LDA 等主题模型；
   - 传统机器学习：朴素贝叶斯、最大熵、逻辑回归、SVM、kNN/基于案例推理、
     决策树、随机森林、AdaBoost/GBDT、关联规则（Apriori）、K-Means 聚类原型、
     贝叶斯网络/概率图模型（控制特征数、树深、叶子数并保留可解释特征）；
   - 随机过程/概率模型：马尔可夫链或概率状态机（根据上一步动作/类型与当前
     输入预测下一步）、HMM、蒙特卡洛采样、MCMC/Gibbs 采样、贝叶斯推断、
     概率打分与固定随机种子的可复现探索。
   先用规则快速路径，再用传统 NLP/统计学习/树模型/概率模型兜底，可以按置信度
   级联或投票；优先从历史 trace、events 和 journal 中离线归纳少量高质量种子
   样本和特征，不要直接全量灌入历史数据。若使用模型文件，应提前准备在本地并
   缓存，避免运行时联网下载。
3. 注意泛化性：不要只做精确字符串匹配；用同义词/近义词表、归一化、词/字符
   n-gram、模糊匹配、组合特征和概率置信度覆盖不同说法、不同渠道和工具名，并
   保留少量代表性样本。决策树、随机森林、SVM 或朴素贝叶斯等要限制复杂度，
   离线用新样本定期校准阈值，可采用多方法置信度投票；对低置信度、未知输入或
   依赖不可用的情况返回 `[]`，宁可不提示也不要误导；避免对单个用户或单次对话
   过拟合，并注意历史数据脱敏。
4. 可维护性：映射表、阈值和提示文案尽量集中、可读、数据驱动；为调试保留轻量
   日志或可检查的规则，但避免在热路径写大文件。修改后务必执行
   `multi-freehand behavior reload` 并验证结果。
5. 提示质量：只输出当前 step 真正需要的行为指导，通常 1-3 条且每条尽量短；
   不要把大段规则、用户隐私或模型内部推理写入 `description`。

默认实现直接返回 `[]`，表示不注入任何行为指导。
"""
from multi_freehand.runtime import behavior


@behavior.bind
def expect_behavior(inputs):
    """返回本 step 期望的行为指导；默认不提供任何指导。"""
    return []
