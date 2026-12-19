# Demo 环境指南

本目录用于存放该 Work 的本地启停/测试封装（`env/<repo-name>/local/test.sh`）与功能级验证剧本（`env/<repo-name>/verification/<feature>/SKILL.md`）。

将真实仓库接入为 `active` 主力仓后，可在对应仓库目录下添加可执行的 `local/test.sh` 并在 `config/repos.json` 中声明 `testPhases`，即可启用 `./wf gate run` 与 `./wf gate push`。
