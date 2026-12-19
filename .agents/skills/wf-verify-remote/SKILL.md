---
name: wf-verify-remote
description: "核实 dev、sat 或 prod 部署后的真实表现，执行获准的远程验收并记录脱敏摘要。"
---

# 远程环境验收流程（`wf-verify-remote`）

先通过 `./wf task context <ID>` 核对目标、环境、实际部署版本和验收要求；复用套件用 `./wf suite show <name> --version <N> --expand` 一次展开固定版本，单项查 `./wf case show <ID> --version <N>`。缺口交给 `wf-testcases` 补齐。版本、部署时间或数据不一致先说明。

1. **加载测试用例、用户确认与安全边界**
   - 明确目标 URL、环境和用例范围。**完整远端验收执行前，先向用户展示待测用例清单确认后再动手**。
   - **环境安全与基线纪律**：
     - 生产环境（`prod`）：仅执行只读验收或经用户明确授权的安全操作，严禁产生脏数据。
     - 共享测试环境（`dev` / `sat`）：若用例需新建/修改测试数据（如临时配置或测试记录），**先记录测试前基线状态，验收完成后必须彻底清理本次新增数据并与基线逐项比对确认 100% 恢复原状**（回报恢复结果）。

2. **执行远程页面验收**
   - **远程 Web 页面（优先按 `./wf work rules` 选浏览器，默认 `ego-browser`）**：复用用户已登录态访问目标环境，执行正向、边界与旧功能冒烟用例，记录 Network 状态码与 Console 报错数；若用户要求「保留页面」则在结束时保留目标页不关闭。
   - **其他特殊场景**：仅在原生桌面/模拟器 GUI、`ego-browser` 不可用降级或按需录像时用 `cua-driver`；仅需脱离本机登录态隔离复现时用 `cua-sandboxes`。

3. **联动日志核对（按需）**
   - 验收完成后按需调用 `wf-investigate` 按环境、时间和请求 ID 排查单条异常；需要部署后定时/窗口巡检交由 `wf-inspect` 执行，仅回报脱敏结论。

## 本地 UI 图文报告（仅 `.local/reports/`，不入 Git）

- 涉及远程 **Web / UI 验收**时，在 `.local/reports/<Work>/<TASK-ID 或 YYYY-MM-DD-slug>/` 落盘 `report-<env>.md` 与按序号保存的 `screenshots/01-xxx.png`（不入 Git，不存原始大日志，不另建 `cases.md`），写明目标环境、关联 `TASK-ID` / `VER-*`、逐条 UI 断言与内嵌截图、Console/Network 计数及基线数据恢复确认，并向用户返回可点击链接；**禁止仅口头汇报“已点击通过”**。
- **脱敏红线**：`prod` 截图严禁包含真实用户 PII、密钥、令牌或原始敏感载荷；目录交由 **`wf-cleanup`** 随任务回收。

## 验收摘要

先用 `./wf task context <ID>` 核对受测环境、各仓提交和 `result.task.candidate`。跨仓任务须等各仓门禁通过，核对组合版本 `build-…`，不能用单仓 SHA 代替。生产观察使用已核实的部署版本。候选缺失或与实测版本不符时暂停登记。核对一致后省略 `--candidate`，沿用任务候选。生产观察签收需要有效的部署凭据。退出 `observing` 后再次进入须重新固定凭据，门禁重测失败会阻断签收。跨仓交付至少要有一个固定版本的联合用例覆盖任务全部仓库，单仓用例即使各自通过也不能替代联合验证。

用 `./wf verify record --task <ID> --case <CASE>@<V> --env <env> --config <label> --input -`（或 `--suite <name>@<V>`）记录可核实的汇总计数与窗口；`--input -` 仅接受 `samples`（键须匹配所指定用例版本）、枚举 `summary` 与可选 `window`。没有分母、未执行、仅人工说明都不能自动通过。入 Git 的 `VER-*.md` 禁止保存原始载荷、截图、日志或真实用户数据。受阻时明确缺口。范围外缺陷用 `./wf issue record` 查重登记，同一任务内修复的缺陷留在任务结论。
