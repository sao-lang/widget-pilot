# 全量代码审查：pylance 报错修复与注释补充（2026-12-01）
- sid 1c42587a / 场景7 项目重构 / code / full / 置信 0.9
- 路由卡：plan → brainstorm → impact → tdd → git → review → memory；省掉 ledger（路由卡声明无隐含清单）
- 范围：全仓 pyright 报错实测→分类→修复；关键模块补注释；不触碰工作区既存未提交改动的语义
- 环境降级：preflight 全局工具缺失（venv 内有 ruff/pytest；pyright 走 npx+--pythonpath）→ 见 .details.md
- 详情：.details.md；执行图与门禁证据随流程追加
