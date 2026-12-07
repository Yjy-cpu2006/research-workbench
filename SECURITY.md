# 安全策略与分支保护说明

## 依赖漏洞扫描（Dependabot）

本仓库是**纯 Python 标准库**项目（`unittest` / `http.server` / `sqlite3` 等），
没有 `requirements.txt` / `pyproject.toml`，因此没有第三方依赖可供 Dependabot 扫描。

已启用的等价措施：
- **GitHub vulnerability alerts**：仓库级漏洞提醒已开启（2026-12-07），
  GitHub 会主动通知已知漏洞与安全公告。
- **CI 测试门禁**：`.github/workflows/check.yml` 在每次推送/PR 上跑
  110 项单元测试 + `config.json` 合法性检查，回归会直接标红。

若后续引入第三方依赖（如 `defusedxml`），添加 `requirements.txt` 后
Dependabot 会自动开始版本与漏洞扫描。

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
