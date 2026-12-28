---
name: wf-verify
description: "端到端功能验收：执行本地隔离联调（local）或远端环境（dev/sat/prod）验收，留存本地 UI 报告并记录脱敏验证摘要。"
---

# 本地与远端环境验收流程（`wf-verify`）

先通过 `./wf context --task <ID>` 核对目标、环境、受测版本与验收要求；复用套件用 `./wf suite show <name> --version <N> --expand` 展开固定版本判据，单项查 `./wf case show <ID> --version <N>`。稳定单仓断言优先交给 `wf-test`，缺口交给 `wf-testcases` 或 `wf-create-verification` 补齐。版本、部署时间或数据不一致时先说明，不硬推验收。

---

## 分支 A：本地隔离环境验收（`local`）

1. **按需加载剧本与并行边界**：已有功能名时用 `./wf env show <alias> --topic <feature>` 读取对应 Verification Skill（不确定先查 `--topic index`）。单测与模块集成测试交由 `wf-test`；编译通过后可按 `./wf env show guide` 声明的隔离边界并行启动本地服务。
2. **启动并核对就绪**：按剧本 `Launch / Doctor / Seed` 执行 `./wf env start <alias>` 或 `./wf env start cross-repo`（传入目标工作树），核对版本、端口、依赖、登录态与测试数据就绪；缺少环境封装时先说明缺口并确认。
3. **执行真实操作与清理**：
   - **本地 Web / API / 桌面**：按工具选择优先级（用户指定 → `./wf work rules` → 已获准自动化能力）执行 `Drive / Assertions`，核查预期副作用、Console Error 与非预期 Network 失败（区分预期 `401`/`409`）；上传类用例先暂存临时隔离目录；缺能力时明确报告阻塞。
   - **清理**：按剧本 `Cleanup` **仅清理本次创建的临时数据与本次启动的服务实例**（失败或中断也须恢复或明确遗留状态），绝不删除已生成的验收证据。

---

## 分支 B：远端环境验收（`dev` / `sat` / `prod`）

1. **执行前确认与环境安全硬红线（禁止合并或跳过）**：
   - **执行前确认**：明确目标 URL、环境与用例范围；**完整远端验收执行前，先向用户展示待测用例清单确认后再动手**。
   - **生产环境（`prod`）**：仅执行只读验收或经用户明确授权的安全操作，**严禁产生脏数据**；生产观察签收须具备有效部署凭据（退出 `observing` 后重入须重新固定凭据，门禁重测失败会阻断签收）。
   - **共享测试环境（`dev` / `sat`）**：若用例需新建/修改测试数据（如临时配置或记录），**先记录测试前基线状态，验收完成后必须彻底清理本次新增数据并与基线逐项比对确认 100% 恢复原状**（回报恢复结果）。
2. **执行远端页面验收与联动排查**：
   - 按工具选择优先级访问目标环境（远端 Web 优先复用已登录态浏览器），执行正向、边界与旧功能冒烟用例，记录 Network 状态码与 Console 报错数；用户要求「保留页面」时结束不关闭；缺工具或登录态时明确报告阻塞。
   - 发现单条异常按需转 `wf-investigate` 结合日志排查；部署后定时/窗口巡检交由 `wf-inspect`。

---

## 共享契约：本地 UI 图文报告与脱敏验收摘要

### 1. 本地 UI 图文报告（仅 `.local/reports/`，不入 Git）
- 涉及 **Web / UI 验收**时，在 `.local/reports/<Work>/<TASK-ID 或 YYYY-MM-DD-slug>/` 生成 `report.md`（同任务含多环境时用 `report-local.md` / `report-<env>.md`）与按序号保存的 `screenshots/01-xxx.png`（不入 Git，不存原始大日志，不另建 `cases.md`）。
- 对关键交互节点留存真实截图，每条 UI `PASS` 在明细表中挂相对链接并在下方内嵌 `![说明](screenshots/<序号>-<场景>.png)` 附 1 句核验点，同时写明目标环境、关联 `TASK-ID` / `VER-*`、Console/Network 异常数与清理/基线恢复状态——**禁止仅口头汇报“已点击通过”**。小改动精简为 1 表 + 2～4 张图即可。
- **`prod` 脱敏红线**：生产截图严禁包含真实用户 PII、密钥、令牌或原始敏感载荷。汇报时提供报告与关键截图链接；目录随任务由 **`wf-cleanup`** 回收。

### 2. 验收摘要（`./wf verify record`）
- 核对受测环境、各仓提交与 `result.task.candidate`（跨仓交付须等各仓门禁通过并核对组合版本 `build-…`，且至少有一个固定版本联合用例覆盖全部仓库，单仓用例各自通过不能替代；生产观察核对已核实部署版本）。核对一致后省略 `--candidate` 沿用任务候选；候选缺失或错版时暂停登记。
- 用 `./wf verify record --task <ID> --case <CASE>@<V> --env <local|dev|sat|prod> --config <label> --input -`（或 `--suite <name>@<V>`）记录实际覆盖项与可核实计数（参数契约以 `--help` 为准，不用单样板代表整套 Suite）。未执行、无分母、零断言或仅口头说明都不能判通过。
- 入 Git 的 `VER-*.md` 严格遵循 `AGENTS.md` 脱敏红线；范围外缺陷经 `./wf issue record` 查重登记，同任务内修复的缺陷留在任务结论。
