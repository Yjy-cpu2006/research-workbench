# 科研工作台 · 使用说明

位置：本仓库根目录（2026-12-03 从工作区搬来，符合「C 盘存数据、D 盘装程序」）。
桌面有 `科研工作台.lnk` 快捷方式（在 OneDrive 重定向后的真实桌面 `D:\OneDrive\Desktop`）；任务栏固定方法见第六节。

一个**本地、只读登记、按需启动**的科研入口。它把本机已有的科研软件与知识目录收拢到一个页面，不复制文件、不改写任何既有配置、不新增开机自启。

## 〇、快速开始（克隆到新机器）

```bash
git clone https://github.com/Yjy-cpu2006/research-workbench.git
cd research-workbench
python workbench.py            # 启动服务并打开浏览器
python workbench.py --check    # 或只做只读体检：哪些工具路径有效
python -m unittest test_workbench test_daily_watch test_coverage test_paths
```

**配置你的机器**：`config.json` 里所有路径都是 `${var}` 占位，
默认值在 `meta.bases`（相对仓库根的相对路径）。
开箱布局是「仓库与各软件目录同盘同级」（`${study}` → `../StudyLab`）。
布局不同时两种方式，不用改源码：

1. 改 `config.json` 的 `meta.bases` 值（相对路径或绝对路径都行）；
2. 或设同名环境变量覆盖（优先级更高），如 `set hermes=D:\tools\HermesSci`。

**路径脱敏是这个仓库的约定**：`config.json` 不允许出现明文绝对路径，
CI 有回归门拦截——要登记新工具请写 `${var}\...` 占位。
详见 `SECURITY.md`。

## 一、怎么启动

双击 `start-workbench.bat`，浏览器会自动打开 `http://127.0.0.1:8777/`。
停止服务：回到黑色控制台窗口按 `Ctrl+C`，或直接关窗。
**没有开机自启、没有后台保活**——只在你需要时启动，用完就停。
约定：AI 会话里做验证类操作需要服务时临时启动，验证完立即关闭，
不在会话里常驻，也不主动重启被系统回收的后台实例。

也可以手动运行：

```text
python workbench.py            启动服务并打开浏览器
python workbench.py --check    只读体检，不启动任何程序
python workbench.py --no-browser
```

直接双击 `index.html` 只能看流程和规则，卡片不显示——卡片由本地服务从配置文件生成，且浏览器不允许从 `file://` 页面启动本地程序。

## 二、它做了什么

- **统一入口**：把 43 项已实测存在的工具/目录按「输入 → 中枢 → 分析 → 输出 → 辅助」五层排好，一键启动或打开。v2 起卡片由 `config.json` 动态生成，不再双份维护。
- **任务进度**：流水线总览里有 18 阶段勾选面板（10 个主线阶段 + 论文 X 光 8 问 + 两道橙色门禁）。状态存服务端 `state.json`（`GET/POST /api/pipeline`）并双写浏览器本地，清缓存或换浏览器不丢失；静态预览（file://）仍走本地存储。它只记录流程，不证明实验或结论真实。**进度按课题分开存**（2026-12-06）：面板顶部下拉切换、可新建课题，课题名与 Obsidian 的 `project` 字段保持一致；旧版单份进度首次读取时自动迁到「默认」课题，不丢勾选。**2027-01-01 v3 起**：阶段表与门禁依赖改由后端 `workflow.py` 单一维护、`GET /api/workflow` 下发；每阶段可点「备注」记一条证据/备注（随进度存 `state.json`，单条 ≤1000 字，清空进度时一并清空）；两道门禁是否满足由后端按前置阶段计算并回传（只提示、不拦保存）；课题支持重命名 / 删除（删前自动备份、至少保留一个课题）。
- **今日概况**（2026-12-06）：页面顶部一条只读芯片栏，把已经在跑的东西摊开——雷达今日新增篇数与最近一次运行、sci-memory 记忆库条数、技能索引项数、D 盘剩余空间（低于 12% 转黄告警）。数据来自 `/api/dashboard`，**只读聚合** `config.json → meta.ops` 指向的雷达目录 / 记忆库 / 技能索引：不启动进程、不写盘、不联网；任一数据源缺失就少显示一项，不影响页面。芯片里的「看摘要」直接打开雷达摘要文件（登记为 `radar-digest`）。芯片下方「建议先精读」列出最近一批里 triage 已抽出断言的论文（最多 8 条，含量化证据）：这些断言是程序校验过的摘要原文子串，**未核全文**。
- **规则入口**：九份 GitHub 经验裁剪出的规则文档已登记进对应层级——研究流水线状态机、知识库四层管道规则、文献筛选评分卡、可复现性分级清单、我的技能地图、技能安装快照、库备份与同步风险说明、文献工作流方法规则、可追溯写入纪律；加上之前的完整性门禁清单、课题记忆隔离规则、文献自测卡片。
- **文献分析 MCP**（2026-12-03）：注册 `obsidian-literature`（obsidian-vault-mcp 3.0.2，D 盘独立 venv），与既有 `zotero-mcp` 并存；stdio 按需拉起、不常驻。Zotero 工具需桌面端本地 API（23119）开启后才可用；MinerU 外部解析未启用。配置备份 `~/.workbuddy/mcp.json.bak-20261203`。
- **体检**：`/api/health`（精简状态位，每 15 秒轮询用；`?full=1` 回带路径的完整版）与 `--check` 会逐条核对登记路径，缺失项直接标红；启动器只允许白名单 id，不接受任意路径参数。端口探测并行 + 2 秒 TTL 缓存，`/api/ping` 不再调用健康检查。
- **启动保护**：同一工具 3 秒内不重复启动；登记了 `check_port` 的服务（如本地知识工作台 8776）若已在运行，按钮直接提示「已运行」，不会再开一个。
- **运行状态可见**（2026-12-03，借鉴 gethomepage 的 siteMonitor）：登记了 `check_port` 的服务卡片显示「● 运行中」，启动成功立即刷新，此后每 15 秒自动更新。
- **快速搜索**（2026-12-03，借鉴 gethomepage quick search）：顶部搜索框按名称/描述过滤工具卡片，按 `/` 聚焦，Esc 清空。
- **写操作来源校验**（2026-12-03）：`/api/launch` 只接受本机页面发起的请求（Origin/Host 必须为环回地址），伪造来源直接 403，防 DNS rebinding 与跨站驱动启动。
- **配置热加载**（2026-12-03）：`config.json` 按 mtime 缓存，改动保存后下一次请求立即生效，无需重启服务。
- **在线文献服务入口**（2026-12-03）：新增 `url` 类型登记——WisPaper AI 文献检索（wispaper.ai，5 亿+文献 AI 搜索）与 DeepXiv 精读 API（data.rag.ac.cn，分层读 arXiv）；卡片按钮为「打开网页」，scheme 白名单 http/https，不探测连通。科研平台侧已同步接入 DeepXiv 的 MCP（sci-deepxiv，见 ${hermes}/mcp/sci_deepxiv_mcp.py，架构参考 github.com/DeepXiv/deepxiv_sdk）。
- **最近使用**：成功启动的工具会记进浏览器本地存储，页面顶部出现最近 3 项，点击即可再次启动；数据只在本机浏览器里。
- **每日文献雷达**（2026-12-03）：输入层新增 `python_script` 卡片，一键运行 `${hermes}/radar/daily_radar.py`——三源检索（Europe PMC + arXiv + DeepXiv）→ 去重 → 新文献沉淀进科研平台记忆库，摘要读 `radar/digest/digest.md`，关键词改 `radar/radar.json`。另由 ZCode 定时任务每天 08:00 自动跑一次（当时电脑关机则跳过，不影响下一天）。
- **规则可见**：页面内置 citekey / project 衔接规则、AI 可信度标记、日常 10 分钟 + 每周 30 分钟节奏，不另写一份容易过期的文档。
- **StudyLab 文献三件套**（2026-12-06）：输入层新增三张卡片，全部零 API Key，与既有 wisper/DeepXiv/雷达并列为文献获取通道。来源为 GitHub 涨星榜项目的本机化改造（Firecrawl Local + last30days-skill + StudyLab 自建 RAG）：
  - `studylab-rag`（StudyLab 本地文献 RAG）：`${study}/literature` 的全离线文献问答（bge-m3 嵌入 + gemma3:4b 生成），ingest 入库 → ask 带页码出处提问 → cross_check 跨文献冲突检测；`--deep` 切 InternLM3-8B。启动器 `rag_console.cmd` 打开一个命令行，按提示敲命令。
  - `firebridge`（Firecrawl 文献联网检索）：复用 firecrawl-cli 未认证能力（本机可达 api.firecrawl.dev），含 `research` 索引（4300 万篇 PubMed/bioRxiv/medRxiv/arXiv 摘要语义检索 + 引用图扩展 + UniProt 蛋白注释）与 `search` 网页搜索（替代本机被墙的 DDG/Brave/Startpage）；结果写进 StudyLab `inbox/`，`lit ingest` 后转入本地 RAG 提问。桥接脚本 `${study}/literature/scripts/firebridge.py`，`web` 子命令为网页搜索入口。
  - `last30days`（近期热点研究）：`${USERPROFILE}/.zcode/skills/last30days/`（ZCode 技能），近 30 天 Reddit/HN/GitHub/YouTube/Polymarket 动态。零 key 下**实测 HN/GitHub/Polymarket 可用**（HN 6 条/87 分/98 评论）；**Reddit、网页全文搜索与 YouTube 在本机不可用，根因是网络层封锁**（DDG/Startpage/Brave/Reddit TCP 443 全部超时，非缺 key——系统代理 `127.0.0.1:26561` 已关闭且本机无代理软件）；网页搜索替代路径是 `firebridge.py web`。也可直接在 ZCode 对话里 `last30days <主题>` 调用。
  - 三者共享 StudyLab venv；`config.json` 备份为 `config.json.bak-20261206-studylab`（回落回 40 项）。
- **服务只在本地**：绑定 `127.0.0.1:8777`，不对外开放，不联网，无第三方依赖。
- **技能选型罗盘**（2026-12-04）：接入自微信文章《科研 Skill 怎么选？这 11 个超强开源项目，按科研全流程一次讲清》——**只取方法，不装项目**。把文章的六类流程映射到本机实测已有的技能/工具，每类给出「卡在哪一步 → 本机已有 → 一项可检查的交付物 → 判据」；附「新工具验收三问」（能指出具体问题 / 引用可追溯 / 输出便于修改）与跨宿主提醒。数据放在 `config.json` 的 `compass` 字段，`/api/tools` 下发，前端 `renderCompass()` 渲染；可被顶部搜索框过滤。**技能属于 WorkBuddy / ZCode 侧、无可执行路径，故不进 `tools` 登记表、不参与路径体检**，43/43 不受影响。
- **配置一致性体检**（2026-12-04）：`--check` 现在除逐项路径外，额外报告重复 id 与非法 stage——这两类问题原本会静默吞掉功能（重复 id 被后者覆盖；非法 stage 让卡片不显示却不报错）。
- **WorkBuddy 定时任务 daily_watch（思考型采集 + Zotero 归档）**（2026-12-07 升级）：Windows 任务计划程序 `WorkBuddy_daily_watch` 每日 12:00 唤起 `daily_watch.py`（不依赖 ZCode、不常驻会话、开机时错过不补跑）。六步流水线：① 只读体检工作台（`--check`，掉线只记录不修复）；② 读雷达 `radar.json` 的 12 关键词，分 2 批走 `firebridge.py search`（`--from` 近 3 年滚动窗 + `--sort date_desc` 下推 firecrawl 服务端，每词 6 条，共 72 候选）；③ **逐篇评估**：`paper_eval.py` 用 gemma3:4b（本地 CPU ~25s/篇）对候选池逐篇输出结构化判断（verdict keep/skip/unsure + novelty + evidence 原文照抄 + detractor），防幻觉：novelty 必须摘要原文支撑、脑补标"摘要未涉及"；按课题多样性截断到 36 篇；④ **Top5 全文获取**：`paper_fetch.py` 走 EBI EuropePMC REST（PMC 直链 PDF 被反爬，EBI 可达），JATS XML → 可读 Markdown 存 `papers/YYYY-MM-DD/`（用户读）+ `inbox/全文_*.md`（RAG 问答）；⑤ **所有 keep 归档 Zotero**：按 DOI/PMID 经模块级 `_mcp_call`（subprocess 调 WorkBuddy 的 mcp_call.py）调本机 Zotero MCP（127.0.0.1:23120）`add_by_identifier` 进「文献雷达 > 当日日期」子分类（`_ensure_day_collection` 查/建；**所有 keep 都入库**，不只 Top5——用户要求所有论文归 Zotero）；**入库前拉分类现有 DOI/PMID 比对去重**（skipExisting 在连续调用时不可靠，实测会产生重复条目），`skipExisting` 兜底，偶发超时自动重试 1 次（20s 退避）；**Zotero 未启动自动拉起**（`${zotero_sw}/zotero.exe`，等 120s 冷启动+插件加载，不依赖 09:55 的 DailyPaper-Zotero-Start 任务），拉不起才降级跳过。⑥ **思路入 Zotero**：**所有**新入库的 keep 由 `write_note` 把评估思路（判定/创新点/证据原文/短板/判断理由/全文路径）作为**子笔记**挂在论文条目下（Markdown 自动转 HTML，带 `评估思路`/`daily_watch` 标签）——论文+思路统一在 Zotero 一处；已在库的（exists）不重复写。存量缺笔记用 `D:\StudyLab\literature\scripts\backfill_notes.py` 巡检补写（`scan_missing_notes.py` 只读扫描）。Zotero 自身能抓部分 PDF 附件（实测 chimia.ch 5MB 全文下载成功）。

**全文切块治理**：全文（`全文_` 前缀）75K 字符按默认 1000 字切块会出 88 块，单一全文占索引近半导致检索垄断（实测问"益生菌"最高分竟是 SGLT2 文件）。ingest.py 对全文用 **8000 字大块**（88→10 块），保留摘要与结论，牺牲细粒度换检索池健康；摘要级文件不受影响。最后写日报 `${study}/literature/reports/daily_watch_YYYYMMDD.md`（判定/创新点/证据原文/短板/全文路径/Zotero 同步数）+ `lit ingest` 入库。候选上限 `EVAL_MAX=36`。关键词不写死——雷达改词自动跟上。状态落 `tasks_state/daily_watch_state.json`，`/api/dashboard` 下发「定时巡检」芯片；日志 `${study}/literature/logs/daily_watch_YYYYMMDD.log`。手动验证：`python daily_watch.py --dry-run`（只体检）；`python daily_watch.py`（全流程约 15-25 分钟）。`--focus-chlorella` 可让 Top5 优先小球藻 keep（不足用其他 keep 补足）；`--prefer-english` 可让 Top5 英文文献优先于中文（排序键「英文优先 > 小球藻优先」，中文文献照常评估入库、仅 Top5 展示与全文获取顺序靠后，英文不足用中文补足）；19:00 的 WorkBuddy 自动化固定携带 `--focus-chlorella --recent-days 7 --europepmc --pubscholar --prefer-english` 五个参数，12:00 的 Windows 任务不带任何参数、完全不变。

## 三、文件说明

| 文件 | 作用 |
|---|---|
| `index.html` | 门户页面壳（2027-01-01 v3 起只含结构与语义，样式/脚本外链 `web/app.css` 与 `web/app.js`；静态预览与在线模式共用，按 mtime 缓存） |
| `web/app.css` | 页面样式（含 v3 阶段备注、门禁提示、弹窗、toast、导航高亮、离线提示） |
| `web/app.js` | 页面脚本（阶段表由 `/api/workflow` 下发，含每阶段备注、门禁展示、课题重命名/删除、自定义弹窗与 toast；无内联脚本以配合 CSP） |
| `workflow.py` | **写作流水线单一事实来源**：18 阶段定义、门禁 requires 与进度/缺项计算、备注严格校验与容错归一（纯函数） |
| `config.json` | 唯一的工具登记表（`tools`）+ 技能选型罗盘数据（`compass`）+ 今日概况数据源（`meta.ops`）+ 路径变量默认值（`meta.bases`）；增删工具只改 `tools` |
| `paths.py` | **路径解析层**（2026-12-07 脱敏）：config.json 只存 `${var}` 占位与相对路径，本机位置零硬编码，加载时展开；同名环境变量可覆盖 |
| `workbench.py` | 本地服务 + 白名单启动器 + 只读体检器 + 今日概况只读聚合（`/api/dashboard`） |
| `state.json` | 按课题分桶的 18 阶段进度（10 主线 + 论文 X 光 8 问；`{"current": 课题, "projects": {...}}`，旧格式自动迁移） |
| `start-workbench.bat` | Windows 一键启动入口 |
| `daily_watch.py` | **WorkBuddy 定时任务入口**（2026-12-07 思考型升级）：Windows 任务计划程序每日 12:00 唤起；五步=工作台只读体检（`--check`）→ 近 3 年检索（72 候选）→ `paper_eval.py` 逐篇评估（gemma3:4b）→ **Top5 全文获取**（`paper_fetch.py` 走 EBI EuropePMC）→ 日报 + 入库；状态落 `tasks_state/daily_watch_state.json`，`/api/dashboard` 与门户「定时巡检」芯片只读展示。`--dry-run` 只体检不检索 |
| `${study}/literature/scripts/paper_eval.py` | **逐篇评估器**：gemma3:4b 对候选池逐篇输出结构化 JSON（verdict/novelty/evidence 原文/detractor），防幻觉三原则，供 daily_watch 调用 |
| `${study}/literature/scripts/paper_fetch.py` | **全文获取器**：按 pmcid:/pmid:/doi: 解析 PMCID → EBI fullTextXML（JATS）→ 可读 Markdown。PMC 直链 PDF 被反爬（JS 跳转拦截页），EBI REST 直连可达（HTTP 200）；defusedxml 解析防 XXE；5xx/超时退避重试。输出 `papers/YYYY-MM-DD/<pmcid>_<标题>.md`（用户看）+ `inbox/全文_<pmcid>_<标题>.md`（入库问答） || `文献雷达`（Zotero 分类，键 `6EJMDI2M`） | **每日论文+思路归档处**：daily_watch 的所有 keep 按 DOI/PMID 自动入库（前置去重 + `skipExisting` 兜底），每篇条目下挂「评估思路」子笔记（write_note，含判定/创新点/证据原文/短板/理由/全文路径）。Zotero 未运行时任务自动拉起（不依赖 09:55 的启动任务） |
| 桌面 `科研工作台.lnk` | 真实桌面在 `D:\OneDrive\Desktop`，指向上面 bat；不复制工作台文件 |
| `.git/`（本地仓库） | 2026-12-06 起版本管理；替代散落的 `*.bak-*`，回滚用 `git diff` / `git checkout`。`.gitignore` 忽略 `__pycache__`、`*.bak-*`、`state.json` |

> 注意：本机桌面被 OneDrive 重定向到 `D:\OneDrive\Desktop`。`${USERPROFILE}/Desktop` 也存在但不是你在资源管理器里看到的桌面；早先在那个位置放的 `科研工作台.cmd` 属遗留文件，可忽略。真正可用的是 OneDrive 桌面上的 `.lnk`。

新增工具时，在 `config.json` 的 `tools` 数组追加一项：

```json
{
  "id": "唯一英文 id",
  "name": "显示名",
  "stage": "input / hub / analysis / output / support",
  "kind": "exe / file / folder / python_script",
  "path": "${hermes}\\radar\\daily_radar.py",
  "desc": "一句话说明"
}
```

> 路径写 `${var}\\...` 占位（默认值在 `meta.bases`），**不要直接写 `D:\\...`**——
> 这是为了仓库可以公开而不泄露本机目录结构。`paths.py` 在加载时展开。

`python_script` 可加 `interpreter`（指定独立 venv 的 python.exe）、`args`、`cwd`、`check_port`（启动前查端口，已在运行则跳过）。改完运行 `python workbench.py --check` 确认路径有效；页面卡片会自动更新，不需要手改 HTML。

## 四、明确不做的事

- 不修改 Obsidian 库、Zotero 数据目录、Prism / Origin 配置、D 盘既有导航与绘图工具包。
- 只在真实桌面新建了一个启动入口；不改开机自启、不写注册表、不动系统服务。`.lnk` 由 Windows 系统接口（IShellLinkW + IPersistFile）生成，含完整目标 IDList；已用 `IShellLinkW::GetPath` 验证目标可解析，并模拟双击冷启动实测通过。
- 不复制文献 PDF，不替用户生成或改写任何科研笔记。
- 不安装 GitHub 上的任何模板；GitHub 只作为经验来源（见下）。

## 五、经验来源

本机 `${obsidian}/00_总览/平台工作流说明.md` 已记录 ZotLit、Better BibTeX、Zotero 高亮颜色语义等 github 实践。本次新增参考：

- `Data-Science-Center-UB/Obsidian-for-Researchers`：分层的「练习 → 可直接使用的 vault」结构，对应本工作台「说明页 + 可用入口」双层交付。
- `jdfetterly/ai-trends-vault`：`vault/config + vault/dashboards + scripts` 的「配置单一来源 + 仪表盘 + 自检脚本」范式，对应本工作台的 `config.json` + 门户 + `--check`。
- `alxthor/Obsidian-for-Researchers`：Zettelkasten 与 Zotero 7+ 的连接思路，进一步印证 citekey 作为锚点的必要性。

这些仓库没有被下载或合并进本机，只提炼结构思路。

## 六、固定到任务栏（手动一步）

桌面入口已经是 `.lnk`，可直接固定：

1. 在真实桌面（`D:\OneDrive\Desktop`）右键 `科研工作台` → **固定到任务栏**。
2. 想让图标好看点，可右键 → 属性 → 更改图标，选一个 `.ico`。

我没有代你改任务栏；这一步必须由你在桌面上点，避免误动别的图标。

## 七、已知边界

- 浏览器安全限制：`file://` 页面不能启动 exe，必须走本地服务。
- 启动的是「按需」进程，不做进程存活监控；若程序未出现，请检查它是否已在运行。
- `local-workbench` 服务首次启动会在自己的 `data/` 目录生成 `store.json`（由它自己的代码创建）；本工作台不代写该文件。
- 最近使用记录存在浏览器 localStorage，只在本机；清浏览器数据会清空，不影响工具本身。
- `/api/dashboard` 只做只读统计（`os.stat`、`sqlite3` 只读连接、读尾部解析 digest）；它不证明文献质量或实验真实。
- 端口 8777 被占用时不再开第二个实例，直接提示已运行；要重启就先关掉原控制台窗口（Windows 下 `SO_REUSEADDR` 允许多进程绑同一端口，已加启动前探测规避）。
- 本工作台只做登记与启动，不承担备份职责。磁盘清理、软件卸载、自启禁用等优化动作一律先出方案、经明确授权后再执行。

## 八、2026-12-06 优化（本次）

改了什么（全部可回滚，改动前已 `git commit` 基线）：

第一轮：

1. 新增 `/api/dashboard` 与页面「今日概况」芯片栏：雷达今日/最近一次、记忆库条数、技能索引项数、D 盘剩余（<12% 黄警）；数据源在 `config.json → meta.ops`。
2. 新增工具 `radar-digest`（输入层，`file` 类型），一键看最近一批文献摘要。
3. 健壮性：启动前先探测端口并给出人话提示；`index.html` 按 mtime 缓存（不再每次读盘）；内联 SVG favicon，消除 `/favicon.ico` 的 501。
4. `daily_radar.py` 加 `sys.path` 保护：从其它 cwd / 包装脚本启动时不再 `No module named 'triage'`（12-04 摘要里出现过该错误）。
5. 版本管理：本目录已 `git init`，`.gitignore` 忽略 `__pycache__` / `*.bak-*` / `state.json`。

第二轮（同日，按用户选择）：

6. **进度按课题分桶**：`state.json` 改为 `{"current": 课题, "projects": {课题: {stages, saved_at}}}`；接口支持 `?project=` 与 POST 带 `project`；课题名 1–40 字、禁路径符号、上限 24 个；旧格式首次读取自动迁到「默认」。前端加下拉 + 「新建课题」，清空只影响当前课题。
7. **建议先精读**：`/api/dashboard` 解析最近一批摘要里 triage 写下的「🅐 最强断言 / 🅑 量化证据」，取最多 8 条渲染在芯片下方，点击标题到原文；纯读文本，不调模型。
8. **修 triage 渲染错位**：`daily_radar.py` 原先读 `problem/premise/claim` 旧字段，而 `triage.py` 已改为 `claim_sentence/numbers`，会把三行全渲染成 `-`；现复用 `triage.render_lines`，两处格式由同一函数定义。
9. **arXiv 限流**：请求由 12s×2 次改为 12s×3 次（退避 3s/6s），失败后再额外退避 2–6s；连续 2 次失败仍熔断，不拖垮整体预算。
10. 旧 `*.bak-*` 归入 `_backup/`（不删除）；`${hermes}` 建本地 git 基线，忽略记忆库 / 技能归档 / 雷达产出。
11. 同日 20:20 另有会话向 `config.json` 登记了 `studylab-rag` / `firebridge` / `last30days` 三项（现 43/43 全通过）；本次未改动其内容，提交时一并纳入。**注意：本目录可能被其它 AI 会话同时编辑，改前先看 `git status`。**

待办：

- 桌面两个快捷方式指向同一个 `hermes-agent-cn-desktop.exe`；按你的选择**两个都保留**，不再处理。
- `radar/digest.md` 已按 600KB 轮转到 `digest-prev.md`（脚本自带）；按月归档属可选。
- 12-06 16:28 那批没有 triage 行（当时抽取被跳过），所以「建议先精读」今日为空；下一批有抽取后会自然出现。

## 九、2027-01-01 v3 系统化升级（全栈）

针对「评价 → 改造」发现的六个结构性问题，按最小侵入方式改造；**全部改动保持标准库零依赖、只监听环回地址、旧接口与旧 state.json 完全向后兼容**。

| 问题（改前实测） | 改造 | 验收 |
|---|---|---|
| 18 阶段表硬编码在 index.html，后端只存任意布尔键，门禁无计算 | 新增 `workflow.py`：阶段/门禁 requires 单一事实来源；`GET /api/workflow` 下发；`/api/pipeline` 回 `progress` 与 `gates`（含缺失项）；每阶段 `notes` 可选保存（≤1000 字/条） | `test_workflow.py` 12 项；`test_web_api.py` 流水线/备注/门禁用例 |
| 并发保存丢更新：读-改-写未同锁 | `_STATE_LOCK` 改 RLock，`save_pipeline_state` / `ops_action` 的导入、重置、重命名、删除全程持锁 | `save_pipeline_state` 回归 + 代码评审 |
| `http://localhost:8777` 打开时所有 POST 被 403（Origin 只认 127.0.0.1） | `_host_header_ok` / `_origin_allowed`：Host 与 Origin 都按「环回三写法 + 本服务端口」校验 | `test_origin_localhost_accepted` 等 |
| `/api/ping`、`/api/health` 各约 260ms（串行探 8776 端口等满 0.25s 超时） | 端口探测并行 + 2 秒 TTL 缓存（启动工具后主动清缓存）；`/api/ping` 不再调 health；`/api/health` 默认精简（`?full=1` 取完整版） | `test_ping_is_fast_and_plain`、`test_health_brief_and_full` |
| `/api/ops` 约 47KB（回传 14 次完整遥测与 30 张卡片，页面只用一部分） | 遥测按页面字段白名单瘦身，卡片限 12 张 | 实测载荷对比 |
| 1176 行单文件 index.html 混排 CSS/JS，无可用的 CSP | 拆为 `index.html` 壳 + `web/app.css` + `web/app.js`；静态资源白名单 + ETag/304；HTML 响应加 CSP（`script-src 'self'`）与 nosniff / DENY / no-referrer，Server 头隐藏 Python 版本 | `test_index_links_assets_and_security_headers`、`test_static_*` |
| 原生 alert/confirm/prompt、无离线提示、无导航定位、课题只能新建 | 自定义 `<dialog>` 弹窗 + toast；离线横幅与重试；导航滚动高亮；课题重命名/删除（前自动备份、至少保留一个） | `test_rename_and_delete_project` + 浏览器实跑 |

新增 / 变更文件：`workflow.py`、`web/app.css`、`web/app.js`、`test_workflow.py`、`test_web_api.py`、`workbench.py`、`index.html`、`.github/workflows/check.yml`、`README.md`。测试：既有 334 项 + 新增 27 项 = **361 项全过**（Python 3.14 本机实测，2027-01-01）。

> 取舍：门禁做「软门禁」——后端算清缺哪几项并在页面提示，但不阻止保存旧状态里已勾的门禁，避免把历史数据卡死；若要硬拦截，应在 `save_pipeline_state` 拒绝「未满足前置却勾门禁」的写入并迁移旧状态，属于下一版可选项。

## 十、架构图与遗留事项（2027-01-01 晚收尾）

- **架构图**：`docs/architecture.html`（浏览器打开即可；三个 zone：浏览器壳 / 本机服务 / 状态与数据；橙色=核心服务与白名单启动主流程，蓝色=HTTP API，虚线=异步/后台）。
- **Zotero-MCP「未启动」不再报异常**：`dep_health.py` 先探 Zotero 进程再探 MCP，进程不在运行时记录 `detail: Zotero 未启动（非故障）` 并跳过 60s 的 MCP 调用；工作台今日待办把它降为灰色 info 条「启动后自动恢复」，其余依赖仍报 warn。
- **临时脚本**：`_tmp_audit.py`、`_tmp_probe.py` 移入 `attic/`（已 gitignore，未删除）。
- **HTTP/1.1 长连接**：评估后维持现状——本地并发低、收益有限；若后续静态资源继续增多再升级（需同步处理 413/403 的请求体排空）。
- **daily_watch.py（2258 行）拆分**：确认维持单文件。45 个顶层函数中数据层（dw_extra_sources）、HTTP 层（harvest_http）已拆出；剩余为 CLI 主链路，61 项测试全绿、拆分净收益为负（第 14 条元规则：拐杖不拆），留待真实功能变更时顺势重构。
