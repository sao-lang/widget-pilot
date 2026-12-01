# 需求覆盖矩阵 · 全量代码审查（sid 1c42587a，2026-12-01）

> 需求列逐条抄用户原话与三项确认回复；决策列四类：采用/否决/进Open/范围外。
> 红队复审在表后：生成模式收口后强制切换找洞模式逐维反问。

| 需求 | 决策 | FR | 验收 |
|---|---|---|---|
| R1 「审查全部代码」 | 采用 A1 全仓 pyright 扫描与分类 | FR-1 | AC-1 实测基线 566 errors/53 文件证据落 .conductor/probes/ |
| R2 「现在很多文件都有pylance报错」 | 采用 A2 访问点窄化与类型精确化 | FR-2 | AC-2 全量 pyright 0 errors（命令+退出码） |
| R3 「同时补充注释」 | 采用 A3 修复处 why 注释+关键模块 docstring | FR-3 | AC-3 dispatcher/brief_store/provider 等模块注释齐备且改动行有 why |
| R4 「按照 @skill:conductor 执行」 | 采用 A4 场景7 full 档执行图编排 | FR-4 | AC-4 plan_validate PASS + next/done 证据链完整 |
| R5 澄清确认：pyright 全量清零含测试文件（566→0） | 采用 A2 | FR-2 | AC-2 |
| R6 澄清确认：修复处+关键模块补注释 | 采用 A3 | FR-3 | AC-3 |
| R7 澄清确认：按流程精确提交 | 采用 A5 精确 git add 本次文件 | FR-5 | AC-5 提交前 status 核对，既存 10 改 1 新增未入暂存区 |
| R8 全量本机门禁证据（pytest/ruff/contracts/purity） | 采用 A6 verify.py 实测 | FR-6 | AC-6 各门禁命令+退出码写进 overview |
| R9 独立子代理复审 Blocker=0 | 采用 A7 review/DISPATCH | FR-7 | AC-7 review_gate rc=0 且报告含 Blocker/Should/Nit |
| R10 保持运行语义、仅类型与注释改动 | 采用 A8 cast/isinstance 仅在已确知形态处收口 | FR-8 | AC-8 pytest 全量绿，未改断言与行为 |
| R11 用户既存未提交改动（ADR-030 相关 10 改 1 新增）保留 | 采用 A5 | FR-5 | AC-5 |
| R12 降低 pyright 规则级别以求绿 | 否决（属掩盖而非修复，违反真实门禁） | — | — |
| R13 前端 tsc/eslint 一并审查 | 范围外（用户原话为 pylance，Python 类型检查器） | — | — |

## 模式切换红队复审（假设规格有漏，逐维找洞）

| 维度 | 反问 | 结论 |
|---|---|---|
| 手段与目标 | 让报错消失是否只能靠修类型？ | R12 已显式否决降规则级别；只做真实窄化/cast |
| 测试代码 cast 是否掩盖真 bug | 把 result 标成 dict[str, Any] 后断言还测得到行为吗？ | cast 只作用于静态类型，运行时值不变；断言原样保留，pytest 全量绿佐证 |
| 生产代码窄化是否改行为 | isinstance 分支跳过会不会把原 AttributeError 变成静默通过？ | 生产代码只在已确知形态处 cast，不新增跳过分支；未知形态保留原访问与错误语义 |
| 全量清零的连带回归 | pyright 清零后 pytest/ruff 是否回退？ | AC-6 全量门禁，回退即返修 |
| 版本漂移 | npx pyright 版本变化导致数字不可复现？ | 证据记录 pyright 版本与固定命令；本次以实测基线为准 |
| 提交越界 | 误把用户未提交改动带进提交？ | AC-5 精确暂存 + 提交前 status/diff --cached 两步核对 |
