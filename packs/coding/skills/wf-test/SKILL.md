---
name: wf-test
description: "测试与推送门禁：按变更范围与任务级别执行定向测试、轻量或完整门禁与静态校验。用于排查测试失败、运行推送前门禁或核验测试结果。"
---

# 代码测试与推送门禁

## 确定范围

- 从 `./wf repo resolve <alias>` 读取仓库别名、默认分支和 `testPhases`。在目标工作树用 `git diff --name-only origin/<defaultBranch>...HEAD` 和 `git status --short` 核对变更。公共依赖或配置改动须覆盖受影响的业务模块。
- 按 `./wf env show guide` 选择模块和测试参数。换项目、换机器或配置不匹配时，在 Home Repo 运行 `./wf doctor --local --strict`。缺少测试封装时说明缺口，确认补建或采用项目原生测试方案，不跳过测试。

## 执行

- **开发期定向测试（快速反馈）**：按 `./wf env show guide` 与功能验证剧本（`./wf env show <alias> --topic index`）定位最小相关测试；批量改完代码/测试先过编译检查（如 `test-compile`）一次清错，再用 `./wf env test <alias> <工作树>` 或业务仓定向命令快速复现与回归。定向测试不能替代最终门禁；需页面或端到端验收时，编译通过后按隔离边界与 `wf-verify` 并行。
- **推送前门禁（按级别分层，避免小改动空等全量集成测）**：`light` 级任务在已声明 `lightTestPhases` 的仓允许 `./wf gate run <alias> <工作树> --unit-only` 快速通过本地门禁；`standard` 级任务（或未配置 `lightTestPhases` 的仓）在审查收敛后运行完整 `./wf gate run <alias> <工作树> [测试参数]`（可与剩余盲审并行）。若任务升级为 `standard`，历史轻量收据自动失效并要求补跑完整门禁。代码与测试范围未变化时可复用有效门禁凭据。
- **失败定位与核验推送**：门禁失败时按返回的脱敏诊断（错误类型、测试类名、文件与行号、断言摘要）回到目标工作树查看测试报告或跑最小定向测试定位根因。查凭据用 `./wf gate check <alias> <工作树>`，获准推送后用 `./wf gate push <alias> <工作树> [--target <prefix>/<feature>]`（跨分支推送仅限 `branchPolicy.quickDeployPrefix` 配置的前缀，如 `debug/<kebab-case>`），禁止绕过门禁。

## 结果

确认退出码和实际通过数。零用例、受阻或执行失败不判通过。获准修复后按 `wf-develop` 的范围和轮次限制在对应工作树修改复测。仅通过 `./wf verify record` 留摘要，范围外问题用 `./wf issue record` 先查重再登记。
