#!/usr/bin/env bash
# Home Repo 离线回归入口。并发执行各活跃 Work 严格自检，并按测试方法粒度在持久化进程池中并发执行全部离线单测。
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
unset WF_WORK WF_TASK WF_ALIASES
works="$(python3 -B -c '
import concurrent.futures, os, subprocess, sys
sys.path.insert(0, "scripts")
from workflow.workspace import Workspace
ws = Workspace()
if ws.broken:
    for name, err in sorted(ws.broken.items()):
        print(f"Work {name} 配置异常：{err}", file=sys.stderr)
    sys.exit(1)
active = [w["name"] for w in ws.works.values() if w["status"] == "active"]
if not active:
    print("未发现活跃 Work，跳过业务 Work doctor，继续执行框架离线单测。", file=sys.stderr)
else:
    def check_one(wname):
        env = dict(os.environ, WF_WORK=wname, GIT_CONFIG_GLOBAL="/dev/null")
        p = subprocess.run([sys.executable, "-B", "scripts/doctor.py", "--strict"], capture_output=True, text=True, env=env)
        return wname, p.returncode, (p.stdout or "") + (p.stderr or "")
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(active)) as pool:
        for wname, rc, out in pool.map(check_one, active):
            if out:
                print(out, end="" if out.endswith("\n") else "\n", file=sys.stderr)
            if rc != 0:
                sys.exit(rc)
print("\n".join(active))
')"
WF_ACTIVE_WORKS="$works" python3 -B scripts/test_runner.py
