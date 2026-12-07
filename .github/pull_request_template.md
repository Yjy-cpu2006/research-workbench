## 改动说明

<!-- 这个 PR 做了什么、为什么 -->

## 测试

- [ ] `python -m unittest test_workbench test_daily_watch test_coverage test_paths test_lit_scripts` 全绿
- [ ] 本机 `python workbench.py --check` 仍 43/43（若改了 config.json 或路径逻辑）
- [ ] 没有把本机绝对路径写回 config.json（CI 的脱敏回归门会拦截）

## 影响面

- [ ] 只读/文档改动，不影响运行时
- [ ] 改了 config.json 结构——`paths.resolve_config` 行为已同步
- [ ] 改了 daily_watch 流水线——已在本地 `--dry-run` 验证
