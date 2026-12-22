# Media Pack（内容创作领域包）

`packs/media/` 是 Home Repo 内置的非代码内容创作领域包，适用于文章、脚本、视频与长内容生产：

- **内置任务类型**：
  - `content`（默认）：大纲确认（`confirmed_plan`）→ 自主制作 → `--artifact` 锁定 SHA-256 快照 → 质检清单 → 受管人工签收（`./wf task signoff`）→ 结案（与对外发布授权分开）；
  - `quick`：轻量事实状态 `active`，锁定产物快照并记录终审结论即可结案。
- **专属创作 Skills**：位于 `packs/media/skills/`（5 个领域技能：`media-brief`、`media-script`、`media-produce`、`media-check`、`media-review-metrics`），随 `./wf context` 按需下发目录；公共跨领域 Skills（`wf-onboarding`、`wf-grill`、`wf-plan`、`wf-finish`、`wf-retro`）位于根目录 `.agents/skills/`。
- **默认质检模板**：`packs/media/checklist.template.json`（可直接传给 `./wf case create --input -`）。
- **初始化示例**：
  ```sh
  ./wf init studio --pack media --dir-path drafts=/path/to/drafts --ref-dir-path assets=/path/to/assets
  ```
