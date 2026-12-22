---
name: wf-verify-local
description: "在本地隔离环境进行联调和端到端验收，核对真实测试结果并记录脱敏摘要。"
---

# 本地联调与验收流程（`wf-verify-local`）

1. **准备与加载验证剧本**
   - 先用 `./wf task context <ID>` 核对目标、环境、版本与验收要求；已有功能名时直接用 `./wf env show <alias> --topic <feature>` 按需获取该功能的 Verification Skill（不确定功能名先查 `--topic index`），避免读取无关业务文档。
   - 复用套件用 `./wf suite show <name> --version <N> --expand` 一次获取固定版本判据，单项查 `./wf case show <ID> --version <N>`。稳定的单仓断言优先复用业务仓测试与 `wf-test`，缺口交给 `wf-testcases` 或 `wf-create-verification` 补齐。

2. **确认代码级门禁与启动隔离环境**
   - 既有单测与模块集成测试交给 **`wf-test`** 执行；代码编译通过后可按 `./wf env show guide` 声明的并行隔离边界并行启动本地环境。
   - 按 Verification Skill 的 `Launch / Doctor / Seed` 执行 `./wf env start <alias>` 或 `./wf env start cross-repo`（传入目标工作树），核对版本、端口、依赖、登录态与测试数据就绪；若缺少环境封装先说明缺口并确认。

3. **执行真实操作与清理**
   - **本地 Web 页面**：按工具选择优先级（用户指定 → `./wf work rules` → 当前 Agent 已获准的本地浏览器自动化能力）访问本地页面，按剧本 `Drive / Assertions` 完成操作，核查预期副作用、Console Error 与非预期 Network 失败（区分预期 `401`/`409`）。上传类用例先把文件暂存至临时隔离目录；无可用浏览器能力时明确报告阻塞。
   - **跨仓兼容性验证**：跨仓交付至少要有一个固定版本的联合用例覆盖任务全部仓库，单仓用例即使各自通过也不能替代联合验证。实际核对消费方与提供方的兼容性。
   - **API / 桌面特殊场景**：按剧本真实请求接口并核对断言；原生桌面 GUI 或需纯净隔离复现时，按 `./wf work rules` 或 Agent 已获准的桌面/沙盒自动化能力执行。
   - **清理**：按剧本 `Cleanup` 仅清理本次创建的临时数据与本次启动的服务实例（失败或中断也需恢复或明确遗留状态）。

## 本地 UI 图文报告（仅 `.local/reports/`，不入 Git）

- **落盘目录**：涉及 **Web / UI 验收**时，在 `.local/reports/<Work>/<TASK-ID 或 YYYY-MM-DD-slug>/` 生成 `report.md`（同任务含远端验收时用 `report-local.md`）与 `screenshots/01-xxx.png`（已 `.gitignore`，不存原始大日志或密钥，不另建 `cases.md`）。
- **硬要求**：对关键交互节点（入口页、点击/输入态、提交/刷新结果态、异常自愈态）留存真实截图，每条 UI `PASS` 在明细表中挂对应截图相对链接并在下方内嵌 `![说明](screenshots/<序号>-<场景>.png)` 附 1 句核验点，同时写明关联 `TASK-ID` / `VER-*`、Console/Network 异常数与数据清理状态——**禁止仅口头汇报“已点击通过”**。小改动精简为 1 表 + 2～4 张图即可，不凑模板。
- **交付与回收**：汇报时向用户返回 `report.md` 与关键截图的可点击链接；任务交付后由 **`wf-cleanup`** 统一回收，避免本机长期堆积。

## 验收摘要

先用 `./wf task context <ID>` 核对受测环境、各仓提交和 `result.task.candidate`。跨仓任务须等各仓门禁通过，核对组合版本 `build-…`，不能用单仓 SHA 代替。候选缺失或与实测版本不符时暂停登记。核对一致后省略 `--candidate`，沿用任务候选。

用 `./wf verify record --task <ID> --case <CASE>@<V> --env local --config <label> --input -`（或 `--suite <name>@<V>`）记录本次实际执行并核实的覆盖项；`--input -` 仅接受 `samples`（键须匹配所指定用例版本）、枚举 `summary` 与可选 `window`，不用单个样板代表整个 Suite。未执行、环境错版、零断言或仅人工口头说明都不能判通过。验证结束只清理本次创建的资源。入 Git 的 `VER-*.md` 禁止保存原始载荷、截图、日志或真实用户数据。受阻时明确缺口。范围外缺陷用 `./wf issue record` 查重登记，同一任务内修复的缺陷留在任务结论。
