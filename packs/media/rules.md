# Media Pack 领域规则

> 本规则仅在 `pack == "media"` 的工作空间自动注入（由 `./wf context` 下发）。

## 产物锁定与质检闭环
- 所有显式交付产物（文稿、脚本、音视频、封面等）须通过 `./wf task advance <ID> --artifact <相对路径或alias:path> --rev <REV>` 锁定 SHA-256 快照；终审或签收后再改动文件会触发 `artifact_changed` 自动阻断结案。
- `content` 类型进入 `producing` 前须有已确认大纲/脚本（`confirmed_plan`）；追加质检用例请用 `./wf task link <TASK-ID> --link <CASE-ID>@1 --rev <REV>`（避免 `task advance --case` 替换原有用例）。
- `quick` 轻量任务完成快照锁定与终审结论后即可结案，无需强建用例或签收。

## 人工签收与发布边界
- 需人工签收（`review_digest` 非空）的任务，须在用户审阅当前版本成品并**明确批准签收**后，执行 `./wf task signoff <TASK-ID> --rev <REV> --digest <review_digest>`；严禁 Agent 未获明确批准自行签收。
- **签收 ≠ 结案 ≠ 对外发布**：三项授权始终分开，未经用户明确拍板严禁对外发布。
