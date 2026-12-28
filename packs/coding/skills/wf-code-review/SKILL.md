---
name: wf-code-review
description: "三维度独立盲审（需求正确性、工程正确性与实现经济性 delete/yagni/native/stdlib/shrink）：主从分离，无前序上下文审查 diff、分支或 PR。"
---

# 三维度独立代码审查（`wf-code-review`）

结合「需求正确性」「工程正确性」与「实现经济性（反过度设计）」审查代码改动。主 Agent（发起方）与独立审查子 Agent（执行方）职责严格分离，防止作者盲区与历史结论锚定。

---

## 一、发起方（主 Agent）编排职责

1. **获取待审目标**：运行 `./wf context [--work <Work>] --task <ID> [--tree <路径>]` 读取 `review_target`（含 `binding_id`、`baselines`/`commits`、`required`、`remaining`、`blocked`、`ready`、`incremental_ranges`、`rework_rounds`、`max_rework_rounds`、`rework_limit_reached`；整体交付缺口另以 `check` 为准）。
2. **阶梯式派发隔离盲审（快测早跑、慢门禁收敛后绑定）**：
   - 未定版草稿或返工提交完成编译与快速定向测试、工作树干净后，可直接带 `--tree` 送审；昂贵的全量集成门禁按成本安排在审查收敛后执行，并确保最终门禁严格绑定交付提交 SHA。
   - **禁止返工期盲目双开陪跑**：若需多轮独立审查（`required >= 2`）且首轮触发返工，后续返工版先只派 **1 位**独立审查员复核；等其 `pass`（代码基本冻结）后，再并行补派剩余独立审查员并同步启动全量 `gate run`。
   - 启动彼此隔离、未参与编写的独立只读 subagent，仅传任务 ID、工作树路径（`--tree`）及各仓 `baseline...commit`（若 `review_target` 返回经祖先校验的 `incremental_ranges`，一并作为返工导航传入），**严禁透传开发聊天或前序审查结论**。
3. **由发起方采集会话标识并串行登记**：平台会话 ID（`--reviewer`）由发起方/调度层采集，不要求子 Agent 自报。多路盲审可并行执行，但回收结论后调用 `./wf task advance [--work <Work>] <ID> --rev <REV> [--tree <路径>] --review pass|blocked --reviewer <会话ID> --review-of <binding_id>` **必须由发起方按序串行写回**（每次使用上一条返回的最新 `--rev`，避免并发撞锁 `CONFLICT`），直到 `review_target.ready == true`（切回历史提交时同样以最新 `review_target.binding_id` 重审）。
4. **返工上限熔断与同版误报止损**：
   - 严禁无人值守无限滚轮次：当 `review_target.rework_limit_reached == true`（达到 `guard_config.code_review.max_rework_rounds` 上限）时，**必须立即停下**，向用户汇报剩余分歧与返工成本由用户拍板，禁止自动继续改代码重审。
   - 若确认原版 `blocked` 属于存量行为/过度边缘误报且无需改代码：
     - **人工确认显式豁免（仅 `supervised` 模式）**：经 Owner 明确同意后，使用 `--waive-review <被否决审查者ID> --review-of <binding_id> --decision "<Owner确认理由>"` 显式记为 `waived` 解除阻塞（不冒充独立 `pass`；**未经 Owner 同意严禁调用；`closed-loop` 自治模式引擎硬禁止**）；
     - **独立仲裁复核**：需第三方再核验（或 `closed-loop` 模式）时，由**新的独立审查者**配合 `--review pass --reviewer <新会话ID> --review-of <binding_id> --resolve-review <被复核审查者ID> --decision "<理由>"` 显式复核放行。

---

## 二、独立盲审子 Agent 执行职责

1. **严格只读且严禁破盲**：
   - 仅运行 `./wf context [--work <Work>] --task <ID> --view review [--tree <路径>]` 获取盲审上下文；读关联方案时务必携带 `read_hint` 中的 `--view review`（如 `./wf plan show [--work <Work>] <ID> --version <N> --view review`）。
   - **严禁回退调用无 `--view review` 的 `wf context`、`task show` 或 `task check`**。若返回 `review_target_status != "ready"`，直接向发起方索取 `--tree` 或精确 `baseline...commit`，不要自行翻找历史结论。
   - **严禁静默修改代码或写入任务记录**：结论交回发起方处理。
2. **拉取改动并善用增量导航**：
   - 若 `review_target` 返回经祖先校验的 `incremental_ranges`（返工轮），可将其作为优先定位导航，同时结合 `baseline...commit` 按需检查受影响调用链、契约与未解决阻塞项；若无 `incremental_ranges`（首轮或分支已 rebase 分叉），按完整 `baseline...commit` 审查。
   - 交付任务（`--tree` 门禁）按固定已提交范围审查（`--tree` 要求工作树干净）；用户直接要求审外部未提交工作树时，同时覆盖已暂存、未暂存与未跟踪源码（严禁读取 `.env*` 或密钥文件）。
   - **主仓直读已提交 diff**：对于已提交范围 `baseline...commit`，除首次 `wf context --view review --tree` 获取 `binding_id` 外，拉取 `git diff`、`git show` 与 `git grep` 优先在主仓内以 `GIT_CONFIG_GLOBAL=/dev/null` 执行（主仓与工作树共享 `.git` 对象库），避免反复跨目录访问沙盒外 worktree 触发权限重试。
   - **禁止重复跑全量测试/门禁**：`gate run` 由发起方按节奏统一调度并强绑定精确提交、基线与用例数；盲审员禁止手动重跑全量测试套件或 `check.sh` 陪跑，仅可按需执行极轻只读核查（如 `git grep`、配置或导出 `--dry-run`）。
   - 顺藤摸瓜检查 callers、callees、对应测试，必要时只读核对下游参考仓（`reference`）契约与方案是否一致。
3. **三维度清单**：
   - **维度 A · 需求正确性**：是否完整满足验收条件，是否遗漏关键分支，是否改坏既有行为；当任务 `acceptance` 含效果/性能指标时，同步核验验收夹具与测试未被作者放水。
   - **维度 B · 工程正确性（标严重度：`blocker` / `major` / `minor`）**：逻辑/空值/边界/状态流转/异常吞没；并发、幂等、权限与敏感信息；慢查询/N+1/不安全迁移；高危分支漏测、契约一致与规则合规；复杂重构加查职责划分与依赖方向。高风险 `standard` 审查优先通过只读核查或无副作用验证求证安全前提，未实证的怀疑显式标为待证假设。
   - **维度 C · 实现经济性与反过度防御（双向审计，标裁剪标签）**：`[over-defense]` 超出真实威胁边界的冗余防御代码/内部重复校验/过度 Mock 测试、`[delete]` 死代码/多余兜底、`[yagni]` 过度抽象、`[native]` 重造框架/引擎能力、`[stdlib]` 手写标准库、`[shrink]` 绕弯冗长写法（克制红线：不牺牲真实入口校验、幂等、可观测性与可读性；主动指出可砍掉的过度防御与找出真 Bug 同等重要）。

---

## 三、盲审回报格式（与 CLI 严格对齐）

先给紧凑结构化头（发起方直接映射 `--review` 与 `--review-of`），再按严重度列具体发现；无问题维度写一行「无阻塞/无明显冗余」即可：

```json
{
  "review_of": "<binding_id 或 ad-hoc>",
  "reviewed_range": {"<alias>": "<baseline>...<commit>"},
  "verdict": "pass | blocked",
  "findings": [
    {"severity": "blocker | major | minor | economy", "tag": "over-defense|delete|yagni|native|stdlib|shrink(可选)", "location": "<file:line>", "issue": "...", "suggestion": "..."}
  ]
}
```

- **结论映射与 `blocked` 准入红线**：
  - **仅以下 4 类「本次 diff 新引入或扩大」的真实可触发问题允许判 `blocked`**：① 核心需求错漏或关键逻辑错误；② 真实输入可触发的崩溃、状态锁死、并发竞态或数据损坏；③ 权限、安全、公开契约或不可逆迁移破坏；④ 高危核心分支完全漏测。
  - **禁止判 `blocked` 亦不得标 `major`（一律标 `minor` 或 `economy` 并给 `pass`）**：① 与本次改动无关且不影响本次验收的 `origin/<defaultBranch>` 既有存量行为（若存量缺陷直接破坏本次验收或核心正确性，仍须显式上报）；② 未经威胁评估证实即要求堆砌的低 ROI 假设性防线（如无公网滥用依据即自建加密/轮换，或假设用户主动在搜索框输入敏感 JSON）；③ 假想上游服务或底层引擎违背自身协议返回的畸形响应；④ 仅人工改库、理论浮点微差或极端微窗口才可能触发的边角；⑤ 文案细节、防御性口径微调与代码洁癖。
