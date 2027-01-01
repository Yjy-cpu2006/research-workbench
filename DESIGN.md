# DESIGN — daily_watch 定时任务健壮性优化

## 目标与非目标

### 目标

修复 daily_watch 运行中暴露的四类故障，使单次运行具备：防并行、Zotero 失败可追溯、
模型名单一来源、全文获取双通道。

### 非目标

- 本版本不更换数据源（firecrawl / EuropePMC / PubScholar 保持现状）
- 本版本不重构主流程（health → search → eval → fulltext → zotero → report 顺序不变）
- 本版本不改调度时间（12:00 每日触发不变）
- 本版本不做评估并发（CPU 推理并行会被 E 核拖累，维持串行）
- 本版本不引入第三方依赖（进程锁用标准库）
- 本版本不修复 EBI 服务端故障本身（外部依赖，仅做降级）

## 需求

- FR-1 进程互斥（→ AC-01）：daily_watch 同一时刻只允许一个实例运行；第二个实例
  检测到锁后以退出码 0 静默退出，并在日志记录一句原因。
- FR-2 Zotero 失败可追溯（→ AC-02）：`add_by_identifier` 失败（MCP down / 返回
  失败）的 keep 条目必须进入 `pending_zotero.json` 队列，次日自动补入；队列写入
  必须原子。
- FR-3 模型名单一来源（→ AC-03）：日报、日志、思路笔记中的模型名一律从
  `paper_eval.EVAL_MODEL` 派生，代码中不得出现第二处模型名字面量。
- FR-4 全文双通道（→ AC-04）：EBI 全文获取失败（HTTP 500/超时）且候选有 DOI 时，
  改用 firecrawl 抓 DOI 页面题录，标记 `is_metadata_only`，不让 OA 论文空手而归。
- FR-5 PubScholar 失败重试（→ AC-07）：`run_pubscholar` 返回 error（未捕获响应/
  浏览器失败）时自动重试一次（间隔 15s），两次都失败才记入 failed_keywords；
  实测单次失败率约 50%（12-20 一天 33 次），重试可将有效命中率提到 ~75%。
- FR-6 运行摘要含失败明细（→ AC-08）：`save_state` 的 summary 字段在存在失败时
  追加「pubscholar=error / zotero=failed:N」片段，看板一眼看到哪个环节挂了，
  不用翻日志。
- FR-7 MCP 熔断（→ AC-09）：Zotero MCP 半死/未启动时，`_mcp_call` 单次子进程超时
  由 300s 降到 120s（内层 urllib 就是 60s）；一旦某次调用耗尽 3 次尝试仍以进程级
  失败告终，本轮后续调用直接快速失败，交给 `add_fails_streak` / `note_fails`
  熔断把条目落进失败队列。每次运行开始复位。实测依据：12-21 一轮 217 分钟里有
  87 分钟耗在 MCP 半死的重试上。

## 系统边界

daily_watch.py 是唯一入口，向上被 Windows 计划任务（12:00 触发）和手动补跑调用；
向下依赖：firecrawl CLI（检索）、EuropePMC REST（全文）、PubScholar Playwright
（中文专项）、Zotero MCP（入库）、Ollama（评估）、ingest.py（索引）。本次改动只
触碰 daily_watch.py 内部与对应测试，不改变任何对外接口（命令行参数、state JSON
结构、日报路径、Zotero 分类结构均保持不变）。

## 模块职责

| 模块 | 职责 | 本次改动 |
|------|------|----------|
| `daily_watch.main` | 流程编排、日志、state 落盘 | 入口加进程锁 |
| `daily_watch._zotero_add` | keep 条目入 Zotero | 失败分支全部落队列 |
| `daily_watch._pending_save` | 失败队列持久化 | 临时文件 + `os.replace` 原子写 |
| `daily_watch._eval_and_report` | 评估/全文/入库/日报编排 | 模型标签动态化、全文兜底 |
| `paper_eval.EVAL_MODEL` | 评估模型单一来源 | 不改（被 daily_watch 引用） |
| `litlib.generate` | Ollama 调用（json_mode） | 不改 |
| `test_daily_watch.py` | 单元测试 | 新增锁/队列/标签用例 |

## 数据流

```
计划任务/手动 → main()
  ├─ 进程锁（新增，拿不到即退出）
  ├─ health_check → workbench.py --check
  ├─ run_firebridge → firecrawl CLI → 候选池
  ├─ run_europepmc_chlorella / run_pubscholar → 补充候选
  ├─ _filter_incremental → Zotero 已有标识去重
  ├─ _eval_and_report
  │    ├─ paper_eval.eval_batch → Ollama（qwen3-4b-nothink, format:json）
  │    ├─ pick_top → fetch_fulltext（EBI）→ 失败时 firecrawl 兜底（新增）
  │    ├─ _zotero_add → MCP add_by_identifier
  │    │    └─ 失败 → _pending_add（本地队列，原子写，新增保证覆盖全失败分支）
  │    └─ _write_report → reports/daily_watch_YYYY-MM-DD.md
  └─ save_state → tasks_state/daily_watch_state.json
```

## 错误与重试

- 进程锁竞争：非阻塞获取，失败即退，不重试（并行是正常场景，静默让路）
- MCP 调用失败：保留现有 3 次退避重试；重试耗尽后必须落失败队列（本次修复点）
- `_pending_save`：写临时文件后 `os.replace` 原子覆盖，两进程竞争也不会写坏 JSON
- EBI 全文失败：现有 48s 退避 + 90s 超时不变；耗尽后新增 firecrawl 兜底一次
- firecrawl 兜底失败：沿用现有 `is_metadata_only` 降级，不阻塞主流程

## 安全边界

- 凭证读取：不新增任何凭证；Zotero MCP、firecrawl、Ollama 均复用现有本机服务，
  无密钥参与（MCP 走 127.0.0.1 HTTP，firecrawl 走本地 CLI，Ollama 走本地 API）。
- 锁文件只放 `tasks_state/` 内，不含任何敏感数据。
- 不新增网络端点；firecrawl 兜底复用现有 CLI 与 `FIRECRAWL_HOME`。
- 高危动作确认：不删除 Zotero 条目、不改分类结构、不批量重跑历史数据——这些
  动作如未来需要，必须人工确认后单独执行，本版本全部不涉及。
- 失败队列只追加题录字段（title/source/ident），不写摘要全文，控制文件体积。

## 关键取舍

- **锁用 OS 级文件锁而非 PID 文件**：进程崩溃时 OS 自动释放，不会留死锁；
  PID 文件需要 stale 检测，复杂度高且仍有竞态。
- **并行第二实例退出码用 0 而非 1**：调度器把非 0 记为失败并告警；并行让路是
  正常行为不该告警。日志里有一句说明即可人工排查。
- **失败队列在 MCP 调用前就写**：如果等 MCP 失败再补写，MCP 进程级崩溃（连接
  拒绝）时日志有但队列空——先写后删（成功移出）保证 at-least-once。
- **全文兜底只对有 DOI 的候选**：无 DOI 的候选 firecrawl 也无从抓起，保持原样。

## 不变量

- `daily_watch_state.json` 的顶层键（task/run_at/health/search/eval/summary）不变
- 日报文件名与存放路径不变（`reports/daily_watch_YYYY-MM-DD.md`）
- Zotero「文献雷达 > 日期」与主题子分类结构不变
- `pending_zotero.json` 的 `{"items": [...]}` 结构不变
- 评估输出 JSON 五键（verdict/novelty/evidence/detractor/why）不变
- 命令行参数（--dry-run / --recent-days / --europepmc 等）不变

## 验收标准

- AC-01（FR-1）: 命令 `python daily_watch.py --dry-run` 在持锁状态下再起一个同
  命令实例，期望：第二实例日志含「已有实例运行」，进程退出码为 0。
- AC-02（FR-2）: 命令：临时把 `_ZOTERO_MCP_CALL` 指向不存在路径后调用
  `_zotero_add(keep_list)`，期望：`json.load(pending_zotero.json)["items"]` 长度
  等于 keep_list 长度（断言队列非空）。
- AC-03（FR-3）: 命令 `grep -n "gemma3\|qwen3" D:/科研工作台/daily_watch.py`，
  期望：仅命中 `EVAL_MODEL_LABEL` 派生行一处，无第二处模型名字面量（断言计数
  为 1）。
- AC-04（FR-4）: 命令：mock `fetch_fulltext` 返回 `ok=False` 且候选含 DOI，调用
  `_eval_and_report`，期望：候选 dict 获得 `is_metadata_only=True` 且 firecrawl
  兜底被调用一次（断言 mock 调用次数）。
- AC-05（回归）: 命令 `python -m pytest test_daily_watch.py test_lit_scripts.py -q`，
  期望：退出码 0，全部通过；且运行期间不得向
  `D:/StudyLab/literature/logs/daily_watch_*.log` 追加任何行（日志目录与锁文件
  均指向临时目录，测试不依赖生产线状态）。
- AC-06（端到端）: 命令 `python daily_watch.py` 真实补跑一次，期望：退出码 0、
  日报生成、Zotero 入库 ≥1 篇、日志无异常堆栈。
- AC-07（FR-5）: 命令：mock `run_pubscholar` 首次返回 error、第二次返回 ok，调用
  主流程，期望：`run_pubscholar` 被调用 2 次（断言 mock call_count == 2）且最终
  采用第二次结果。
- AC-08（FR-6）: 命令：构造 search.status="error" 的 state 调 `save_state`，期望：
  `daily_watch_state.json` 的 `summary` 字段含「search=error」子串（断言 in）。
- AC-09（FR-7）: 命令：mock `subprocess.run` 返回 returncode=1，连续调 `_mcp_call`
  两次，期望：第一次抛 RuntimeError 后 `daily_watch._MCP_DOWN is True`，第二次立即
  抛「已熔断」且 `subprocess.run` 总调用次数仍为 3（不再重试）；`main()` 开头复位
  后第三次调用恢复真实调用路径（断言 _MCP_DOWN 变回 False）。

## 附：daily_watch.py 拆分方案

`daily_watch.py` 同时承担检索、去重、评估、入库、遥测。拆分的约束不在代码，在测试：
`test_daily_watch.py` 直接依赖其中 40 个函数，并对 `log`、`_mcp_call`、`_zotero_add`、
`STATE_DIR`、`LOG_DIR`、`REPORT_DIR`、`_write_report`、`_ensure_ollama`、`run_pubscholar`、
`FULLTEXT_BUDGET_S`、`VENV_PY`、`_ZOTERO_MCP_CALL` 等名字做 `mock.patch.object(daily_watch, ...)`。
函数一旦搬去别的模块，它调用的这些名字就从新模块解析，测试打的补丁不再生效。

分三步，每步独立可回滚、全量测试绿才进下一步：

1. **纯函数层**（已执行）：`dw_lib.py` 只收「入参给什么就算什么」的函数与常量——不读
   `STATE_DIR`/`LOG_DIR`/`REPORT_DIR`、不走 `log`、不调 MCP/子进程/网络。边界判定看行为
   而非调用图：`_source_to_identifier`（pmcid 反查发网络请求）、`_pending_load`
   （读队列文件）、`_reset_mcp_breaker`（改熔断状态）虽不在被 patch 名字的闭包里，也留在
   `daily_watch`。`daily_watch` 用显式名单原名回导，外部与测试仍用 `daily_watch._xxx`。
2. **注入式日志与状态**（中风险，需同步改测试）：把 `log`、`STATE_DIR`、`LOG_DIR` 收进
   一个 `Runtime` 对象并在函数间显式传递，测试改为构造 `Runtime` 而不是 patch 模块属性。
   这一步做完，Zotero 入库（`_zotero_*`）、检索（`run_*`）、评估与报告才能各自成模块。
3. **按职责成模块**：`dw_search.py` / `dw_zotero.py` / `dw_eval.py` / `dw_report.py`，
   `daily_watch.py` 只留 `main()` 与参数解析，目标 ≤ 500 行。

重评信号：若近期还要持续给 `daily_watch` 加功能，再做第 2 步；若功能已稳定，停在第 1 步即可，
第 2、3 步的收益不足以抵消改上百项测试的风险。

## 附：HTTP 与 XML 信任边界（2026-12-28）

采集器抓取的 URL 全部来自外部 API 的返回（OpenAlex locations、Unpaywall 解析出的
直链、arXiv 的 `link`），是不可信数据；`urllib` 原生还认 `file://`。因此：

- `harvest_http.assert_safe_url(url)`：`fetch()` 入口只允许 http/https 且目标解析不到
  环回/私有/链路本地/保留地址（DNS 解析失败不拦，交给请求自身报错——离线时不应改变
  错误类型）。装进全局 opener 的 `_SafeRedirectHandler` 对**每个重定向跳**逐跳校验。
- arXiv 响应解析：优先 `defusedxml`；无则解析前显式拒绝含 `<!DOCTYPE`/`<!ENTITY` 的
  响应（`harvest_http.guard_xml`，arXiv Atom 从不返回这些）。arXiv 条目的 `a:id` 不入库。
- 5 个模块（harvest_http / harvest / harvest_sources / dep_health / link_check）统一
  开启 TLS 证书校验（此前全局 `CERT_NONE`，采集链路流量可被中间人篡改）。
- **已知残留**：校验在解析主机名之后连接，存在 DNS-rebinding 时间差；内网主机别名
  （如内网 DNS 给公网名字映射到内网 IP）会被拦，属预期。

## 变更 2026-12-28：MCP 列表响应形状兼容（防重复分类）

- **问题**：Zotero MCP 的 `get_subcollections` / `get_collection_items` 响应已从
  裸数组改成 `{"pagination": {...}, "results": [...]}`。`_ensure_day_collection` /
  `_ensure_topic_collections` 只认裸数组，把「已有」误判为「没有」→ 每次运行都
  `create_collection`，12-27/28 在「文献雷达」根下堆出 9 主题×12 套 + 日期×10 套
  共 111 个重复空分类（已一次性清理）。
- **规则**：
  - 新增 `_mcp_list(result)`（兼容裸 list / results / subcollections / items /
    collections / data.results，认不出返回 `None`）与 `_mcp_obj(result)`；
  - `_ensure_day_collection` / `_ensure_topic_collections` **fail closed**：
    列表读失败或形状认不出时返回 `None`/`{}`，绝不新建分类；
  - `_zotero_tree_identifiers` 递归子分类与条目都走 `_mcp_list`。
- **AC-10**：`python -m unittest test_collection_shape -v` 期望 8 项全过；
  真库调用 `_ensure_day_collection('6EJMDI2M','2026-12-28')` 返回既有 key、
  `_ensure_topic_collections('6EJMDI2M')` 返回 9 个既有 key，且 `collections`
  表数量不变、无同名同级重复。
