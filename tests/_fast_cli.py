"""测试加速辅助：进程内复用 workflow.cli.main()（并发线程或显式开关自动回退真实子进程）与 Git 模板缓存。"""
import atexit
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = str(REPO_ROOT / "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

_INPROCESS_LOCK = threading.Lock()
_GATE_INPROCESS_LOCK = threading.Lock()
_GIT_TEMPLATE_LOCK = threading.Lock()
_GIT_TEMPLATE = None  # (tmp_dir_path, repo_dir, bare_dir)
_GATE_SRC_BYTES = (REPO_ROOT / "scripts/gate.py").read_bytes()


def run_gate_inprocess(script_path, gate_args, *, cwd, env):
    """在测试进程内直调 scripts/gate.py main()，仅跳过 python3 冷启动；保留真实 flock、git 与 test.sh 执行。"""
    import gate as gate_mod
    import project as project_mod
    script_p = Path(script_path).resolve()
    root_p = script_p.parents[1]
    old_argv = sys.argv
    old_out, old_err = sys.stdout, sys.stderr
    old_cwd = os.getcwd()
    old_env = os.environ.copy()
    old_gate_root, old_proj_root = gate_mod.ROOT, project_mod.ROOT
    orig_sub_run = gate_mod.subprocess.run
    out_buf, err_buf = io.StringIO(), io.StringIO()
    rc = 0

    def _capturing_run(*r_args, **r_kwargs):
        if "capture_output" not in r_kwargs and "stdout" not in r_kwargs and "stderr" not in r_kwargs:
            proc = orig_sub_run(*r_args, capture_output=True, text=True, **{k: v for k, v in r_kwargs.items() if k != "check"})
            if proc.stdout:
                out_buf.write(proc.stdout)
            if proc.stderr:
                err_buf.write(proc.stderr)
            if r_kwargs.get("check") and proc.returncode != 0:
                raise subprocess.CalledProcessError(proc.returncode, r_args[0], output=proc.stdout, stderr=proc.stderr)
            return proc
        return orig_sub_run(*r_args, **r_kwargs)

    try:
        gate_mod.ROOT = root_p
        project_mod.ROOT = root_p
        gate_mod.subprocess.run = _capturing_run
        sys.argv = [str(script_p), *map(str, gate_args)]
        sys.stdout, sys.stderr = out_buf, err_buf
        os.environ.clear()
        os.environ.update({str(k): str(v) for k, v in env.items()})
        os.chdir(cwd)
        try:
            gate_mod.main()
        except (ValueError, OSError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
            print(f"门禁未放行：{exc}", file=sys.stderr)
            rc = 1
        except SystemExit as exc:
            if isinstance(exc.code, int):
                rc = exc.code
            elif exc.code is not None:
                print(exc.code, file=sys.stderr)
                rc = 1
    finally:
        gate_mod.subprocess.run = orig_sub_run
        os.chdir(old_cwd)
        os.environ.clear()
        os.environ.update(old_env)
        sys.argv = old_argv
        sys.stdout, sys.stderr = old_out, old_err
        gate_mod.ROOT = old_gate_root
        project_mod.ROOT = old_proj_root
    return rc, out_buf.getvalue(), err_buf.getvalue()


def _cleanup_git_template():
    global _GIT_TEMPLATE
    if _GIT_TEMPLATE is not None:
        shutil.rmtree(_GIT_TEMPLATE[0], ignore_errors=True)
        _GIT_TEMPLATE = None


atexit.register(_cleanup_git_template)


def clone_git_fixture(tree: Path, remote: Path, branch: str = "demo") -> None:
    """用每进程一次性的 Git 模板快速克隆出真实本地仓 + bare 远端，消除重复 git init/commit/push 启动开销。"""
    global _GIT_TEMPLATE
    git_env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")
    with _GIT_TEMPLATE_LOCK:
        if _GIT_TEMPLATE is None:
            tmp_dir = Path(tempfile.mkdtemp(prefix="wf-git-tpl-"))
            tpl_repo = tmp_dir / "repo"
            tpl_bare = tmp_dir / "bare.git"
            base_cmd = ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false"]
            subprocess.run([*base_cmd, "init", "-q", "-b", "main", str(tpl_repo)], check=True, env=git_env)
            subprocess.run([*base_cmd, "init", "-q", "--bare", "-b", "main", str(tpl_bare)], check=True, env=git_env)
            subprocess.run([*base_cmd, "-C", str(tpl_repo), "commit", "-qm", "base", "--allow-empty"], check=True, env=git_env)
            subprocess.run([*base_cmd, "-C", str(tpl_repo), "remote", "add", "origin", str(tpl_bare)], check=True, env=git_env)
            subprocess.run([*base_cmd, "-C", str(tpl_repo), "push", "-q", "origin", "main"], check=True, env=git_env)
            subprocess.run([*base_cmd, "-C", str(tpl_repo), "switch", "-qc", "demo"], check=True, env=git_env)
            _GIT_TEMPLATE = (tmp_dir, tpl_repo, tpl_bare)
        _, tpl_repo, tpl_bare = _GIT_TEMPLATE

    shutil.copytree(tpl_bare, remote)
    shutil.copytree(tpl_repo, tree)
    cfg_path = tree / ".git/config"
    cfg_text = cfg_path.read_text(encoding="utf-8")
    cfg_path.write_text(cfg_text.replace(str(tpl_bare), str(remote)), encoding="utf-8")
    if branch != "demo":
        subprocess.run(
            ["git", "-C", str(tree), "switch", "-q", "main"],
            check=True, capture_output=True, env=git_env,
        )
        subprocess.run(
            ["git", "-C", str(tree), "branch", "-qD", "demo"],
            check=True, capture_output=True, env=git_env,
        )
        if branch != "main":
            subprocess.run(
                ["git", "-C", str(tree), "switch", "-qc", branch],
                check=True, capture_output=True, env=git_env,
            )


def run_wf(root, args, *, payload=None, cwd=None, env=None, timeout=20, force_subprocess=False):
    """快速执行 Home Repo CLI：默认进程内直调 cli.main()，多线程并发或 WF_TEST_SUBPROCESS=1 自动走真实子进程。"""
    root_p = Path(root).resolve()
    argv_list = [str(root_p / "wf"), *map(str, args)]
    run_cwd = Path(cwd).resolve() if cwd is not None else root_p
    use_sub = force_subprocess or os.environ.get("WF_TEST_SUBPROCESS") == "1"
    acquired = False
    if not use_sub:
        acquired = _INPROCESS_LOCK.acquire(blocking=False)
        if not acquired:
            use_sub = True
    if use_sub:
        return subprocess.run(
            argv_list,
            cwd=run_cwd,
            input=payload,
            text=True,
            capture_output=True,
            env=env,
            timeout=timeout,
        )
    try:
        from workflow import cli as wf_cli, diagnostics as wf_diag, packs as wf_packs, registry as wf_registry
        wf_registry.ensure_extensions()
        wf_packs._WF_CACHE.clear()

        saved_roots = []
        for name, mod in list(sys.modules.items()):
            if mod is None:
                continue
            if (name == "project" or name == "workflow" or name.startswith("workflow.")) and hasattr(mod, "ROOT"):
                saved_roots.append((mod, mod.ROOT))
                mod.ROOT = root_p

        orig_invoke = wf_diag.invoke

        def _fast_invoke(command, call_env, kind):
            if (kind == "gate" and len(command) >= 4
                    and Path(command[0]).name.startswith("python")
                    and str(command[1]) == "-B"
                    and Path(command[2]).name == "gate.py"
                    and Path(command[2]).is_file()
                    and Path(command[2]).read_bytes() == _GATE_SRC_BYTES):
                return run_gate_inprocess(command[2], command[3:], cwd=root_p, env=call_env)
            return orig_invoke(command, call_env, kind)

        old_argv = sys.argv
        old_stdin, old_stdout, old_stderr = sys.stdin, sys.stdout, sys.stderr
        old_cwd = os.getcwd()
        old_env = os.environ.copy() if env is not None else None
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        raw_bytes = (payload or "").encode("utf-8") if isinstance(payload, str) else (payload or b"")
        in_buf = io.TextIOWrapper(io.BytesIO(raw_bytes), encoding="utf-8")
        try:
            wf_diag.invoke = _fast_invoke
            sys.argv = argv_list
            sys.stdin = in_buf
            sys.stdout = out_buf
            sys.stderr = err_buf
            if env is not None:
                os.environ.clear()
                os.environ.update({str(k): str(v) for k, v in env.items()})
            os.chdir(run_cwd)
            try:
                code = wf_cli.main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
        finally:
            wf_diag.invoke = orig_invoke
            os.chdir(old_cwd)
            if old_env is not None:
                os.environ.clear()
                os.environ.update(old_env)
            sys.argv = old_argv
            sys.stdin, sys.stdout, sys.stderr = old_stdin, old_stdout, old_stderr
            for mod, orig_root in saved_roots:
                mod.ROOT = orig_root
            wf_packs._WF_CACHE.clear()
        return subprocess.CompletedProcess(argv_list, int(code or 0), out_buf.getvalue(), err_buf.getvalue())
    finally:
        if acquired:
            _INPROCESS_LOCK.release()
