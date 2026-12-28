"""纯 Python 标准库异步后台作业管理器（用于长耗时 gate run 防 stdio 超时与进程组安全回收）。"""
import atexit
from collections import deque
import json
import os
import signal
import subprocess
import threading
import time
from uuid import uuid4

MAX_TAIL_CHARS = 8192
MAX_RETAINED_JOBS = 64


class _BoundedTail:
    """线程安全的定长尾部文本缓冲区，避免长时间测试日志占满内存。"""

    def __init__(self, limit=MAX_TAIL_CHARS):
        self._limit = limit
        self._chunks = deque()
        self._size = 0
        self._lock = threading.Lock()

    def append(self, text):
        if not text:
            return
        with self._lock:
            self._chunks.append(text)
            self._size += len(text)
            while self._size > self._limit and self._chunks:
                dropped = self._chunks.popleft()
                self._size -= len(dropped)

    def value(self):
        with self._lock:
            out = "".join(self._chunks)
            return out[-self._limit:] if len(out) > self._limit else out


class _Job:
    def __init__(self, job_id, proc, meta):
        self.job_id = job_id
        self.proc = proc
        self.meta = dict(meta)
        self.started_at = time.monotonic()
        self.finished_at = None
        self.status = "running"
        self.exit_code = None
        self.stdout_buf = _BoundedTail(limit=65536)
        self.stderr_buf = _BoundedTail(limit=MAX_TAIL_CHARS)
        self.parsed_result = None
        self.cancelled = False
        self.lock = threading.Lock()


class GateJobManager:
    """管理异步门禁子进程（独立进程组、非阻塞排空管道、按需取消与退出自动清理）。"""

    def __init__(self):
        self._jobs = {}
        self._lock = threading.Lock()
        atexit.register(self.shutdown)

    def _prune_locked(self):
        if len(self._jobs) <= MAX_RETAINED_JOBS:
            return
        finished = [
            (j.finished_at or 0.0, jid)
            for jid, j in self._jobs.items()
            if j.status != "running"
        ]
        finished.sort()
        while len(self._jobs) > MAX_RETAINED_JOBS and finished:
            _, jid = finished.pop(0)
            self._jobs.pop(jid, None)

    def start(self, cmd, *, cwd, env, meta):
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd),
            env=env,
            shell=False,
            start_new_session=True,
        )
        job_id = "job-" + uuid4().hex[:12]
        job = _Job(job_id, proc, meta)
        with self._lock:
            self._prune_locked()
            self._jobs[job_id] = job

        def _drain(pipe, buf):
            try:
                while True:
                    chunk = pipe.read(4096)
                    if not chunk:
                        break
                    buf.append(chunk.decode("utf-8", errors="replace"))
            except OSError:
                pass
            finally:
                try:
                    pipe.close()
                except OSError:
                    pass

        def _waiter():
            t_out = threading.Thread(target=_drain, args=(proc.stdout, job.stdout_buf), daemon=True)
            t_err = threading.Thread(target=_drain, args=(proc.stderr, job.stderr_buf), daemon=True)
            t_out.start()
            t_err.start()
            rc = proc.wait()
            t_out.join(timeout=5)
            t_err.join(timeout=5)
            raw_out = job.stdout_buf.value().strip()
            parsed = None
            if raw_out:
                last_line = raw_out.splitlines()[-1]
                try:
                    parsed = json.loads(last_line)
                except ValueError:
                    parsed = None
            with job.lock:
                job.exit_code = rc
                job.finished_at = time.monotonic()
                job.parsed_result = parsed
                if job.cancelled:
                    job.status = "cancelled"
                elif rc == 0 and isinstance(parsed, dict) and parsed.get("ok"):
                    job.status = "succeeded"
                else:
                    job.status = "failed"

        threading.Thread(target=_waiter, daemon=True).start()
        return self._snapshot(job)

    def _snapshot(self, job):
        with job.lock:
            end_t = job.finished_at if job.finished_at is not None else time.monotonic()
            out = {
                "job_id": job.job_id,
                "status": job.status,
                "elapsed_ms": int((end_t - job.started_at) * 1000),
                "meta": dict(job.meta),
                "exit_code": job.exit_code,
            }
            err_tail = job.stderr_buf.value().strip()
            if err_tail:
                out["stderr_tail"] = err_tail[-2000:]
            if job.parsed_result is not None:
                out["envelope"] = job.parsed_result
            elif job.status != "running":
                out_tail = job.stdout_buf.value().strip()
                if out_tail:
                    out["stdout_tail"] = out_tail[-2000:]
            return out

    def status(self, job_id=None):
        with self._lock:
            if job_id is None:
                return [self._snapshot(j) for j in self._jobs.values()]
            job = self._jobs.get(job_id)
        if job is None:
            return None
        return self._snapshot(job)

    def cancel(self, job_id):
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return None
        with job.lock:
            if job.status != "running":
                return self._snapshot(job)
            job.cancelled = True
            proc = job.proc
        self._terminate_process_group(proc)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._kill_process_group(proc)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        with job.lock:
            if job.status == "running":
                job.status = "cancelled"
                job.finished_at = time.monotonic()
                job.exit_code = proc.poll()
        return self._snapshot(job)

    def shutdown(self):
        with self._lock:
            running = [j for j in self._jobs.values() if j.status == "running"]
        for job in running:
            try:
                self.cancel(job.job_id)
            except Exception:
                pass

    @staticmethod
    def _terminate_process_group(proc):
        if proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.terminate()
            except OSError:
                pass

    @staticmethod
    def _kill_process_group(proc):
        if proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
