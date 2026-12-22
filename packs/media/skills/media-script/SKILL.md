---
name: media-script
description: "大纲、脚本与分镜撰写（media Pack · drafting 阶段）：将已拍板选题转化为结构化 Plan 并经人冻结确认，再进入 producing 批量制作。"
---

# 大纲、脚本与分镜（`media-script`）

## 目标
把已确认的选题转化为结构清晰、节奏紧凑的大纲或分镜脚本，作为 `Plan` 冻结保存，确保后续制作不跑偏。

## 执行步骤
1. 运行 `./wf task context <ID>` 读取当前选题决策与风格手册。
2. 按内容形态产出结构化草案：
   - **文章**：标题备选（3 个克制版本）+ 开篇钩子 + 分节逻辑与核心论据 + 结尾收束。
   - **视频**：时间轴分镜表（镜头/画面、旁白逐字稿、情绪/配乐节奏、关键视觉锚点）。
3. 对照风格手册自查一遍：删掉空话、AI 模板腔与无证据夸大。
4. 用 `./wf plan create --title <标题> --input -` 保存草案并关联任务（`./wf task link <ID> --link <PLAN-ID> --rev <rev>`）；**等待用户审核拍板**后，再执行 `./wf plan confirm <PLAN-ID> --rev <rev>` 并推进任务至 `producing`。
