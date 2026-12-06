# Nocturne 记忆 MCP 四目标实现审核（2026-12-06）

## 结论先行

审核问题：记忆系统 MCP 是否完整实现「按需加载、渐进式披露、稳定召回、为使用方 agent 节省 token」。

结论：**没有完整实现。** 两项已实现，一项机制成立但有缺口，一项未达标。

| 目标 | 判定 | 对应条目 |
|---|---|---|
| 按需加载 | 已实现 | C1–C2；行为约束见 G7 |
| 渐进式披露 | 已实现 | C3–C6；边界见 G5、G6 |
| 省 token | 机制成立，有缺口 | C7–C8；缺口 G5–G7 |
| 稳定召回 | 未达标 | 通道见 C9–C12；缺口 G1–G4、G8 |

本文供独立复核使用：第 3–5 节每条都有编号和证据来源，第 8 节给出复现方法。审核过程没有修改任何代码、配置或记忆数据。

## 1. 审核环境

- 仓库 `E:\myPrivateSpace\nocturne_memory`，分支 `memory-lifecycle-v3`，HEAD `8888cdb`（2026-12-06 08:32:21 +0800）。本文行号均对应这次提交。审核时工作区只有一个未跟踪文件 `docs/project/community-research-and-roadmap-2026-12-05.md`。
- 审核时运行中的 MCP 进程由 `backend/mcp_server.py` 启动，启动时间 2026-12-06 13:02:49，晚于 HEAD 提交时间。据此推断运行的是 HEAD 代码，未从进程内部确认。
- `config.json`（2026-12-06 08:37 修改）中的相关取值：`embedding.enabled=true`、`embedding.provider=nvidia`、`embedding.model=nvidia/nemotron-3.5-embed-1b`、`embedding.timeout_seconds=30`。文件中没有各项预算和 `search_semantic_fallback`，使用代码默认值。
- 代码默认值（`backend/config.py:61-72`）：boot 摘要预算 2000，搜索摘要预算 1200，行段上限 200 行，子节点上限 10，最近记忆 5 条，`search_semantic_fallback=True`。
- 库规模：boot 显示 2 个核心 URI，`system://index/core` 显示 71 个节点。`docs/project/recall-v4-iteration-2026-12-05.md` 记载全库 74 节点、向量索引 74 节点【文档】。
- 正式记忆库路径见 `config.json` 的 `database_url`，本文不复制。

## 2. 证据标记

- 【实测】：审核时通过线上 MCP 只读调用观察到。
- 【代码】：审核时阅读源码确认。
- 【文档】：引自仓库内其他文档，未独立复跑。
- 【粗估】/【人工判断】：审核者的估计或主观判断，不是测量值。

## 3. 已实现部分

### C1 boot 只加载 L0/L1

- 【实测】`read_memory("system://boot")` 输出 `Loaded: 2/2 memories (L0/L1 only)`、`Summary budget: 2000 estimated tokens; used: 296`、`Full memory bodies are not loaded automatically`，另附 5 条最近修改的 URI。
- 【代码】`backend/system_views.py:285-394` 的 `generate_boot_memory_view` 只查摘要，不查正文。

### C2 工具 schema 不常驻

- 【实测】Nocturne 的 11 个工具没有直接进入使用方 agent 的工具列表，而是由宿主侧 magpie 网关的 `find_tools` → `call_tool` 两级发现按需加载。
- 这部分实现在宿主侧，不在本仓库，本次未审其代码。

### C3 摘要读取不取正文

- 【实测】`read_memory("core://agent", detail="summary")` 返回 `Summary budget: 110/1200 estimated tokens` 和 `Body and related memories were not expanded`。
- 【代码】`backend/system_views.py:237-282` 的 `fetch_and_format_summary` 走 `get_memory_summary_by_path`，不查正文和关联节点。

### C4 行段读取有上限

- 【实测】`read_memory("core://agent", start_line=1, end_line=8)` 返回 `Content lines: 1-4/4` 和 `Partial body read; omitted lines and related memories were not expanded`。
- 【代码】`backend/system_views.py:92-124`。默认最多 200 行（`read_range_max_lines`），超限时给出续读入口。行段读取不附带关联节点和子节点。

### C5 全文读取的内容与边界

- 【实测】`read_memory("core://agent/nocturne-memory")` 返回元数据头（Memory ID、别名数、优先级、生命周期、修改时间、Disclosure、Keywords）、正文、GLOSSARY 一跳关联 1 条。
- 【代码】`backend/system_views.py:126-220`。GLOSSARY 只给直接关联，不递归（第 144–173 行）。子节点默认最多 10 条（第 186–192 行）。正文本身不限长度（第 141 行）。

### C6 缺摘要时不展开正文

- 【代码】摘要缺失时输出 `Summary [MISSING]`，不读正文：`backend/system_views.py:265-266`、`backend/mcp_server.py:995`。
- 未找到线上样本，只读了代码。

### C7 四个入口都有摘要预算

- 【代码】boot：`backend/system_views.py:293-296`。摘要读取：第 248–252 行。`search_memory`：`backend/mcp_server.py:906-911`。`semantic_search_memory`：第 1034–1039 行。
- 【实测】四个入口都输出了预算行，且 used 不超过 budget。

### C8 省 token 的离线对照

- 【文档】`docs/project/recall-v4-iteration-2026-12-05.md` 第 117–136 行：8 个任务省 59.58%–89.09%。第 196–198 行：L1 比朴素全读省 82.02%。
- 【代码】估算口径是 UTF-8 字节数 ÷ 3：`backend/system_views.py:225-227`。不是供应商 tokenizer，也不是账单值。
- 没有线上真实会话的计量，见 G7。

### C9 词法通道

- 【代码】jieba 分词：`backend/db/search_terms.py:53-56`。BM25 排序为 `score, priority, length(path)`：`backend/db/search.py:362-373`。
- 【代码】策展短语别名 21 条：`backend/db/search_terms.py:88-110`。只供语义通道使用的查询扩展规则 3 组：第 129–133 行。
- 【代码】默认 `include_partial=false` 时词法结果不带 `match_type`（`backend/db/search.py:553-554`），所以输出里没有 `Match:` 行。

### C10 语义兜底与融合

- 【代码】`backend/hybrid_search.py:36-135`：词法结果少于 3 条时补语义候选（第 46–50 行），用 RRF 融合（第 36–43 行），语义候选标 `match_type="semantic"`。
- 【代码】兜底需要 `search_semantic_fallback` 和 `embedding.enabled` 同时为真：`backend/mcp_server.py:917-936`。
- 【代码】语义候选按当前 memory_id 和生命周期校验，过期向量被丢弃。候选不足时用同一个查询向量扩大范围，不重复调用 Embedding：`backend/semantic_search.py:61-88`。
- 【实测】`semantic_search_memory("记忆系统如何节省 token", limit=5, token_budget=200)` 返回 5 条候选，距离 1.045394–1.180558，预算 200/200。

### C11 词法对原文里的词有效

- 【实测】「按需加载」3 条、「Nocturne」5 条、「4141」3 条、「按需」5 条、「jenkins」2 条、「检索词」20 条。
- 【实测】路径片段也能命中：「memory-governance」返回该路径下 4 个子节点和父节点，父节点排第 5。

### C12 同一查询顺序稳定

- 【实测】「召回 语义」跑两次（limit 10 和 limit 5），前 5 条顺序一致。「检索词」跑两次（limit 5 和 limit 20），前 5 条顺序一致。
- 只验证了词法结果和语义候选的混合顺序，没有验证 Embedding API 失败时的表现。

### C13 摘要不会「假有效」

- 【代码】正文变更会新建版本并弃用旧版本：`backend/db/graph.py:1661-1677`。摘要写在具体版本上：第 1539–1581 行。
- 【代码】`[VALID]` 的含义只是「当前版本有摘要」（`backend/db/search.py:545`），不代表摘要内容已核对忠于正文。

## 4. 缺口清单（按严重度）

### G1（高）语义兜底不会拒答

- 现象：库里没有的主题也会返回语义候选。
- 【实测】`search_memory("咖啡拉花 量子计算", limit=5, token_budget=0)` 返回 5 条，全部标 `Match: SEMANTIC`。
- 【代码】语义通道没有距离阈值：`backend/semantic_search.py:61-88`、`backend/hybrid_search.py:46-50`。
- 【文档】`recall-v4-iteration-2026-12-05.md` 只评估召回率，没有评估负向查询。`community-research-and-roadmap-2026-12-05.md` 第 274 行已预警「常开语义会增加延迟/噪声，触犯‘别乱召回’红线」。
- 影响：容易把使用方 agent 带偏，并白费 token。

### G2（高）兜底触发条件松，噪声多

- 【代码】词法结果少于 3 条就补语义：`backend/hybrid_search.py:46-50`。
- 【实测】15 次 `search_memory` 中 8 次触发。
- 【人工判断】其中 5 次的语义候选基本无关：「触发词 别名」「咖啡拉花 量子计算」「列注释」「绩效汇报」「jenkins」。后三个查询的正确目标已经是词法第一名。
- 样本偏审计向，不代表日常触发比例。

### G3（高）换说法的召回依赖外部 Embedding API，失败时静默

- 【文档】40 条冻结集纯词法 recall@10 = 0.125；20 条新 holdout 的严格词法结果 20/20 为空。出处：`recall-v4-iteration-2026-12-05.md` 第 7、17、112–114 行。
- 【代码】`search_memory` 丢弃了召回通道信息：`backend/mcp_server.py:927` 的 `results, _recall_lane = ...`。调用方无法区分「真没有」和「语义通道失败」。
- 【代码】语义失败重试 1 次，间隔 0.5 秒：`backend/hybrid_search.py:105-119`。搜索路径内每次都重新请求查询向量：`backend/semantic_search.py:58`。未读 `backend/embedding.py`，不确定其内部是否有缓存。
- 【粗估】按超时 30 秒 × 2 次推算，最坏约 60 秒后才回退词法。未实测。

### G4（中）向量索引只能手动同步

- 【代码】`sync_configured_vector_index` 唯一调用入口是手动工具 `sync_semantic_index`：`backend/mcp_server.py:1093`、`backend/semantic_sync.py:59`。
- 【代码】新建或改写记忆只刷新词法索引：`backend/db/graph.py:1690`。新版本会被 `backend/semantic_search.py:74-77` 按 memory_id 过滤掉，手动同步之前语义搜不到。
- 【代码】输出里没有索引过期提示。MCP 写入工具的说明没有提到同步。
- 【文档】当前状态：最近一次记忆修改是 2026-12-05 09:34，索引同步于 2026-12-05 09:44:44，推断目前一致。

### G5（中）token 预算不含元数据

- 【代码】注释明示预算只管摘要、片段、别名，元数据在外：`backend/mcp_server.py:944-945`。每条命中默认输出 URI、`Match` 行、Priority、Disclosure、`Full content: read_memory("uri")`（第 961–1000 行），最后一行把 URI 重复了一遍。
- 【实测】`token_budget=0` 时 10 条命中仍各带 5 行，预算行显示 `0/0`。查「列注释」时预算为 0 仍输出 `Alias [OMITTED]` 和 `Alias disclosure [OMITTED]` 两行（第 1003–1012 行）。
- 【文档】预算为 0 时约 485–714 估算 tokens：`recall-v4-iteration-2026-12-05.md` 第 154 行。
- 【粗估】按通用分词每条命中约 80–100 tokens。

### G6（中）几处没有上限

- 【代码】`search_memory` 的 `limit` 没有范围校验：`backend/mcp_server.py:895-937`。
- 【代码】`limit` 超过 50 时语义通道会抛出参数错误，被当作普通失败吞掉，重试一次后只返回词法结果。这是读代码的推断，未实测。
- 【代码】索引视图列出全部节点，没有上限，带约 12 行固定警告头：`backend/system_views.py:397-485`。
- 【代码】显式全文读取不限长度：`backend/system_views.py:141`。这是设计如此，编辑前需要全文。
- 【代码】`semantic_search_memory` 每条候选重复一行距离免责声明：`backend/mcp_server.py:1058`。

### G7（中）没有线上计量

- 【代码】访问日志只记访问事件，不记 token：`backend/system_views.py:44-54`、`backend/api/maintenance.py:62`。
- 【代码】按需加载只靠工具说明约束 agent：`backend/mcp_server.py:299-305`。服务端没有会话内去重。
- 【文档】真实会话的重复读取率、过度展开率、供应商 usage 均标「尚未验证」：`progressive-disclosure-2026-11-20.md:63`、`acceptance-2026-11-19.md:63`。
- 【文档】基线：55 个真实会话 148 次读取，重复 25 次（16.9%）。修复后的一个会话读了 60 个 URI、91,648 字符。出处：`real-client-injection-token-audit-2026-11-19.md` 第 38–68 行。

### G8（低）召回评估口径偏乐观

- 【文档】E2E recall@10 = 1.0 是在同样 40 条上调参后的结果：`recall-v4-iteration-2026-12-05.md` 第 71、98 行。未调参的 20 条 holdout 为 0.90（URI 口径）、0.95（节点口径）：第 106–115 行。
- 【文档】「1–2 条词法 + 语义」的混合场景没有评估：第 114 行。
- 【代码】RRF 同分时按 URI 字母序排，词法第一名不保证留在第一：`backend/hybrid_search.py:42`。`backend/tests/unit/test_hybrid_search.py:110` 的注释也是这样写的。
- 【实测】用「列注释」「绩效汇报」「jenkins」三个查询尝试复现排序问题，均未复现。
- 【文档】评估只在 74 节点规模上做过。

## 5. 记忆与代码不一致

### M1

- 【实测】记忆 `core://agent/nocturne-memory`（Memory ID 110，2026-11-19 修改）写的是「语义向量只作为显式候选通道……也不因向量存在就自动混合默认搜索」。
- 【代码】自提交 `583c67e`（2026-12-06 00:31）起，默认搜索会自动补语义候选并融合。
- 两边需要更新其一。审核没有修改该记忆。

## 6. 未核实项与审核局限

- 测试套件没有复跑。「326 passed」来自 `recall-v4-iteration-2026-12-05.md` 第 202 行。
- 评测脚本没有复跑。`scripts/experiments/recall_v4_blind_eval.py` 和 `recall_v4_e2e_eval.py` 存在，文件日期 2026-12-06 09:14。
- 所有 token 数字都是估算，不是供应商 usage。
- 缺摘要路径（C6）只读了代码，没有线上样本。
- 融合排序的边界情况（G8）没有复现。
- `backend/embedding.py` 没有读，超时和缓存行为未确认。
- 审核开始时派出的三个后台探索代理没有返回，以上结论不依赖它们。
- 审核本身的影响：全部是只读调用；产生 9 次 Embedding API 调用（8 次兜底、1 次显式）；全文和行段读取可能新增访问日志行；记忆内容和 git 工作区没有变化。

## 7. 建议（未实施，供讨论）

1. 收紧语义触发条件，例如只在词法为空时触发。纯语义结果明确标注「无词法命中」。把负向查询加进盲测门禁。对应 G1、G2。
2. 在 `search_memory` 末尾输出召回通道，语义不可用时给出提示。对应 G3。
3. 写入后提醒或自动做向量同步，并给出索引过期提示。对应 G4。
4. 精简输出：去掉重复的 URI 行，预算为 0 时不输出别名的 OMITTED 行，距离免责声明只打一次，给 `limit` 和索引视图加上限。对应 G5、G6。
5. 从客户端会话文件做一次真实会话的 token 计量。对应 G7。
6. 更新记忆 `core://agent/nocturne-memory`。对应 M1。

### 修复状态（2026-12-06，工作区未提交）

- 已修：1.27 语义距离门禁与 20 条 OOD 负向门禁；盲测改为读取正式库/正式索引只读副本、缓存键含模型名、复用生产门禁；召回通道不再把“语义没有新增结果”标成 `lexical+semantic`；summary/alias/正文写入返回同步提示；`semantic_search_memory` 补 `limit` 1–50 校验；报告 C8 的“8 个任务”改为 6 个，并补门禁后 E2E 数字。
- 未做：Memory 110 正文更新（需明确授权后写入并 sync）；索引视图分页；重复 URI 行精简。

## 8. 复核方法

### 读代码

按第 3–5 节给出的路径和行号核对。行号对不上时用 `grep` 定位符号名。

### 线上只读调用

通过 MCP 调用 `read_memory`、`search_memory`、`semantic_search_memory`。注意 `search_memory` 在词法结果少于 3 条时会自动调用 Embedding API，产生费用，请控制次数。

| 调用 | 预期 | 复现 |
|---|---|---|
| `read_memory("system://boot")` | 不出现正文，有预算行 | C1 |
| `read_memory("core://agent", detail="summary")` | 不出现正文 | C3 |
| `read_memory("core://agent", start_line=1, end_line=8)` | `Content lines: 1-4/4` | C4 |
| `search_memory("咖啡拉花 量子计算", limit=5, token_budget=0)` | 5 条全部 `Match: SEMANTIC` | G1 |
| `search_memory("绩效汇报", limit=5, token_budget=0)` | 1 条词法 + 4 条语义 | G2 |
| `search_memory("列注释", limit=5, token_budget=0)` | 出现两行 `Alias ... [OMITTED]` | G5 |

### 审核时的调用记录

15 次 `search_memory`，没有 `Match:` 标注的是词法命中：

| 查询 | limit / 预算 | 结果 |
|---|---|---|
| 召回 语义 | 10 / 300 | 2 词法 + 8 语义，预算 300/300 |
| 召回 语义 | 5 / 0 | 前 5 条与上一行一致 |
| 触发词 别名 | 10 / 0 | 10 语义 |
| 检索词 | 5 / 0 | 5 词法 |
| 检索词 | 20 / 0 | 20 词法，`core://agent` 排第 10 |
| 工作原则 | 5 / 0 | 2 词法 + 3 语义 |
| 按需 | 5 / 0 | 5 词法 |
| Nocturne | 5 / 0 | 5 词法 |
| 按需加载 | 10 / 默认 | 3 词法，预算 400/1200 |
| memory-governance | 5 / 0 | 5 词法 |
| 咖啡拉花 量子计算 | 5 / 0 | 5 语义 |
| 列注释 | 5 / 0 | 1 词法 + 4 语义，另有 2 行别名 OMITTED |
| 绩效汇报 | 5 / 0 | 1 词法 + 4 语义 |
| 4141 | 4 / 0 | 3 词法 |
| jenkins | 4 / 0 | 2 词法 + 2 语义 |

另有 1 次 `semantic_search_memory`，见 C10。

### 可选的完整复跑

审核没有执行。执行前先读脚本，确认不会写正式库。端到端评测脚本应按报告所述使用隔离副本。

```powershell
cmd /c scripts\run-tests.bat -q
cmd /c .venv\Scripts\python.exe scripts\experiments\recall_v4_blind_eval.py --gate
```

### 复核约束

- 只读。不修改仓库文件、不提交 git、不改配置。
- 不写入正式记忆库和同目录的向量索引 `work-memory-vectors.db`。
- 不调用 `create_memory`、`update_memory`、`update_memory_summary`、`delete_memory`、`add_alias`、`manage_triggers`。
- 不单独启动 uvicorn 或开发服务器。8233 端口由 DSH 连接器启动的 MCP 进程占用。
- 不把 API Key、Token 写进输出或文档。
- 不确定就写不确定，区分亲眼看到的和推断的。
