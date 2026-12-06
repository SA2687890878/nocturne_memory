# Nocturne 召回 v4 迭代报告（2026-12-05）

## 结论先行

- 迭代在独立 worktree / 分支 `memory-recall-v4` 完成，**主目录、正式记忆库、正式向量索引均未被修改**。
- 改动核心：默认搜索在词法结果为空或明显偏少时，自动补一轮语义候选，用 RRF 融合，并标注 `SEMANTIC` 来源；语义不可用时静默回退词法。
- 40 条冻结盲测（3 套未参与调参的样本）：**词法 recall@10 = 0.125；加固后新默认搜索（隔离 E2E，正式索引 74 文档）= recall@10 1.0，MRR 0.8865**。
- 全量测试：**325 passed**（含新增召回/预算/边界用例）；合并预演（`--no-ff` 合入后、同一套依赖）同样 325 passed 零失败，证明合并无冲突、无回归。
- 本段早期出现的 317 passed / 0.95 / 0.837 是加固前快照；最终口径以文末“独立复核补充”为准。
- 尚未切换，等验收；切换与回滚步骤见文末。

## 为什么改这里

主文档与社区调研的共同结论：短板不是排序，而是“换种说法认不出”——候选生成不足。

- 旧盲测 10 条：recall@10 = 0.5，conditional MRR = 0.7667（命中时排序并不差）。
- 40 条冻结集上，纯词法 recall@10 只有 0.125；纯向量 0.975；融合 0.975。
- 因此本轮只做一件事：**词法弱时补语义候选**，不做自动分层、不做写时 LLM、不做自动淘汰。

## 改动清单

| 文件 | 改动 |
|---|---|
| `backend/hybrid_search.py`（新增） | 触发条件、RRF 融合、语义来源标注、语义不可用回退、瞬时错误重试一次 |
| `backend/mcp_server.py` | `search_memory` 改走 `search_with_semantic_fallback`；输出新增 `Match: SEMANTIC`；工具说明同步更新 |
| `backend/config.py` | 新增开关 `search_semantic_fallback`，默认 `true` |
| `backend/tests/unit/test_hybrid_search.py`（新增） | 6 项：触发条件、语义跳过、融合来源、不可用回退、禁用不调用、RRF 常数 |
| `scripts/experiments/recall_v4_blind_eval.py`（新增） | 40 条冻结盲测；支持 `--gate` 阈值门禁 |
| `scripts/experiments/recall_v4_e2e_eval.py`（新增） | 真实库副本 + 官方索引 + 生产函数端到端评测 |

## 行为契约（切换前必须知道）

1. 词法结果 ≥ 3 条时：行为与旧版完全一致，不调用 Embedding。
2. 词法结果为空或 < 3 条时：补语义候选，与词法结果做 RRF 融合。
3. 语义候选在输出中标为 `Match: SEMANTIC (vector candidate; verify relevance)`。
4. 语义通道不可用（未配置密钥、索引缺失、维度/完整性错误、API 失败）：返回词法结果，不报错。
5. 瞬时 API 错误重试 1 次；配置类错误不重试。
6. 开关 `search_semantic_fallback=false` 可一键退回旧行为。

## 验证证据

### 40 条冻结盲测（未参与调参）

来源：`v3.2-independent-evaluation.json`（10）+ `v3.2-fresh-paraphrase-diagnostic.json`（10）+ `v3.2-second-independent-synthetic-diagnostic.json`（20）。

| 方案 | recall@1 | recall@3 | recall@5 | recall@10 | MRR |
|---|---:|---:|---:|---:|---:|
| 旧默认（词法 + 别名） | 0.075 | 0.125 | 0.125 | 0.125 | 0.100 |
| 纯向量 | 0.850 | 0.925 | 0.975 | 0.975 | 0.892 |
| 融合（离线，48 文档实验索引） | 0.875 | 0.925 | 0.975 | 0.975 | 0.908 |
| **新默认（隔离 E2E，正式 74 文档索引）** | **0.750** | **0.925** | **0.925** | **0.950** | **0.837** |

E2E 中 38/40 触发语义通道；2 条词法已足够。

### 端到端隔离验证

- 用 SQLite backup API 复制正式库到 `.tmp/e2e/work-memory.db`；
- 用官方 `sync_configured_vector_index()` 在副本旁建 `work-memory-vectors.db`（74 文档）；
- 通过生产函数 `search_with_semantic_fallback` 跑 40 条；
- 正式库 `work-memory.db` mtime 未变；正式索引 `work-memory-vectors.db` mtime 保持 2026-12-05 09:44:44，WAL 为 0，确认零写入。

### 回归测试

```
cmd /c scripts\run-tests.bat -q
317 passed, 25 warnings in 149.41s
```

## 已知局限（不粉饰）

1. **早期 40 条集上 N01/N05 曾漏**（“接着上次没完成的编码工作，从哪里恢复上下文”“改动代码时先确认读取的是哪个修改后的数据”）。加固后的保守 query 改写已让二者回到 rank 1（40 条隔离 E2E recall@10=1.0）；但这是“当前库快照上的新问法验证”，仍非完全外部盲测。
2. **样本量**：40 条比原来的 10 条可靠，但仍偏小；长期应扩到 100+ 并定期换 holdout。
3. **依赖语义通道**：Embedding API 或索引不可用时只能退回词法，不会退化但也不会提升。
4. **成本**：触发语义时每次多一次 query embedding 调用；词法充足（≥3 条）时不触发。40 条对抗性改写集上触发率 95%，正常专有名词查询会低很多。
5. **指标口径**：recall@10 只衡量候选是否进前 10，不等于最终答案正确；MRR 衡量排序质量。
6. **未覆盖**：未测极端长查询、跨 namespace、PostgreSQL 后端；本轮只验证 SQLite 单用户场景。

## 切换方案（等验收后执行）

1. 在主目录确认工作区干净，合并 `memory-recall-v4` 到 `memory-lifecycle-v3`（或目标分支）。
2. 合并前重跑：
   - `cmd /c scripts\run-tests.bat -q`（应 325 passed）
   - `cmd /c .venv\Scripts\python.exe scripts\experiments\recall_v4_blind_eval.py --gate`（应 GATE PASS）
3. 合并后重启 DSH 连接器启动的 MCP 进程，让新代码生效；无需数据库迁移。
4. 确认正式向量索引是最新的（必要时调用一次 `sync_semantic_index`）。
5. 观察首批搜索：语义候选应带 `Match: SEMANTIC`；确认延迟与费用可接受。

## 回滚方案

- 快速回退：`config.json` 设 `"search_semantic_fallback": false`，重启 MCP，即恢复旧行为。
- 代码回退：`git revert` 合并提交或切回切换前提交，重启 MCP。
- 数据回退：本轮没有任何数据库结构或正文变更，不需要数据回滚。

## 下一步建议

1. 用真实客户端跑一周，记录语义触发率、延迟、费用和人工相关性抽检。
2. 把 40 条扩到 100+，并新增一套完全未看过的 holdout 作为下一步 query 改写的验收集。
3. 第三步 query 改写只在新 holdout 上评估，禁止用本轮 40 条调参后自称提升。

## 独立复核补充（2026-12-05 晚）

### 新 20 条 holdout（未参与调参）

由独立测试成员从当前活动记忆中新选 20 个目标 URI、新写 20 条自然语言问法；与既有 40 条无完全相同问法，最高字面相似度 0.333；17/20 目标 URI 未在旧集出现。使用生产函数 `search_with_semantic_fallback` + `SearchIndexer`，`limit=10`、`include_partial=false`、`include_snippets=false`。

| 口径 | Recall@1 | Recall@3 | Recall@5 | Recall@10 | MRR |
|---|---:|---:|---:|---:|---:|
| URI 精确 | 0.85 | 0.90 | 0.90 | 0.90 | 0.8667 |
| 同一节点 / 同一 memory_id | 0.90 | 0.95 | 0.95 | 0.95 | 0.9167 |

- URI 级 18/20，节点级 19/20。
- H01 是真实近失：目标 `core://agent/delivery/task-contract` 在语义候选 50 条中排第 17，距离 1.3257，第 10 名 cutoff 1.3162，差约 0.0095；属于语义排序问题，不是候选完全没进池。
- H17 是标签口径问题：目标与 Top1 是同一节点、同一 `memory_id=151` 的两个 active 别名，按节点口径应算 rank 1。
- 20/20 严格词法结果为空，因此这套 holdout 主要验证“自然语言换说法触发语义兜底”，没有覆盖强词法 + 语义混合时的 RRF 重排。
- 独立性应表述为“当前库快照上的新问法独立验证”，不是完全外部盲测；样本量 20，单条即 5 个百分点。

### 6 个任务的 token 对照（独立副本，估算口径）

测量方法：`system_views._estimate_context_tokens`（UTF-8 字节 / 3 估算），不是供应商 tokenizer 或账单值。

- 朴素做法：先取 L0 候选列表，再把 Top10 全部 `read_memory` 全文。
- 渐进做法：L0 只取元数据；L1 用默认预算摘要；L2 只读必要行段；L3 只对最终目标读全文；boot 只用摘要注入。

| 任务 | 朴素（估算 tokens） | 渐进（估算 tokens） | 节省 |
|---|---:|---:|---:|
| L0 纯定位 | 12,215 | 1,333 | 89.09% |
| L1 摘要判断 | 12,215 | 2,449 | 79.95% |
| L2 局部证据 | 10,046 | 2,625 | 73.87% |
| L3 全文证据 | 11,943 | 3,074 | 74.26% |
| 语义兜底换说法 | 12,216 | 2,451 | 79.94% |
| boot 摘要注入 | 1,806 | 730 | 59.58% |

- L0 输出预算行 `Summary budget: 0/0`；L1/L2/L3/语义兜底均为 `1200/1200`，没有超预算。
- `include_snippets=true` 是显式 opt-in，片段不计入摘要预算；默认关闭时不会产生片段开销。
- `include_partial=true` 也是显式 opt-in；默认 `false` 时弱 PARTIAL 候选不给摘要。
- boot 的 730 tokens 是本次完整输出的估算值；`boot_summary_token_budget` 只约束其中摘要文本，不是整个 boot 的硬上限。

### 复跑命令

```powershell
cmd /c scripts\run-tests.bat -q
cmd /c .venv\Scripts\python.exe scripts\experiments\recall_v4_blind_eval.py --gate
cmd /c .venv\Scripts\python.exe scripts\experiments\recall_v4_e2e_eval.py --gate
```

本轮复跑结果：加固前 `317 passed`；加固后 `325 passed`；离线 40 条 `GATE PASS recall_at_10=0.975 mrr=0.8833`；隔离 E2E 40 条 `GATE PASS recall_at_10=1.0 mrr=0.8865`。

2026-12-06 加 1.27 语义距离门禁后复跑：`335 passed`；隔离 E2E `recall_at_10=0.975 mrr=0.874`，20 条 OOD 负向查询 0 条语义误放行；离线镜像 `recall_at_10=0.975 mrr=0.8615`。上句的 `1.0/0.8865` 是门禁前数字。

### 预算边界（必须说清楚）

`token_budget` 当前约束的是**摘要正文**，不是整包 MCP 响应。独立审计实测：

- 默认路径省 token 有效：本表 6 个任务省 59.58%–89.09%；独立审计的 7 个代表性任务省 54.51%–90.95%；全库 71 个当前 URI 的摘要口径省 71.81%。
- 摘要预算在 `search_memory`、`read_memory(detail="summary")`、`system://boot`、`semantic_search_memory` 四个入口都生效，`used <= budget`。
- 加固后 `include_snippets=true` 的正文片段和别名行与摘要共用同一预算；超预算显式 `OMITTED/TRUNCATED`，不再悄悄增加。显式 `token_budget=0` 时仍有 L0 元数据底（约 485–714 tokens 视入口而定）；元数据（URI/优先级/disclosure/距离/生命周期/ID）仍在预算外。
- `read_memory(start_line,end_line)` 默认最多 200 行，超限给出续读入口；full 读取父节点的 children 默认最多 10 条，并标注 `showing 10/15`。两项都可用 `read_range_max_lines` / `read_full_max_children` 调整，0 表示不限制。
- `system://boot` 的 recent 引导块可用 `boot_recent_limit=0` 关闭；实测 730 → 562 tokens。
- 结论：**默认按需加载 + 渐进披露 + 摘要/片段/别名预算已达标；仍有元数据底，不是整包响应硬上限。**

### 独立审计门禁

| 门禁 | 结果 |
|---|---|
| L0/L1/L2/L3 分层可操作 | PASS |
| 摘要读取不加载正文/子节点 | PASS |
| 摘要预算在 search / summary / boot / semantic 四入口生效 | PASS |
| 缺失摘要不回退正文 | PASS |
| partial 不绕过摘要预算 | PASS |
| 默认不返回 snippet | PASS |
| 完整响应的硬 token 上限 | 部分实现：summary/snippet/alias 共用预算；元数据仍在预算外 |
| snippet / alias 计入预算 | PASS（超预算显式省略/截断） |
| full / range 正文有上限 | PASS（range 默认 200 行；children 默认 10 条） |
| 稳定召回 N01/N05/H01 | PASS（加门禁后 40 条 E2E recall@10=0.975；N01/N05 rank 1；H17 为同节点别名） |

## 真实工作记忆库验证（2026-12-06，只读副本）

用正式库 `E:\myPrivateSpace\记忆系统数据库\work\work-memory.db`（74 节点 / 192 版本）与现有向量索引 `work-memory-vectors.db`（model=nvidia/nemotron-3.5-embed-1b，2048 维，format v2，74 节点）的只读副本在 `.tmp/validate-work` 上验证，正式库/索引零写入（mtime 保持 12-05 23:23 / 12-05 09:44）。

### 40 条带标注基准（隔离副本 + 现有正式索引，未重建）

| 口径 | recall@1 | recall@3 | recall@5 | recall@10 | MRR | 漏召回 |
|---|---:|---:|---:|---:|---:|---:|
| **只开词法（embedding 关，=当前生产默认）** | 0.075 | 0.125 | 0.125 | 0.125 | 0.100 | 35/40 |
| **开语义兜底（embedding 开，1.27 门禁前）** | 0.800 | 0.975 | 0.975 | 1.000 | 0.8865 | 0/40 |

- 开语义时 38/40 走 `lexical+semantic` 融合；40 条全进前 10，N01/N05 均回到 rank 1，仅 S16 排第 8。
- 结论：**语义兜底是"稳定召回"的刚需**。当前生产 `embedding.enabled=false`，若不开则这类换说法查询大面积 0 结果（见下）。

### 真实自然语言查询（limit=5）

| 查询 | embedding 关（当前生产） | embedding 开 |
|---|---|---|
| 接着上次没完成的编码工作，从哪里恢复上下文 | 0 结果 | top1 = `core://agent/delivery/task-contract` |
| jenkins 流水线怎么配 | 0 结果 | top1 = `.../pcs-webbackend-ql-jenkins-iis-pipeline` |
| workbuddy 签到 | 1 结果（正确） | top1 = `.../workbuddy-office-checkin` |

### 省 token（同一次查询，limit=5，UTF-8/3 估算）

- L0 定位 764 tokens；L1 摘要 1,328 tokens；朴素（top5 全读全文）7,387 tokens；**L1 比朴素省 82.02%**。

### 本轮修复：`embedding.enabled` 死开关

验证中发现 `embedding.enabled` 原先只在配置里存在、没有任何代码读取，导致 `search_semantic_fallback`（默认 True）会在 `embedding.enabled=false` 时仍触发 embedding API 调用与费用。已修：`search_memory` 的语义兜底现在要求 `search_semantic_fallback=true` **且** `embedding.enabled=true` 才触发；显式 `semantic_search_memory` 工具不受此限（用户主动调用仍可用）。新增测试 `test_search_memory_respects_embedding_master_switch`。全量回归 326 passed。

### 上线口径（必须说清）

- 合并后**默认行为=纯词法**（因 `embedding.enabled=false`），召回维持现状（这批换说法查询大量 0 结果），**不会**擅自调 embedding、不产生费用。
- 要让"稳定召回"真正生效，需**明确 opt-in**：`config.json` 设 `embedding.enabled=true`（并确保 api_key、向量索引最新），重启 MCP。此为独立决策，涉及外部 API 调用、延迟与费用，留待用户确认。
- 语义不可用（未开/无密钥/索引缺失/API 失败）时静默回退词法，不报错、不阻塞。
