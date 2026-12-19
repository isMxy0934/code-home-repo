#!/usr/bin/env bash
# Home Repo 离线回归入口。先核验全部 Work 配置完整性，有活跃 Work 时逐个执行严格自检，并隔离环境变量并发运行框架与各活跃 Work 的离线单测。
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
unset WF_WORK WF_TASK WF_ALIASES
works="$(python3 -B -c '
import sys
sys.path.insert(0, "scripts")
from workflow.workspace import Workspace
ws = Workspace()
if ws.broken:
    for name, err in sorted(ws.broken.items()):
        print(f"Work {name} 配置异常：{err}", file=sys.stderr)
    sys.exit(1)
active = [w["name"] for w in ws.works.values() if w["status"] == "active"]
print("\n".join(active))
')"
if [ -z "$works" ]; then
  echo "未发现活跃 Work，跳过业务 Work doctor，继续执行框架离线单测。"
else
  while IFS= read -r w; do
    [ -n "$w" ] || continue
    WF_WORK="$w" python3 -B scripts/doctor.py --strict
  done <<< "$works"
fi
WF_ACTIVE_WORKS="$works" python3 -B -c '
import concurrent.futures, os, re, subprocess, sys, time
from pathlib import Path

files = sorted(Path("tests").glob("test_*.py"))
if not files:
    sys.exit("未发现任何 tests/test_*.py 测试文件。")
work_files = []
for w in (os.environ.get("WF_ACTIVE_WORKS") or "").splitlines():
    w = w.strip()
    if w:
        work_files.extend(sorted((Path("work") / w / "tests").glob("test_*.py")))
all_files = files + work_files
jobs = int(os.environ.get("WF_TEST_JOBS") or 0) or min(len(all_files), os.cpu_count() or 4)
t0 = time.perf_counter()

def run_one(path):
    p = subprocess.run(
        [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(path.parent), "-p", path.name],
        capture_output=True, text=True,
    )
    out = (p.stdout or "") + (p.stderr or "")
    m = re.search(r"Ran (\d+) tests? in", out)
    return path.as_posix(), p.returncode, int(m.group(1)) if m else 0, out

total, failed = 0, []
with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
    for name, rc, count, out in pool.map(run_one, all_files):
        total += count
        if rc != 0 or count == 0:
            failed.append((name, rc, out))
            print(f"FAIL {name} (exit={rc})", file=sys.stderr)
            print(out, file=sys.stderr)

dt = time.perf_counter() - t0
extra = f" (framework={len(files)}, work={len(work_files)})" if work_files else ""
print(f"Ran {total} tests across {len(all_files)} files{extra} in {dt:.2f}s (jobs={jobs})")
if failed or total == 0:
    sys.exit(1)
print("OK")
'
