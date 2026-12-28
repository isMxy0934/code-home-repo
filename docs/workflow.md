# Home Repo 工作流验收与 CLI 契约指南

> 本文为 Home Repo 工作流验收与 CLI 契约主文档，支持按 Work 隔离 `work/<Work>/config/{work.json,repos.json,rules.md}`、多 Work 故障隔离、`./wf init` / `./wf demo` 上手引导、`./wf work show/rules`、审测并发解耦、独立部署凭据核验及功能验证剧本。

这一版用于本地多 Agent 试验。只需 Python 3.10+、SQLite JSON 函数和 macOS 或 Linux。FTS5 trigram 不可用时回退到子串查询。所有命令均从 Home Repo 根目录执行。

### 核心概念（4 词）
- **Home Repo**：本地工程中枢，承载通用规则、Skills 与 `./wf` CLI。
- **Work（工作空间）**：位于 `work/<name>/`，按公司、产品域或副业隔离的独立空间；**一个 Work 下统一管理多个协同开发的代码仓库**，共享规则、环境脚本与跨仓任务记录。
- **Repo（代码仓）**：归属于某个 Work 下的具体 Git 仓库（如 `backend`、`admin`、`web`），区分 `active`（主力开发）与 `reference`（只读参考）。
- **Task（任务）**：在 Work 内追踪的单仓或跨仓研发交付单元。

## 先看现状

```sh
# 1. 查看帮助与无残留快速体验（临时沙盒运行，不改动 work/）
./wf --help
./wf demo
./wf doctor

# 2. 落地持久化示例空间后，可连续体验全部查询与日常命令
./wf demo --setup
./wf work list
./wf --work demo repo list
./wf --work demo doctor --strict
./wf --work demo dashboard
./wf --work demo suite list
./wf --work demo search --query 缓存超时
```

`dashboard` 分类展示当前事项，想法单列。`doctor` 返回 Work、仓库、索引能力与关联完整性。`./wf doctor --strict` 还会检查脚本和项目配置，增加 `--local` 可检查本机仓库。

历史迁入记录只保留摘要，`source=historical` 且 `status=unknown`，不得计入新交付。未切换线上自动化，启用前须停旧写入方并核对范围。

## 交付分级

| 类型 | 完成要求 |
|---|---|
| `delivery` · `light` | 每个仓库的当前版本通过 Gate，代码审查通过。默认无需 Plan、Case 或人工签收。主动绑定验收用例后仍须逐项验证并签收 |
| `delivery` · `standard` | 在轻量要求上增加明确验收条件、固定版本用例、Verify 和独立签收；高风险因素（数据迁移、鉴权、关键交易、破坏性协议、多阶段发布等）须补充已确认方案，仅 `cross_repo` 不强制方案。套件始终可选 |
| `review`、`investigation` | 有结论且无阻塞。等级不强加开发交付材料 |
| `replay` | 按固定版本用例执行回测，校验候选和批次一致性 |

单仓小改动示例。新建前先查重，若已有任务直接使用它的编号。以下 `TREE` 为完成改动、提交且审查过的工作树。

```sh
./wf task create --repo admin --title '调整搜索页空状态文案' --branch search-empty
# 将返回的 ID 赋给 TASK_ID。已存在工作树可跳过 add。
./wf worktree add admin search-empty --task "$TASK_ID"
# 先获取待审目标 binding_id 与所需轮数，由独立只读会话完成审查后登记
./wf context --task "$TASK_ID" --tree "$TREE"
./wf gate run admin "$TREE" --task "$TASK_ID" --review pass --reviewer "$REVIEW_SESSION_ID" --review-of "$BINDING_ID"
./wf task check "$TASK_ID"
# REV 取最新的 Task 修订号，门禁成功也会更新修订号
./wf task complete "$TASK_ID" --rev "$REV"
```

- `--task`、`WF_TASK`、唯一匹配的仓库和分支依次用于定位任务。歧义或未匹配时明确指定编号。预览不调用 Git，门禁预览需给出任务编号。`task complete --dry-run` 仅核对保存的凭据，实际完成会再次检查工作树。
- `gate run` 比较本机 `origin/<默认分支>` 与受测提交的变更路径。跨仓、生产观察、数据库迁移、公开协议、鉴权等风险会升级为 `standard`。工作区可在 `config/work.json` 的 `risk_paths` 按仓库和风险名追加相对路径匹配规则。业务语义、性能和发布风险需主动声明，例如 `task advance "$TASK_ID" --rev "$REV" --risk reliability`。命中风险后不可降级。仅人为指定且无风险的标准任务可用 `--level light --reason` 降级。
- 跨仓交付至少要有一个固定版本的联合用例覆盖任务全部仓库，单仓用例即使各自通过也不能替代联合验证。缺少此用例时，`task check` 会返回 `missing_cross_repo_case`。
- 每个仓库都要通过 Gate。成功自动写入当前提交的 Verify 摘要，跨仓候选由各仓提交组合确定。门禁、候选或风险规则过期时按 `task check` 返回的缺项处理。代码审查与门禁解耦且轮数可按 Work 加强配置（`task_types.delivery.guard_config.code_review.rounds`，Work 级只能提高不能低于 Pack 保底）：先用 `./wf context --task "$TASK_ID" [--tree <路径>]` 获取规范待审目标 `review_target`（含 `binding_id`、所需轮数 `required` 及该目标版本的当前进度 `passed`/`remaining`/`blocked`/`ready`；整体交付缺口另以 `check` 为准），再通过 `task advance --review pass|blocked --reviewer <独立会话ID> --review-of <binding_id> [--tree <路径>]` 逐轮登记（亦可在最后一仓 `gate run` 或 `task complete` 时补录最后一轮，必须携带 `--reviewer` 与 `--review-of`）；同版误报阻塞仅能由新的独立审查者用 `--resolve-review <审查者ID> --decision "<理由>"` 显式复核。同版本同范围重跑门禁保留有效审查，换提交、基线、风险等级或范围须重审。审查结论不代替标准任务的人工签收。
- 生产观察签收需要有效的部署凭据。完成各仓门禁和审查后，使用 `--env prod` 和 `--stage observing`，绑定带 `hours` 的时间窗用例。在 `task advance` 中同时提供 `--deployed-at` 和 `--deploy-source`。实际部署版本与受测候选不同，还要传 `--deploy-version` 并用 `--deploy-note` 说明两者的映射依据。
- 固定部署凭据后可跨机签收，无需原开发工作树。退出 `observing` 后再次进入须重新固定凭据。已有门禁的仓库再次执行测试时，开始重测和写回结果均会更新 Task 修订号。中断或失败时需重新跑通该仓门禁。代码审查被标为 `blocked`、门禁重测失败或换版都会阻断签收，需要重新核验。`gate run` 本身不能证明已部署。

## 扩充任务和复用验收

```sh
./wf task create --repo backend --repo admin --title '搜索回归' --suite smoke-suite@1
./wf task link "$TASK_ID" --suite smoke-suite@1 --rev "$REV"
./wf task advance "$TASK_ID" --add-repo admin --rev "$REV"
./wf issue update "$ISSUE_ID" --priority P1 --reason '生产超时范围扩大' --rev "$ISSUE_REV"
```

以上命令是独立示例。更新前先取目标记录的当前修订号。

- `task create/link --suite` 展开指定套件的固定版本用例并去重，保留套件来源。`task link` 追加范围，`task advance --case/--suite` 指定完整的新范围。套件升级不会改变已有 Task。停用或超出任务仓库范围的用例不能新增。
- 同一候选、环境、验收标准下，追加用例只补验新增项，换版只补验变更项。任务升级、关联用例、重复提交相同验收文字都不会清除阻塞。单项通过不能解除无用例的整体阻塞。更正误记通过同一范围的 `verify record --supersedes`，候选、环境和观察窗口不能混用。离线回测必须用同一次运行覆盖全部用例。
- `acceptance_rev` 对应候选、环境及实质验收标准，变更后重新验收。`scope_rev` 用于识别签收范围变化，旧的人工签收不能继续使用。调整 PR 或备注不影响测试证据。
- `--add-repo` 只追加当前 Work 已登记的仓库。交付任务仅能加入主力仓。跨仓自动升级，原仓的有效门禁保留，组合候选和代码审查需重新核对。重复追加不会增加修订号。
- 同仓同指纹的活跃或暂缓问题继续去重。已解决问题复发时，`issue record` 新建独立编号并以 `recurrence_of` 关联前次记录，须由新关联的交付任务验收。已取消问题默认保留原决定，返回 `requires_reason=true`，明确需要再次登记时传 `--reason`。`issue update` 仅调整未关闭问题的优先级，变更原因和时间保存在 `priority_history`。对于历史迁移、外部 PR 或运维配置修复且无未关闭/本机交付任务的问题，`issue decide --status resolved` 可在人工确认后同时提供 `--external-fix <依据>` 与有效的 `prod` 观测/验证摘要 `--verify VER-*` 结案并保留审计溯源。

## Work 如何选择

`--work` 优先，其后用指定任务、`WF_TASK`、`WF_WORK`、目标仓库或当前目录推断。没有唯一匹配时返回候选，绝不自动选取第一个。指定任务与显式 Work 不一致时拒绝。每个进程可以有独立的环境，不使用全局当前 Work。跨机器接手只能看到已同步的数据。

```sh
# 一键初始化新的工作空间（Work，按公司/业务域命名）并挂载多个协同仓库
./wf init acme --repo-path backend=/path/to/api --repo-path web=/path/to/web --dry-run
./wf work create lab --dry-run
./wf --work demo work show
./wf --work demo repo resolve backend
./wf task resolve --repo backend --branch feat-example
./wf task resolve --issue ISS-0123456789ab
./wf task resolve --pr 101 --repo backend
./wf task resolve --commit 1111111111
```

如果尚未建立对应 Task，解析返回 `NOT_FOUND`，历史资料仍可用 `issue show` 查看。正式交接传递 Work 名和 Task ID 即可，不依赖调度器。经授权后先配置 `work/<Work>/config/repos.json`（及可选 `rules.md`），再用 `work create` 建空间、`repo register <alias> --rev <Work修订号>` 关联该 Work 清单内的仓库，`work archive` 和 `work restore` 保留历史。仓库清单继续由维护者评审，CLI 不能添加远程地址、修改仓库权限或执行自定义脚本。

## 离线复现实例

可先运行 `./wf demo` 在临时沙盒中无副作用体验整套闭环；若希望亲手逐条运行命令，请确保已执行过 `./wf demo --setup`（如上文「先看现状」中已执行过，可直接跳过该行复用 `work/demo/`）。`work/demo/` 内置合成数据集 `synthetic-scope`（基线 30/1000，候选一 20/1000，候选二 5/1000），检验判定器与交接流程，不访问真实服务，也不代表生产环境的表现。

```sh
set -eu
# 若尚未初始化 work/demo，先取消下一行注释执行一次：
# ./wf demo --setup
export WF_WORK=demo
id_of() { python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["id"])'; }

case_id=$(./wf case create --repo backend --tag scope --title 'Scope 超时比例' --input - <<'JSON' | id_of
{"body":"按同一快照统计 Scope 查询总量和超时次数。","rules":{"metric":"scope_timeout","snapshot":"sample-v1","min_samples":100,"max_rate":0.02}}
JSON
)
./wf case validate "$case_id"
./wf case publish "$case_id" --rev 1
./wf case suite scope-demo --case "$case_id@1"

task_id=$(./wf task create --repo backend --type replay --title 'Scope 离线回测' \
  --candidate first --link "$case_id@1" --acceptance '超时率严格低于 2%' | id_of)

run_scope() {
  ./wf verify run --task "$task_id" --baseline base --dataset synthetic-scope \
    --config synthetic-v1 --suite scope-demo@1 "$@"
}
run_scope --dry-run
first_result=$(run_scope) || test "$?" -eq 4
first_id=$(printf '%s\n' "$first_result" | id_of)
./wf task advance "$task_id" --candidate second --rev 1
second_id=$(run_scope | id_of)
./wf verify compare "$first_id" "$second_id"
./wf context --task "$task_id"
./wf task check "$task_id"
./wf task complete "$task_id" --rev 2
```

首次正好 2%，应返回退出码 4，仍会保存摘要。第二次 0.5%，变化量为 −0.015，即下降 1.5 个百分点。`short` 样本不足，应为 `unknown`。完整的回归测试每次都使用新的隔离目录，可反复运行。

## 常用动作与边界

| 操作 | 入口和约束 |
|---|---|
| 提问和巡检 | 只读查询不需要任务。独立巡检用 `verify record --observation`，显式指定环境与受测版本 |
| 记录问题 | `issue record --repo … --title … --fingerprint …` 在相同仓库范围去重。`observe` 追加观察，不重开取消、暂缓或已解决事项 |
| 方案 | `plan create --input -` 读取含 `body` 的 JSON。`revise --section` 替换二级标题下的内容，`confirm` 冻结版本，`show --version` 可读历史 |
| 任务 | `task create` 至少指定一个仓库和标题。轻量交付可使用默认验收要求，标准交付可在验收前补充 `--acceptance`。`advance` 更新阶段、决定、阻塞和候选。`link` 追加关联。`advance --case` 替换整套验收用例 |
| 用例 | `case create --input -` 接受 `body` 和 `rules`。比例检查中 `max_rate` 为严格上界，`max_errors` 为允许的最大失败数，可为 0，两者二选一。`hours` 默认 0，非零要求完整的发布后时间窗 |
| 套件 | `case suite <短名> --case <ID>@<版本>` 支持重复参数。修订套件需要 `--rev`，使用时固定 `短名@版本` |
| 搜索 | `search --query` 跨对象查询，`list` 支持状态、仓库、分页。`case recommend --task … --tag …` 依据仓库和标签筛选 |
| 更正 | `verify record --supersedes <ID>` 生成替代记录，不能覆盖历史。仅限同一任务、验收修订、环境、版本、观察时间窗和用例范围。再次更正请引用最新一条，旧记录可查，验收只看有效记录 |
| 自检 | `./scripts/check.sh` 运行项目静态检查和所有回归。只测 CLI 用 `python3 -B -m unittest discover -s tests -p 'test_workflow_*.py'` |

### 功能验收与回归

每条功能用例对应一项可独立判定的检查。`case create --input -` 可使用以下输入。更新标题、步骤或规则时用 `case revise --rev … --input -`，重新发布后再更新套件固定的版本。

```json
{"body":"打开商品详情，检查商品名称与列表一致。","rules":{"runner":"checklist-v1"}}
```

先用 `./wf context --task <ID>` 核对受测环境、各仓提交和 `result.task.candidate`。跨仓任务须等各仓门禁通过，核对组合版本 `build-…`，不能用单仓 SHA 代替。生产观察使用已核实的部署版本。候选缺失或与实测版本不符时暂停登记。核对一致后省略 `--candidate`，沿用任务候选。

使用 `./wf verify record --task "$TASK_ID" --case CASE-0123456789ab@2 --config "$CONFIG" --input -` 记录结果。替换为实际用例编号、版本和配置标识。

```json
{"samples":{"CASE-0123456789ab@2":{"status":"pass"}}}
```

| 单项状态 | 摘要判定 |
| --- | --- |
| `pass` | 通过。交付验收仍需独立确认 |
| `fail` | 未通过 |
| `blocked` | 执行失败 |
| `not_run` 或缺项 | 无法判定 |

功能检查可以和比例检查放进同一套件。`verify compare` 在 `checks` 中对比单项状态，在 `rates` 中对比比例。离线数据集的每个版本使用 `CASE-ID@版本` 标识功能项，比例项用 `metric` 标识。离线回测只核对预先提供的结果，不能代替实际浏览器操作。

可用 `./wf suite show <suite-name> --version <N> --expand` 展开指定固定版本套件的全部用例步骤与判据，用 `./wf issue history <ISSUE-ID>` 查看问题历史观测。

### 环境与失败诊断

单仓命令使用 `./wf env start <alias> --tree <工作树>`，跨仓使用 `./wf env start cross-repo --tree <alias>=<路径> --tree <另一个别名>=<路径>`。跨仓成员来自 Work 配置的 `env.cross-repo.members`。单仓脚本默认接收 `--tree`，可在 `env.<alias>.treeArg` 指定项目已有的参数名。成功启动后，`result.endpoints` 提供已配置的本机入口和端口。

执行工具报错时，先检查 `error.code`，再检查 `error.details.reason`。例如 `WORKTREE_PROTECTED`、`PORT_IN_USE`、`COMPILE_FAILED` 或 `TEST_FAILED`。仅提取可识别的文件名、行列号、端口和测试标识，未知输出返回 `TOOL_FAILED`。CLI 不保存子进程原始输出。`doctor --local` 的外部检查不持有工作记录锁。

### 生产观察和人工判断

`verify record` 仅记录经过筛选的摘要。示例输入中的 ID 用真实已发布版本替换。时间须带时区。执行失败用 `failed: true`，覆盖未知不能设置为完整。

```json
{
  "summary": "observation",
  "samples": {
    "CASE-0123456789ab@1": {
      "snapshot": "sample-v1",
      "total": 1000,
      "errors": 5,
      "coverage": true,
      "deployed": "2026-01-01T00:00:00Z",
      "from": "2026-01-01T00:00:00Z",
      "to": "2026-01-02T00:00:00Z"
    }
  }
}
```

无可计算用例时，`summary` 只能是 `smoke`、`inspection`、`review`、`observation`、`blocked`。可选 `window` 只收 `from`、`to`、`coverage`。分类说明不算通过，不要把日志或敏感值塞进版本、配置或文本字段。两个 Provider 使用两条独立用例，避免总量掩盖单个 Provider 的异常。

`review` 和 `investigation` 任务需要结论且无阻塞。`replay` 仅使用本地或测试环境的已审查聚合样本。`delivery` 不能用演示数据自动完成。若计数满足、尚需人工确认，`task check` 返回 `review_digest`。维护者独立核实实际部署、版本和所有判据并明确批准后，通过受管命令 `./wf task signoff <ID> --rev <REV> --digest <review_digest>` 完成签收（亦兼容受评审 Work 下 `config/reviews/<任务编号>.json` 的 `{"digest":"核验后的值"}`）。更正证据、切换候选或修订验收标准会使旧确认失效。没有真实证据时应保持未完成。

## 多领域 Pack、泛化资源与产物快照（V6）

Home Repo 微内核通过 `packs/<pack>/workflow.json` 支持领域扩展（默认 `coding`，亦支持 `media` 等无代码仓 Pack）；单个 Work 可在 `work/<Work>/config/workflow.json` 中做增量覆盖（不可削弱受保护门禁，且不允许声明可执行命令）。

```sh
# 1. 初始化无代码仓工作空间并挂载本地可写/只读目录资源
./wf init studio --pack media --no-repo --dir-path drafts=/path/to/drafts --ref-dir-path assets=/path/to/assets --dry-run

# 2. 查看与注册泛化资源（兼容 git 仓与本地 dir 目录）
./wf --work studio resource list --kind dir
./wf --work studio resource resolve drafts
# 在 config/resources.json 新增目录条目后显式登记到 Work
./wf --work studio resource register extra --rev 1 --dry-run

# 3. 非代码任务锁定显式产物快照（引用挂载目录使用 <alias>:<相对路径>，工作空间内文件直接写相对路径）
./wf --work studio task advance "$TASK_ID" --stage reviewing --artifact drafts:ep01.md --rev "$REV"

# 4. 按用途选入口（当前上下文 vs 历史检索 vs 固定版本原文 vs 实时核验）
./wf context --work studio --resource drafts --topic 图文
./wf context --task "$TASK_ID"
./wf --work studio search --repo drafts --query 图文
./wf --work studio case show "$CASE_ID" --version 1
./wf --work studio task check "$TASK_ID"
```

- **常用入口分工与渐进读取**：`context` 装配当前工作上下文（个人规则、`packs/<pack>/rules.md` 领域规则、Work 规则、完整简述的能力目录、资源与结构化 `env_hints`、同 Plan 兄弟任务摘要 `siblings`、关联 Plan 二级章节目录 `headings` 与活跃参考索引，参数用 `--resource` / `--topic`，独立盲审用 `--view review` 且严禁回退普通 `context`/`task show`/`task check`）；`search` 支持 `--resource`/`--repo` 与多词 AND 检索（默认含归档与历史版本并附 `snippet`/`match_in`）；`<kind> show` 支持单 ID 详情与多 ID 批量摘要，`plan show` 支持 `--outline`（仅元信息与章节目录）、`--section <标题>`、`--version <N>`（普通模式保留当前 `current_status`/`reason`/`links`/`referenced_by`，`--view review` 严格仅返快照），`issue show` 默认超过 5 条仅返最近 5 条（全量加 `--all`）；`task resolve` 轻量定位任务；`task check` 实时核验交付缺口。
- **事后交付事实与受管人工签收**：`task complete` 支持顺带传 `--pr` / `--conclusion`；已完成（`done`）任务可通过 `./wf task deliver <ID> --rev <REV> [--pr <N>] [--conclusion ...] [--note ...]` 追加事后交付事实，并通过 `./wf verify record --task <ID> --env dev|sat|prod` 补录远端上线验证（标记 `post_delivery: true`，不改动冻结凭据）；需人工签收的任务在用户审阅成品并明确批准后执行 `./wf task signoff <ID> --rev <REV> --digest <review_digest>`（实时复算并核对 `review_digest`，兼容 `config/reviews/<TASK-ID>.json`）。
- **`skills` 统一能力目录与精简事实状态**：`context`（及 `work show --with-context`）返回合并去重后的精简能力目录（`core → pack → work` 同名覆盖，含 `name`、`description`、`scope`、`path`；已初始化 Work 自动排除 `wf-onboarding`），Agent 按需自主读取对应 `SKILL.md`；`work show` 默认仅返元数据与资源清单，避免与 `context` 重复下发规则与目录；已移除 `stage_skills`、`stage_info`、`task.next` 的新建、更新与搜索索引（历史数据仍可原样读取），`coding` 任务直接收敛为事实状态 `active`（进行中）/ `observing`（生产观察）/ `done` / `cancelled`（平滑兼容历史阶段名），所有门禁、审查、验收与人工签收约束完整保留。
- **交接信息准确性**：任务固定引用的 `CASE@N`/`suite@N` 严格按该固定快照返回标题、版本与判据；已确认 Plan 的 `read_hint` 自动携带 `--version <N>`；短任务正文（≤ 500 字符）直接随上下文返回，长正文返回有界预览与 `body_read_hint`（`--view review` 直接返回完整受限正文）；`env_hints` 返回 `{"source", "topic"}` 可原样传给 `./wf env show <alias> --topic <topic>`；`WF_TASK` 环境变量对 `context` 与 `task context` 统一生效（显式 `--task` 优先，显式 `--work` 不被其他 Work 的 `WF_TASK` 劫持）；`context --topic` 仅匹配当前可见内容（不因已修订旧版本里的废弃词召回新版）。
- 跨 Work 个人协作偏好可放在私有文件 `work/_personal/rules.md`（建议 ≤ 60 行，自动被公开导出隔离，不当作独立 Work），存在时由 `./wf context`（及 `./wf work show --with-context`）自动带出 `personal_rules`。
- `./wf work list`、`./wf work show`、`./wf work resolve` 与 `./wf task context` 均返回归一化的 `pack` 字段；存在非 Git 资源时同步返回 `resources`。
- 若手写 `config/reviews/<TASK-ID>.json` 出现 JSON 语法损坏，`task check` / `task context` 返回 `<TASK-ID>:invalid_signoff` 缺口而非中断查询；软链接或路径越界仍直接拒绝（`UNSAFE_PATH`）。

## 数据与错误契约

- 命令默认返回 JSON。固定字段为 `api_version`、`ok`、`work`、`dry_run`、`result`、`warnings`、`error`。解析 `error.code`，不要解析提示文字。`--help` 输出用法。
- 退出码 0 表示成功，2 表示无效请求、找不到对象或动作被拒，3 表示修订冲突，4 表示检查未通过或无法判定，5 表示数据或存储不可用。4 可能带有已经保存的 Verify ID，请勿盲目重试。
- 工作记录写入支持 `--dry-run` 和 `--key`。同一键绑定同一请求，重试返回当前对象摘要。修订使用 `--rev`，冲突后重读。Work 清单变更用名称及修订号检查。标准输入最多 128 KiB。
- 每个 Work 使用独立 Markdown 文件和 JSON 结构头。每个文件独立原子发布，门禁先写不可变摘要再更新任务引用，未被任务选用的摘要不能放行。关联由发起方记录，索引反查。进程间锁覆盖读、校验及原子发布。SQLite 位于忽略目录，普通查询检查源文件元数据，仅重新解析有变化的文件。手工重建用 `./wf index rebuild`。验收检查和完成从主文件重新计算。
- 该版本为本地单写环境。CLI 和规则无法隔离同一系统用户的其他进程，`isolation=local-unenforced`。没有受信身份服务、多机实时同步或生产回放。不要将演示索引当作权限控制或发布门禁。通过 `./wf gate` 执行原有测试与推送门禁。
