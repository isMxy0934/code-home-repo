#!/usr/bin/env python3
"""Home Repo 离线单测调度器：按单个测试方法粒度在持久化进程池中动态并发执行（重型用例优先调度）。"""
import concurrent.futures
import contextlib
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import re
import sys
import time
import traceback
import unittest

HEAVY_FIRST = (
    "test_task_levels.py",
    "test_v6_packs.py",
    "test_workflow_cli.py",
    "test_v311_delivery.py",
    "test_safeguards.py",
    "test_env_adapters.py",
    "test_task_scope.py",
    "test_v311_phase2.py",
    "test_workflow_fixes.py",
    "test_v311_phase3.py",
)


def _module_name(rel):
    h = hashlib.sha1(rel.encode("utf-8")).hexdigest()[:10]
    stem = re.sub(r"\W+", "_", Path(rel).stem)
    return f"_wf_test_{h}_{stem}"


@contextlib.contextmanager
def _temp_sys_path(directory):
    sys.path.insert(0, directory)
    try:
        yield
    finally:
        try:
            sys.path.remove(directory)
        except ValueError:
            pass


def _load_module(file_path, mod_name):
    mod = sys.modules.get(mod_name)
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location(mod_name, file_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载测试模块：{file_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(mod_name, None)
        raise
    return mod


def _flatten_cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _flatten_cases(item)
        else:
            yield item


def _run_case(item):
    file_path, file_rel, mod_name, qualname = item
    path = Path(file_path)
    tid = f"{path.stem}.{qualname}"
    t0 = time.perf_counter()
    stream = io.StringIO()
    captured = io.StringIO()
    try:
        with _temp_sys_path(str(path.parent)):
            mod = _load_module(path, mod_name)
            suite = unittest.defaultTestLoader.loadTestsFromName(qualname, module=mod)
            runner = unittest.TextTestRunner(stream=stream, verbosity=1)
            with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
                res = runner.run(suite)
        ok = res.wasSuccessful() and res.testsRun > 0
        count = res.testsRun
        out = stream.getvalue()
    except BaseException:
        ok = False
        count = 1
        out = traceback.format_exc()
    dt = time.perf_counter() - t0
    if not ok and captured.getvalue():
        out = out + "\n--- captured output ---\n" + captured.getvalue()
    return file_rel, tid, ok, count, dt, out


def _priority(path):
    try:
        return (0, HEAVY_FIRST.index(path.name), path.as_posix())
    except ValueError:
        return (1, 0, path.as_posix())


def main():
    root = Path.cwd().resolve()
    files = sorted((root / "tests").glob("test_*.py"))
    if not files:
        sys.exit("未发现任何 tests/test_*.py 测试文件。")
    work_files = []
    for w in (os.environ.get("WF_ACTIVE_WORKS") or "").splitlines():
        w = w.strip()
        if w:
            work_files.extend(sorted((root / "work" / w / "tests").glob("test_*.py")))
    all_files = sorted(files + work_files, key=_priority)

    tasks = []
    loader = unittest.TestLoader()
    for path in all_files:
        resolved = path.resolve()
        rel = path.relative_to(root).as_posix()
        mod_name = _module_name(rel)
        try:
            with _temp_sys_path(str(resolved.parent)):
                mod = _load_module(resolved, mod_name)
                suite = loader.loadTestsFromModule(mod)
        except BaseException:
            print(f"FAIL {rel} (import failed)", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            sys.exit(1)
        cases = list(_flatten_cases(suite))
        if not cases:
            print(f"FAIL {rel} (no tests discovered)", file=sys.stderr)
            sys.exit(1)
        prefix = mod_name + "."
        for case in cases:
            if type(case).__name__ == "_FailedTest":
                exc = getattr(case, "_exception", None)
                print(f"FAIL {rel} (load failed: {exc or case.id()})", file=sys.stderr)
                sys.exit(1)
            cid = case.id()
            qualname = cid[len(prefix):] if cid.startswith(prefix) else cid
            tasks.append((str(resolved), rel, mod_name, qualname))

    jobs = int(os.environ.get("WF_TEST_JOBS") or 0) or min(len(tasks), min(16, max(4, int((os.cpu_count() or 4) * 1.5))))
    t0 = time.perf_counter()
    total, failed, timings = 0, [], []
    with concurrent.futures.ProcessPoolExecutor(max_workers=max(1, jobs)) as pool:
        for file_rel, tid, ok, count, dt, out in pool.map(_run_case, tasks, chunksize=1):
            total += count
            timings.append((dt, tid))
            if not ok:
                failed.append((file_rel, tid, out))
                print(f"FAIL {file_rel} :: {tid}", file=sys.stderr)
                print(out, file=sys.stderr)

    dt = time.perf_counter() - t0
    extra = f" (framework={len(files)}, work={len(work_files)})" if work_files else ""
    print(f"Ran {total} tests across {len(all_files)} files{extra} in {dt:.2f}s (jobs={jobs})")
    if os.environ.get("WF_TEST_TIMINGS") == "1":
        for dur, tid in sorted(timings, reverse=True)[:10]:
            print(f"  {dur:5.2f}s  {tid}")
    if failed or total == 0:
        sys.exit(1)
    print("OK")


if __name__ == "__main__":
    main()
