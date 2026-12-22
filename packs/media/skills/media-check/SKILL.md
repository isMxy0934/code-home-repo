---
name: media-check
description: "成品程序化质检与人工终审（media Pack · reviewing 阶段）：按 check.requirements 分流，quick 核对快照与正文限制后记录终审结论，content 执行质检清单、登记核验摘要并交由人工签收；结案与发布授权始终分开。"
---

# 成品自检与终审签收（`media-check`）

## 目标
按当前任务的真实契约（`./wf context --task <ID>` 返回的 `check.requirements` 与 `check.gaps`）核验锁定快照的成品质量；**结案授权与对外发布授权始终分开，未经用户明确拍板严禁对外发布。**

## 按任务契约分流
1. 运行 `./wf context --task <ID>` 或 `./wf task check <ID>`，先看 `check.requirements`、`artifact_digest`、任务正文限制与当前缺口：
   - **轻量任务（如 `quick`，`check.requirements` 仅含 `artifact_digest` 与 `conclusion`、`review_digest` 为 `null`）**：
     - 核对稿件快照未篡改（无 `artifact_changed` / `artifact_missing`）及任务正文中的特别要求；
     - 无需强建 `Case`、登记 `verify` 或签收，直接用 `./wf task advance <ID> --conclusion "..." --rev <REV>`（或 `task complete --conclusion "..."`）记录终审结论，经用户批准后 `./wf task complete` 收尾。
   - **标准长内容（如 `content`，`check.requirements` 含 `case` / `verify` / `review_digest`）**：
     - 若工作空间尚未建立质检用例，基于默认模板创建、发布并绑定到任务（追加用例用 `task link`，避免 `task advance --case` 替换原有用例）：
       ```sh
       ./wf case create --title "成品交付质检清单" --input - < packs/media/checklist.template.json
       ./wf case publish <CASE-ID> --rev 1
       ./wf task link <TASK-ID> --link <CASE-ID>@1 --rev <REV>
       ```
     - 逐项执行真实检查后，通过 `--input -` 登记脱敏质检摘要（最小合法 JSON 示例）：
       ```sh
       ./wf verify record --task <TASK-ID> --candidate <artifact_digest> --case <CASE-ID>@1 --input - <<'JSON'
       {"samples":{"<CASE-ID>@1":{"status":"pass"}}}
       JSON
       ```
     - 运行 `./wf task check <TASK-ID>` 取得 `review_digest`，由用户审阅当前版本成品并**明确批准签收**后，执行受管签收命令（严禁 Agent 未获用户明确批准自行调用；修改成品或证据后旧签收自动失效）：
       ```sh
       ./wf task signoff <TASK-ID> --rev <REV> --digest <review_digest>
       ```
2. 逐项执行真实检查（不凭印象口头宣称通过）：
   - **文章类**：去 AI 腔与禁词扫描、事实与链接核对、隐私/敏感词零残留、多平台排版与任务正文特别交代核对。
   - **视频类**：分辨率与帧率、音画同步与响度、黑帧/静音段检查、字幕错别字与时间轴、封面图抽帧核验。
3. 若发现问题，如实说明并打回 `producing` 或 `drafting` 修复，修改产物后重新 `--artifact` 锁定新快照再复检；签收后产物再被修改将触发 `artifact_changed` 自动阻断结案。
