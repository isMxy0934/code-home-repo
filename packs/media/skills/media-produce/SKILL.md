---
name: media-produce
description: "自主制作与产物锁定（media Pack · producing 阶段）：按已确认脚本完成成稿、配图、字幕或视频渲染，进入 reviewing 前通过 --artifact 锁定显式产物快照。"
---

# 内容制作与产物锁定（`media-produce`）

## 目标
在用户已确认的大纲/脚本范围内自主完成制作（写终稿、配图、代码演示、视频渲染与字幕合成），产出可核验的显式交付文件。

## 执行步骤
1. 运行 `./wf task context <ID>` 与 `./wf plan show <PLAN-ID>`，严格按已冻结大纲/脚本推进；若发现必须改动主线结构，先向用户说明并回退 `drafting` 对齐。
2. 将终稿、封面图、字幕或成片输出到当前 Work 约定的输出目录（如 `work/<Work>/drafts/` 或已登记的 `active` 资源目录）。
3. 制作完成后，执行推进并锁定显式产物文件快照：
   ```bash
   ./wf task advance <ID> --stage reviewing --artifact <相对路径> --rev <rev>
   ```
   - 仅锁定最终交付文件（如终稿 `.md`、成片 `.mp4`、封面图），不要包含临时中间文件。
   - 若后续修改了已锁定文件，须重新执行 `--artifact` 刷新快照并重新质检。
