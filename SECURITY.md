# 安全策略与分支保护说明

## 依赖漏洞扫描（Dependabot）

本仓库的**核心**（`workbench` / `daily_watch` / `harvest` / `quality_gate`）只用 Python 标准库
（`unittest` / `http.server` / `sqlite3` 等）。另有 2 个第三方依赖，仅被辅助脚本按需 import，
缺失时对应功能降级、不影响主流程与 CI：

| 依赖 | 用途 | 引用位置 |
|---|---|---|
| `Send2Trash` | 删除走系统回收站 | `classify_radar.py`、`apply_classification.py` |
| `playwright` | 依赖体检探针 | `dep_health.py::probe_playwright()` |

版本锁定在 `requirements.txt`，Dependabot 可据此做版本与漏洞扫描。

已启用的措施：
- **GitHub vulnerability alerts**：仓库级漏洞提醒已开启（2026-12-07），
  GitHub 会主动通知已知漏洞与安全公告。
- **CI 测试门禁**：`.github/workflows/check.yml` 在每次推送/PR 上跑 16 个测试模块
  共 326 项单元测试（另有依赖仓库外 StudyLab 的 `test_lit_scripts` 35 项，检出时才跑；
  本机全量 361 项）
  + `ruff` 静态检查（F/E9/B，见 `ruff.toml`）+ `config.json` 合法性检查，回归会直接标红。

> 2026-12-27 更正：本文此前写「纯标准库、无第三方依赖」与「110 项单元测试」，两处均与事实不符
> （当时 `send2trash` / `playwright` 已在用，实际用例 274 项，其中 44 项未纳入 CI）。

## 分支保护

main 分支已启用保护（2026-12-07 仓库转为公开后生效）：

- **Pull Request 评审**：至少 1 个评审，直推 main 被拒绝
- **状态检查**：CI 任务 `test`（单元测试与配置体检）通过才能合并
- **禁 force push / 禁删除分支**

> 历史约束：GitHub 免费账号的**私有仓库**不支持 branch protection（API 403），
> 仓库已于 2026-12-07 转为公开，分支保护随之生效。
> 若转回私有，保护规则会失效——需 Pro 账号才能保留。

## 路径脱敏（2026-12-07）

`config.json` 已不含任何本机绝对路径：所有工具路径用 `${var}` 占位
（`${hermes}/radar/daily_radar.py`），`meta.bases` 的值全部是**相对仓库根
的相对路径**（`../StudyLab`、`../05_Soft/HermesSci`）或 Windows 标准
环境变量（`${LOCALAPPDATA}`、`${USERPROFILE}`、`${SystemRoot}`）——
换机器零配置，公开仓库不泄露任何本机目录结构与盘符。
解析逻辑见 `paths.py`（相对路径相对仓库根展开）。
