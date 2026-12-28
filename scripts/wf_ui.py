#!/usr/bin/env python3
"""WorkHub Cockpit 本地驾驶舱 UI V2.2（纯 Python 标准库，浅色高质感，零外部依赖，全链路经 ./wf 执行）。"""
import argparse
import hmac
import html
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
from urllib.parse import parse_qs, urlparse
import webbrowser

MAX_BODY_BYTES = 65536
WF_TIMEOUT_S = 30
WORK_RE = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")
TASK_ID_RE = re.compile(r"^TASK-[a-f0-9]{12}$")
PLAN_ID_RE = re.compile(r"^PLAN-[a-f0-9]{12}$")
FB_ID_RE = re.compile(r"^FB-[a-f0-9]{12}$")
RECORD_ID_RE = re.compile(r"^(?:TASK|PLAN|ISS|IDEA|CASE|VER|FB)-[a-f0-9]{12}$")
DIGEST_RE = re.compile(r"^[0-9a-fA-F]{16,128}$")
ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")

RECORD_KIND_PATTERNS = {
    "task": TASK_ID_RE,
    "plan": PLAN_ID_RE,
    "verify": re.compile(r"^VER-[a-f0-9]{12}$"),
    "case": re.compile(r"^CASE-[a-f0-9]{12}$"),
    "idea": re.compile(r"^IDEA-[a-f0-9]{12}$"),
    "issue": re.compile(r"^ISS-[a-f0-9]{12}$"),
}
LIST_RECORD_KINDS = ("idea", "issue")
SIGNOFF_STAGES = frozenset({"reviewing", "observing", "signoff", "pending_signoff", "awaiting_signoff"})
SIGNOFF_GAP_SUFFIXES = (":needs_confirmation", ":invalid_signoff")
FEEDBACK_ARCHIVE_REASON = "已在 WorkHub Cockpit 归档"

UI_DIR = Path(__file__).resolve().parent / "ui"
STATIC_ASSETS = {
    "/static/app.css": ("app.css", "text/css; charset=utf-8"),
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
}
CSP_HEADER = (
    "default-src 'none'; style-src 'self'; script-src 'self'; "
    "connect-src 'self'; img-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def is_loopback_host(host):
    if not isinstance(host, str) or not host.strip():
        return False
    h = host.strip().lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _clean_env():
    env = dict(os.environ)
    for k in ("WF_WORK", "WF_TASK", "WF_ALIASES"):
        env.pop(k, None)
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_wf(repo_root, argv, *, stdin_obj=None, timeout=WF_TIMEOUT_S):
    wf_bin = Path(repo_root) / "wf"
    cmd = [sys.executable, "-B", str(wf_bin), *argv]
    stdin_text = json.dumps(stdin_obj, ensure_ascii=False) if stdin_obj is not None else None
    try:
        proc = subprocess.run(
            cmd, cwd=str(repo_root),
            input=stdin_text, stdin=(subprocess.DEVNULL if stdin_text is None else None),
            capture_output=True, text=True, env=_clean_env(), timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 504, {"ok": False, "error": {"code": "TIMEOUT", "message": "调用 ./wf 超时。"}}
    except OSError as exc:
        return 500, {"ok": False, "error": {"code": "UNAVAILABLE", "message": f"无法调用 ./wf：{type(exc).__name__}"}}
    raw = (proc.stdout or "").strip()
    try:
        payload = json.loads(raw) if raw else None
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or not payload:
        payload = {"ok": False, "error": {"code": "INVALID_OUTPUT", "message": "./wf 未返回合法 JSON 对象。"}}
    return proc.returncode, payload


def _valid_work(val):
    return isinstance(val, str) and len(val) <= 64 and bool(WORK_RE.fullmatch(val))


def _valid_text(val, *, max_len, allow_empty=False):
    if not isinstance(val, str) or "\0" in val or len(val) > max_len:
        return None
    stripped = val.strip()
    return stripped if (allow_empty or stripped) else None


def _valid_rev(val):
    return type(val) is int and 1 <= val <= 10**9


def _parse_host_header(raw_host, *, bound_port):
    if (not isinstance(raw_host, str) or not raw_host or "?" in raw_host or "#" in raw_host
            or any(c.isspace() or ord(c) < 32 for c in raw_host)):
        return None
    try:
        parsed = urlparse("http://" + raw_host)
        port = parsed.port
    except ValueError:
        return None
    if (parsed.username is not None or parsed.password is not None
            or parsed.path or parsed.params or parsed.query or parsed.fragment
            or not parsed.hostname):
        return None
    eff_port = 80 if port is None else port
    host = parsed.hostname.lower()
    return (host, eff_port) if (eff_port == bound_port and is_loopback_host(host)) else None


def _origin_allowed(origin, bound_port):
    try:
        parsed = urlparse(origin)
        port = parsed.port
    except ValueError:
        return False
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment):
        return False
    eff_port = (443 if parsed.scheme == "https" else 80) if port is None else port
    return eff_port == bound_port and is_loopback_host(parsed.hostname.lower())


def render_html(csrf_token, default_work=""):
    template = (UI_DIR / "index.html").read_text(encoding="utf-8")
    return (
        template
        .replace("{{CSRF_TOKEN}}", html.escape(csrf_token, quote=True))
        .replace("{{DEFAULT_WORK}}", html.escape(default_work or "", quote=True))
    )


def _http_status_for_wf(env, default_err=HTTPStatus.BAD_REQUEST):
    if env.get("ok"):
        return HTTPStatus.OK
    code = (env.get("error") or {}).get("code")
    return {
        "NOT_FOUND": HTTPStatus.NOT_FOUND, "CONFLICT": HTTPStatus.CONFLICT,
        "FORBIDDEN": HTTPStatus.FORBIDDEN, "READ_ONLY": HTTPStatus.FORBIDDEN,
        "INVALID_OUTPUT": HTTPStatus.BAD_GATEWAY, "UNAVAILABLE": HTTPStatus.SERVICE_UNAVAILABLE,
        "TIMEOUT": HTTPStatus.GATEWAY_TIMEOUT,
    }.get(code, default_err)


def _enrich_plan_dag_summary(raw_dag):
    if not isinstance(raw_dag, dict):
        return None
    ready_set = set(raw_dag.get("ready") or ())
    blocked_set = set(raw_dag.get("blocked") or ())
    stalled_set = set(raw_dag.get("stalled") or ())
    nodes = []
    for raw in (raw_dag.get("nodes") or ()):
        if not isinstance(raw, dict) or not raw.get("id"):
            continue
        nid, status = raw["id"], raw.get("status") or ""
        if raw.get("dag_state") in ("done", "cancelled", "stalled", "blocked", "ready"):
            dag_state = raw["dag_state"]
        elif status in ("done", "cancelled"):
            dag_state = status
        elif nid in stalled_set:
            dag_state = "stalled"
        elif nid in blocked_set:
            dag_state = "blocked"
        elif nid in ready_set:
            dag_state = "ready"
        else:
            dag_state = status or "active"
        node = {
            "id": nid, "title": raw.get("title", ""), "status": status, "dag_state": dag_state,
            "depends_on": list(raw.get("depends_on") or ()), "blocked_by": list(raw.get("blocked_by") or ()),
        }
        if raw.get("stall_reasons"):
            node["stall_reasons"] = list(raw["stall_reasons"])
        nodes.append(node)
    return dict(raw_dag, nodes=nodes)


def _evaluate_signoff_summary(check):
    gaps = list(check.get("gaps") or ())
    review_digest = check.get("review_digest")
    has_digest = isinstance(review_digest, str) and bool(DIGEST_RE.fullmatch(review_digest))
    non_signoff = [g for g in gaps if not (isinstance(g, str) and g.endswith(SIGNOFF_GAP_SUFFIXES))]
    has_signoff_gap = any(isinstance(g, str) and g.endswith(SIGNOFF_GAP_SUFFIXES) for g in gaps)
    if has_digest and not gaps and bool(check.get("ready")):
        return {"status": "signed", "can_signoff": False}
    if has_digest and has_signoff_gap and not non_signoff:
        return {"status": "ready_to_signoff", "can_signoff": True}
    return {"status": "blocked" if gaps else "not_required", "can_signoff": False}


def _normalize_loopback_host(host):
    if not isinstance(host, str) or not is_loopback_host(host):
        raise ValueError(f"安全限制：驾驶舱仅允许绑定本机 loopback 地址（收到 {host!r}）。")
    cleaned = host.strip()
    return "127.0.0.1" if cleaned.lower() == "localhost" else cleaned


def _asc_time_key(item):
    if not isinstance(item, dict):
        return ("", "")
    return (item.get("created") or item.get("updated") or "", item.get("id") or "")


def _fetch_active_plans(repo_root, dash):
    """按活跃状态拉取全部 draft/confirmed 方案，不让已归档方案占用分页配额。"""
    plan_block = dash.get("plan") or {}
    dash_items = list(plan_block.get("items") or ())
    if int(plan_block.get("count") or len(dash_items)) <= len(dash_items):
        return dash_items
    dash_by_id = {p["id"]: p for p in dash_items if isinstance(p, dict) and p.get("id")}
    merged, seen = [], set()
    for status in ("draft", "confirmed"):
        prc, penv = run_wf(repo_root, ["--work", dash["work"], "plan", "list", "--status", status, "--limit", "100"])
        if prc != 0 or not penv.get("ok"):
            return dash_items
        for item in ((penv.get("result") or {}).get("items") or ()):
            if isinstance(item, dict) and item.get("id") and item["id"] not in seen:
                seen.add(item["id"])
                prev = dash_by_id.get(item["id"])
                if prev and prev.get("dag_progress") and "dag_progress" not in item:
                    item = dict(item, dag_progress=prev["dag_progress"])
                merged.append(item)
    return merged


def _derive_pending_signoff(dash, ready_tasks):
    """仅基于 dashboard 已有字段零额外调用派生待终审/签收候选任务（严禁 N+1 调 task check）。"""
    task_meta = {
        t["id"]: t for t in ((dash.get("task") or {}).get("items") or ())
        if isinstance(t, dict) and t.get("id")
    }
    out = []
    for t in ready_tasks:
        if not isinstance(t, dict) or not t.get("id"):
            continue
        meta = task_meta.get(t["id"]) or {}
        stage = str(t.get("status") or meta.get("status") or "")
        explicit = bool(t.get("needs_signoff") or t.get("pending_signoff")
                        or meta.get("needs_signoff") or meta.get("pending_signoff"))
        if explicit or stage in SIGNOFF_STAGES:
            entry = {
                "id": t["id"], "title": t.get("title") or meta.get("title") or t["id"],
                "status": stage, "hint": "终审阶段 · 点击核验门禁并签收",
            }
            for k in ("rev", "level"):
                if meta.get(k) is not None:
                    entry[k] = meta[k]
            out.append(entry)
    return out


def build_overview(repo_root, work):
    """固定调用聚合概览（常规 2 次，超过 20 个活跃方案时按 draft/confirmed 拉全），零 N+1 循环。"""
    rc, dash_env = run_wf(repo_root, ["--work", work, "dashboard"])
    if rc != 0 or not dash_env.get("ok"):
        return _http_status_for_wf(dash_env), dash_env
    dash = dict(dash_env.get("result") or {}, work=work)
    dag = dash.get("dag") or {"ready_tasks": [], "blocked_tasks": [], "stalled_tasks": [], "escalation_needed": False}
    ready_tasks = dag.get("ready_tasks") or []
    stalled_tasks = dag.get("stalled_tasks") or []
    raw_plans = _fetch_active_plans(repo_root, dash)
    raw_plans.sort(key=_asc_time_key)
    drc, done_env = run_wf(repo_root, ["--work", work, "task", "list", "--status", "done", "--limit", "50"])
    done_tasks = ((done_env.get("result") or {}).get("items") or []) if (drc == 0 and done_env.get("ok")) else []
    done_tasks.sort(key=_asc_time_key)
    return HTTPStatus.OK, {
        "ok": True,
        "work": work,
        "escalation_needed": bool(dag.get("escalation_needed")),
        "open_feedback_count": int(dash.get("open_feedback_count") or 0),
        "idea_count": int((dash.get("idea") or {}).get("count") or 0),
        "issue_count": int((dash.get("issue") or {}).get("count") or 0),
        "dag": {
            "ready_tasks": ready_tasks,
            "blocked_tasks": dag.get("blocked_tasks") or [],
            "stalled_tasks": stalled_tasks,
            "escalation_needed": bool(dag.get("escalation_needed")),
        },
        "attention": {
            "stalled_tasks": stalled_tasks,
            "pending_signoff": _derive_pending_signoff(dash, ready_tasks),
        },
        "plans": raw_plans,
        "done_tasks": done_tasks,
    }


class CockpitServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, *, repo_root, default_work="", csrf_token=None):
        if not isinstance(server_address, tuple) or len(server_address) != 2:
            raise ValueError("server_address 必须是 (host, port) 二元组。")
        raw_host, port = server_address
        bound_host = _normalize_loopback_host(raw_host)
        self.repo_root = Path(repo_root).resolve()
        self.default_work = default_work or ""
        self.csrf_token = csrf_token or secrets.token_urlsafe(24)
        self.bound_host = bound_host
        if ":" in bound_host:
            self.address_family = socket.AF_INET6
        super().__init__((bound_host, port), CockpitHandler)


class CockpitHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _send_bytes(self, status, body, content_type, *, extra_headers=None, close=False):
        if close:
            self.close_connection = True
        self.send_response(int(status))
        for k, v in (
            ("Content-Type", content_type),
            ("Content-Length", str(len(body))),
            ("X-Content-Type-Options", "nosniff"),
            ("X-Frame-Options", "DENY"),
            ("Referrer-Policy", "no-referrer"),
            ("Cache-Control", "no-store"),
        ):
            self.send_header(k, v)
        if close:
            self.send_header("Connection", "close")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status, payload, *, close=False):
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", close=close)

    def _err(self, status, code, message, *, close=False):
        self._send_json(status, {"ok": False, "error": {"code": code, "message": message}}, close=close)

    def _validate_host(self, *, close_on_err=False):
        hosts = self.headers.get_all("Host")
        if not hosts or len(hosts) != 1:
            self._err(HTTPStatus.FORBIDDEN, "FORBIDDEN", "缺少或重复的 Host 请求头。", close=close_on_err)
            return None
        parsed = _parse_host_header(hosts[0], bound_port=self.server.server_port)
        if parsed is None:
            self._err(HTTPStatus.FORBIDDEN, "FORBIDDEN", "拒绝非法或非本机 Host 请求头（DNS Rebinding 防护）。",
                      close=close_on_err)
            return None
        return parsed[0]

    def _reject_extra_fields(self, data, allowed):
        extra = set(data) - set(allowed)
        if extra:
            self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", f"存在未允许的字段：{', '.join(sorted(extra))}。")
            return True
        return False

    def _require_work_qs(self, qs, *, fallback_default=False):
        default_val = self.server.default_work if fallback_default else ""
        work = (qs.get("work") or [default_val])[0]
        if not _valid_work(work):
            self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "work 参数无效。")
            return None
        return work

    def _send_wf(self, env, *, default_err=HTTPStatus.BAD_REQUEST):
        self._send_json(_http_status_for_wf(env, default_err), env)

    def _run_and_send_wf(self, argv, *, stdin_obj=None):
        _, env = run_wf(self.server.repo_root, argv, stdin_obj=stdin_obj)
        self._send_wf(env)

    def do_GET(self):
        if self._validate_host() is None:
            return
        parsed = urlparse(self.path)
        route, qs = parsed.path, parse_qs(parsed.query, keep_blank_values=False)

        if route == "/":
            page = render_html(self.server.csrf_token, self.server.default_work).encode("utf-8")
            self._send_bytes(HTTPStatus.OK, page, "text/html; charset=utf-8",
                             extra_headers={"Content-Security-Policy": CSP_HEADER})
            return

        if route in STATIC_ASSETS:
            filename, ctype = STATIC_ASSETS[route]
            try:
                asset = (UI_DIR / filename).read_bytes()
            except OSError:
                self._err(HTTPStatus.NOT_FOUND, "NOT_FOUND", "静态资源不存在。")
                return
            self._send_bytes(HTTPStatus.OK, asset, ctype)
            return

        if route == "/api/works":
            rc, env = run_wf(self.server.repo_root, ["work", "list"])
            if rc != 0 or not env.get("ok"):
                return self._send_wf(env, default_err=HTTPStatus.INTERNAL_SERVER_ERROR)
            works = [w for w in (env.get("result") or []) if isinstance(w, dict) and w.get("status") == "active"]
            default_w = self.server.default_work
            if not default_w or not any(w.get("name") == default_w for w in works):
                default_w = works[0]["name"] if works else ""
            return self._send_json(HTTPStatus.OK, {"ok": True, "works": works, "default_work": default_w})

        if route == "/api/overview":
            work = self._require_work_qs(qs, fallback_default=True)
            if work:
                self._send_json(*build_overview(self.server.repo_root, work))
            return

        if route == "/api/task-check":
            work = self._require_work_qs(qs)
            uid = (qs.get("id") or [""])[0]
            if not work:
                return
            if not TASK_ID_RE.fullmatch(uid):
                return self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", f"无效的 task ID：{uid!r}。")
            rc, env = run_wf(self.server.repo_root, ["--work", work, "task", "check", uid])
            incomplete_ok = (rc == 4 and (env.get("error") or {}).get("code") == "INCOMPLETE"
                             and isinstance(env.get("result"), dict))
            if not ((rc == 0 and env.get("ok")) or incomplete_ok):
                return self._send_wf(env)
            check = env.get("result") or {}
            return self._send_json(HTTPStatus.OK, {
                "ok": True, "work": work, "id": uid,
                "check": check, "signoff": _evaluate_signoff_summary(check),
            })

        if route == "/api/record":
            work = self._require_work_qs(qs)
            if not work:
                return
            kind, uid, ver_raw = (qs.get("kind") or [""])[0], (qs.get("id") or [""])[0], (qs.get("version") or [""])[0].strip()
            pat = RECORD_KIND_PATTERNS.get(kind)
            if pat is None:
                return self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "kind 仅允许 task、plan、verify、case、idea 或 issue。")
            if not pat.fullmatch(uid):
                return self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", f"无效的 {kind} ID：{uid!r}。")
            argv = ["--work", work, kind, "show", uid]
            if ver_raw:
                if kind not in ("case", "plan") or not ASCII_DIGITS_RE.fullmatch(ver_raw) or int(ver_raw) < 1:
                    return self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "version 须为正整数且仅支持 case/plan。")
                argv.extend(["--version", str(int(ver_raw))])
            rc, env = run_wf(self.server.repo_root, argv)
            if rc != 0 or not env.get("ok"):
                return self._send_wf(env)
            record = env.get("result")
            if kind == "plan" and isinstance(record, dict) and isinstance(record.get("dag_summary"), dict):
                record = dict(record, dag_summary=_enrich_plan_dag_summary(record["dag_summary"]))
            return self._send_json(HTTPStatus.OK, {"ok": True, "work": work, "kind": kind, "record": record})

        if route == "/api/records":
            work = self._require_work_qs(qs, fallback_default=True)
            kind = (qs.get("kind") or [""])[0]
            if not work:
                return
            if kind not in LIST_RECORD_KINDS:
                return self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "kind 仅允许 idea 或 issue。")
            rc, env = run_wf(self.server.repo_root, ["--work", work, kind, "list", "--limit", "100"])
            if rc != 0 or not env.get("ok"):
                return self._send_wf(env)
            return self._send_json(HTTPStatus.OK, {
                "ok": True, "work": work, "kind": kind,
                "items": (env.get("result") or {}).get("items") or [],
            })

        if route == "/api/feedback":
            work = self._require_work_qs(qs, fallback_default=True)
            if not work:
                return
            link = (qs.get("link") or [""])[0].strip()
            status_filter = (qs.get("status") or ["open"])[0].strip()
            if status_filter not in ("open", "all"):
                return self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "status 仅允许 open 或 all。")
            argv = ["--work", work, "feedback", "list", "--limit", "50"]
            if status_filter == "open":
                argv.extend(["--status", "open"])
            if link:
                if not RECORD_ID_RE.fullmatch(link):
                    return self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", f"无效的 link ID：{link!r}。")
                argv.extend(["--link", link])
            rc, env = run_wf(self.server.repo_root, argv)
            if rc != 0 or not env.get("ok"):
                return self._send_wf(env)
            items = (env.get("result") or {}).get("items") or []
            open_cnt = sum(1 for it in items if isinstance(it, dict) and it.get("status") == "open")
            return self._send_json(HTTPStatus.OK, {
                "ok": True, "work": work, "link": link or None,
                "status": status_filter, "open_count": open_cnt, "items": items,
            })

        self._err(HTTPStatus.NOT_FOUND, "NOT_FOUND", "未知路径。")

    def _read_action_json(self):
        if not hmac.compare_digest(self.headers.get("X-WF-Token") or "", self.server.csrf_token):
            self._err(HTTPStatus.FORBIDDEN, "FORBIDDEN", "缺少或无效的 X-WF-Token。", close=True)
            return None
        origin = self.headers.get("Origin")
        if origin is not None and not _origin_allowed(origin, self.server.server_port):
            self._err(HTTPStatus.FORBIDDEN, "FORBIDDEN", "拒绝跨源请求（Origin 校验失败）。", close=True)
            return None
        if (self.headers.get("Sec-Fetch-Site") or "").strip().lower() == "cross-site":
            self._err(HTTPStatus.FORBIDDEN, "FORBIDDEN", "拒绝跨站请求。", close=True)
            return None
        if self.headers.get_all("Transfer-Encoding"):
            self._err(HTTPStatus.NOT_IMPLEMENTED, "INVALID_INPUT", "不支持 Transfer-Encoding 请求头。", close=True)
            return None
        if (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() != "application/json":
            self._err(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "INVALID_INPUT", "Content-Type 必须为 application/json。", close=True)
            return None
        cl_headers = self.headers.get_all("Content-Length")
        if not cl_headers:
            self._err(HTTPStatus.LENGTH_REQUIRED, "INVALID_INPUT", "缺少 Content-Length 请求头。", close=True)
            return None
        if len(cl_headers) != 1 or not ASCII_DIGITS_RE.fullmatch(cl_headers[0].strip()):
            self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Content-Length 重复或非纯 ASCII 非负整数。", close=True)
            return None
        length = int(cl_headers[0].strip())
        if length > MAX_BODY_BYTES:
            self._err(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "PAYLOAD_TOO_LARGE",
                      f"请求体超过上限（{MAX_BODY_BYTES} bytes）。", close=True)
            return None
        raw = self.rfile.read(length)
        if len(raw) != length:
            self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "请求体未完整传输。", close=True)
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "请求体必须是合法 UTF-8 JSON 对象。", close=True)
            return None
        if not isinstance(data, dict):
            self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "请求体必须是 JSON 对象。", close=True)
            return None
        return data

    def do_POST(self):
        if self._validate_host(close_on_err=True) is None:
            return
        route = urlparse(self.path).path
        allowed = (
            "/api/action/feedback", "/api/action/feedback-archive",
            "/api/action/plan-confirm", "/api/action/task-signoff",
        )
        if route not in allowed:
            self._err(HTTPStatus.NOT_FOUND, "NOT_FOUND", "未知写接口。", close=True)
            return
        data = self._read_action_json()
        if data is None:
            return
        work = data.get("work")
        if not _valid_work(work):
            self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "work 参数无效。")
            return

        if route == "/api/action/feedback":
            if self._reject_extra_fields(data, ("work", "title", "body", "link")):
                return
            title = _valid_text(data.get("title"), max_len=256)
            body = _valid_text(data.get("body", ""), max_len=8000, allow_empty=True)
            if title is None or body is None:
                return self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "title 必填（<=256）且 body 不得超出长度限制。")
            argv = ["--work", work, "feedback", "record", f"--title={title}"]
            link = data.get("link")
            if link is not None and link != "":
                if not isinstance(link, str) or not RECORD_ID_RE.fullmatch(link.strip()):
                    return self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "link 须为合法受管记录 ID。")
                argv.append(f"--link={link.strip()}")
            stdin_obj = {"body": body} if body else None
            if stdin_obj is not None:
                argv.extend(["--input", "-"])
            return self._run_and_send_wf(argv, stdin_obj=stdin_obj)

        if route == "/api/action/feedback-archive":
            if self._reject_extra_fields(data, ("work", "id")):
                return
            fid = data.get("id")
            if not isinstance(fid, str) or not FB_ID_RE.fullmatch(fid):
                return self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "id 须为合法 FB-ID。")
            rc_show, show_env = run_wf(self.server.repo_root, ["--work", work, "feedback", "show", fid])
            if rc_show != 0 or not show_env.get("ok"):
                return self._send_wf(show_env)
            rev = (show_env.get("result") or {}).get("rev")
            if not _valid_rev(rev):
                return self._err(HTTPStatus.BAD_GATEWAY, "INVALID_OUTPUT", "无法读取批注当前修订号。")
            return self._run_and_send_wf(
                ["--work", work, "feedback", "archive", fid, "--rev", str(rev), f"--reason={FEEDBACK_ARCHIVE_REASON}"],
            )

        if route == "/api/action/task-signoff":
            if self._reject_extra_fields(data, ("work", "id", "rev", "digest")):
                return
            tid, rev, dig = data.get("id"), data.get("rev"), data.get("digest")
            if not isinstance(tid, str) or not TASK_ID_RE.fullmatch(tid):
                return self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "id 须为合法 TASK-ID。")
            if not _valid_rev(rev):
                return self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "rev 须为正整数。")
            if not isinstance(dig, str) or not DIGEST_RE.fullmatch(dig):
                return self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "digest 须为合法的非空十六进制摘要。")
            return self._run_and_send_wf(
                ["--work", work, "task", "signoff", tid, "--rev", str(rev), f"--digest={dig}"],
            )

        if self._reject_extra_fields(data, ("work", "id", "rev")):
            return
        pid, rev = data.get("id"), data.get("rev")
        if not isinstance(pid, str) or not PLAN_ID_RE.fullmatch(pid) or not _valid_rev(rev):
            return self._err(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "id 须为合法 PLAN-ID 且 rev 须为正整数。")
        self._run_and_send_wf(["--work", work, "plan", "confirm", pid, "--rev", str(rev)])


def build_parser():
    p = argparse.ArgumentParser(prog="wf ui", description="WorkHub Cockpit 本地驾驶舱 UI（纯标准库，仅监听本机 loopback）")
    p.add_argument("--host", default="127.0.0.1", help="监听地址（仅允许 loopback：127.0.0.1 / ::1 / localhost）")
    p.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765，0 为随机可用端口）")
    p.add_argument("--work", default="", help="默认选中的 Work 短名")
    p.add_argument("--repo-root", help="可选：Home Repo 根目录（默认自动定位）")
    p.add_argument("--no-open", action="store_true", help="启动后不自动打开浏览器")
    return p


def create_server(args):
    if not (0 <= args.port <= 65535):
        raise ValueError("端口必须在 0..65535 之间。")
    bound_host = _normalize_loopback_host(args.host)
    if args.work and not _valid_work(args.work):
        raise ValueError(f"无效的 --work 参数：{args.work!r}")
    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path(__file__).resolve().parents[1]
    if not (repo_root / "wf").is_file():
        raise ValueError(f"无效的 repo_root（缺少 wf）：{repo_root}")
    return CockpitServer((bound_host, args.port), repo_root=repo_root, default_work=args.work)


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        server = create_server(args)
    except (ValueError, OSError) as exc:
        print(json.dumps({"ok": False, "error": {"code": "INVALID_INPUT", "message": str(exc)}}, ensure_ascii=False), file=sys.stderr)
        return 2
    host_disp = f"[{server.bound_host}]" if ":" in server.bound_host else server.bound_host
    url = f"http://{host_disp}:{server.server_port}/"
    print(f"WorkHub Cockpit running at {url}", flush=True)
    if not args.no_open:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
