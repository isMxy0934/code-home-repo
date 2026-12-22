---
name: wf-code-review
description: "三维度独立盲审（需求正确性、工程正确性与实现经济性 delete/yagni/native/stdlib/shrink）：主从分离，无前序上下文审查 diff、分支或 PR。"
---

# 三维度独立代码审查（`wf-code-review`）

结合「需求正确性」「工程正确性」与「实现经济性（反过度设计）」审查代码改动。主 Agent（发起方）与独立审查子 Agent（执行方）职责严格分离，防止作者盲区与历史结论锚定。

---

## 一、发起方（主 Agent）编排职责

1. **获取待审目标**：运行 `./wf context [--work <Work>] --task <ID> [--tree <路径>]` 读取 `review_target`（含 `binding_id`、`baselines`/`commits`、`required`、`remaining`、`blocked`、`ready`；整体交付缺口另以 `check` 为准）。
2. **派发隔离盲审**：按 `review_target.remaining` 启动**彼此隔离、未参与编写的独立只读 subagent**（两轮可使用同一模型，跨仓每轮覆盖整组仓库）。仅传任务 ID、工作树路径（`--tree`）及各仓 `baseline...commit`，**严禁透传开发聊天或前序审查结论**。
3. **由发起方采集会话标识并登记**：平台会话 ID（`--reviewer`）由发起方/调度层采集，不要求子 Agent 自报。每轮回收结构化结论后，通过 `./wf task advance [--work <Work>] <ID> --rev <REV> [--tree <路径>] --review pass|blocked --reviewer <会话ID> --review-of <binding_id>` 登记，直到 `review_target.ready == true`（切回历史提交时同样以最新 `review_target.binding_id` 重审）。
4. **同版误报复核**：确认原版存在误报阻塞且无需改代码时，由**新的独立审查者**配合 `--review pass --reviewer <新会话ID> --review-of <binding_id> --resolve-review <被复核审查者ID|legacy-blocked> --decision "<理由>"` 显式复核；无法提供独立会话时如实报告阻塞，禁止编造 ID 或自审。

---

## 二、独立盲审子 Agent 执行职责

1. **严格只读且严禁破盲**：
   - 仅运行 `./wf context [--work <Work>] --task <ID> --view review [--tree <路径>]` 获取盲审上下文；读关联方案时务必携带 `read_hint` 中的 `--view review`（如 `./wf plan show [--work <Work>] <ID> --version <N> --view review`）。
   - **严禁回退调用无 `--view review` 的 `wf context`、`task show` 或 `task check`**。若返回 `review_target_status != "ready"`，直接向发起方索取 `--tree` 或精确 `baseline...commit`，不要自行翻找历史结论。
   - **严禁静默修改代码或写入任务记录**：结论交回发起方处理。
2. **拉取完整改动并追上下游上下文**：
   - 交付任务（`--tree` 门禁）按固定已提交范围 `baseline...commit` 审查（`--tree` 要求工作树干净）；用户直接要求审外部未提交工作树时，同时覆盖已暂存、未暂存与未跟踪源码（严禁读取 `.env*` 或密钥文件）。
   - 顺藤摸瓜检查 callers、callees、对应测试，必要时只读核对下游参考仓（`reference`）契约与方案是否一致。
3. **三维度清单**：
   - **维度 A · 需求正确性**：是否完整满足验收条件，是否遗漏关键分支，是否改坏既有行为。
   - **维度 B · 工程正确性（标严重度：`blocker` / `major` / `minor`）**：逻辑/空值/边界/状态流转/异常吞没；并发、幂等、权限与敏感信息；慢查询/N+1/不安全迁移；高危分支漏测、契约一致与规则合规；复杂重构加查职责划分与依赖方向。
   - **维度 C · 实现经济性（标裁剪标签）**：`[delete]` 死代码/多余兜底、`[yagni]` 过度抽象、`[native]` 重造框架/引擎能力、`[stdlib]` 手写标准库、`[shrink]` 绕弯冗长写法（克制红线：不牺牲错误校验、幂等、可观测性与可读性）。

---

## 三、盲审回报格式（与 CLI 严格对齐）

先给紧凑结构化头（发起方直接映射 `--review` 与 `--review-of`），再按严重度列具体发现；无问题维度写一行「无阻塞/无明显冗余」即可：

```json
{
  "review_of": "<binding_id 或 ad-hoc>",
  "reviewed_range": {"<alias>": "<baseline>...<commit>"},
  "verdict": "pass | blocked",
  "findings": [
    {"severity": "blocker | major | minor | economy", "tag": "delete|yagni|native|stdlib|shrink(可选)", "location": "<file:line>", "issue": "...", "suggestion": "..."}
  ]
}
```

- **结论映射**：存在任一 `blocker`（或必须先修方可合并的问题）→ `verdict: "blocked"`；无阻塞（即使含非阻塞改进建议，仍放进 `findings`）→ `verdict: "pass"`。
