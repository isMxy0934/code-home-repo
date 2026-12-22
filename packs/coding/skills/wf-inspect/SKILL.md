---
name: wf-inspect
description: "执行日常服务日志巡检与发布后巡检：按服务配置与当前 Work 的工具路由只读查询日志，对比历史异常，按授权去重登记问题并留存脱敏观察摘要。用于「日常巡检」「部署后扫一下报错」「核对 24h 观察指标」。"
---

# 服务巡检（`wf-inspect`）

专职日常与发布后巡检；临时查数、单请求排障与根因调查交由 `wf-investigate`。全程只读访问业务系统，不改数据、代码或配置，不触发部署或修复。

## 执行步骤

1. **限定范围与时间窗**
   - 默认仅巡检已有 `./wf env show <alias> --topic logs` 配置的 `active` 仓；巡检 `reference` 或未配置服务须用户点名，缺服务名、环境或筛选条件先确认。
   - 日常巡检默认最近 24 小时，发布后巡检默认最近 30 分钟；用户指定窗口或 Task 观察窗口优先。不得套用其他环境的查询。
   - 核对历史基线时，用 `./wf issue list --repo <alias>` 或 `./wf task context` 对齐既有问题与部署版本；用户要求「只读巡检」时不写任何工作记录。

2. **原样执行查询**
   - 按工具选择优先级（用户指定 → `./wf work rules` → 当前 Agent 已获准的日志查询 MCP/API/浏览器）执行只读查询；缺少可用工具或认证失效时明确报告阻塞，不私自安装工具。
   - 严格传入配置中的完整 Query、`from`、`to`，保留所有关键词与排除项。日志工具支持按模式聚合报错时优先聚合同类异常，必要时按相同条件查明细。
   - 除非用户明确要求，不擅自扩大范围或追加全量扫描。查询受阻、采样截断或数据不完整时明确标出缺口，不判通过、不据此关闭问题。

3. **留存脱敏摘要与差量同步**
   - 仅汇报服务、环境、有效时间窗、覆盖情况、请求分母/异常计数、缺口与可核实结论。禁止复制原始日志、请求载荷、令牌或截图。
   - 按授权保存摘要时：
     - **带定量判据（传 `samples`）**：关联观察任务先核对 `task context` 中的 `candidate` 和部署版本。生产观察签收需要有效的部署凭据。退出 `observing` 后再次进入须重新固定凭据，门禁重测失败会阻断签收。沿用 Task 候选，用 `./wf verify record --task <ID> --case <CASE>@<V> --env <env> --config <label> --input -`（或 `--suite <name>@<V>`；`samples` 的键须严格匹配所指定用例版本，才能计算 `pass`/`fail`）。
     - **纯例行巡检留痕（不绑定用例）**：用 `./wf verify record --observation --env <env> --candidate <实际受测版本> --config <label> --input -`，`--input -` 仅传 `window`（`from`/`to`/`coverage`）与枚举 `summary`（如 `"inspection"` / `"blocked"`），**不传 `samples`**（详细脱敏计数与趋势写入回报或 `./wf issue observe`）。
   - 差量同步台账：先用 `./wf issue list --query` 查重，偶发外部噪音不登记；**零新增或无实质变化时，仅记一条例行 `verify record --observation`，严禁往既有 Issue 反复追加“零新增”心跳或刷新其 `last_seen`**；仅在已有问题真实复现、量级明显变化或触发新熔断时用 `./wf issue observe` 追加观察，不重开已取消或暂缓项；新问题用 `./wf issue record` 登记。关闭问题须有完整证据和明确授权。
