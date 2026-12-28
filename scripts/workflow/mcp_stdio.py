"""纯 Python 标准库实现的 MCP stdio JSON-RPC 2.0 传输层。

保证：
- stdout 仅输出单行 JSON-RPC 2.0 消息，启动后重定向全局 sys.stdout 到 sys.stderr 防意外污染；
- 严格区分 Request（带 id）与 Notification（无 id，不回包）；
- 支持协议版本协商（2024-11-05 / 2025-03-26 / 2025-06-18）。
"""
import json
import sys
import threading

SUPPORTED_PROTOCOL_VERSIONS = (
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
)
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[-1]


class ProtocolError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class McpServer:
    """无传输耦合的 MCP JSON-RPC 消息处理器（可复用于 stdio 或未来其他传输层）。"""

    def __init__(self, *, name, version, instructions, tool_specs, tool_handler):
        self.name = name
        self.version = version
        self.instructions = instructions
        self._tool_specs = list(tool_specs)
        self._tool_names = {t["name"] for t in self._tool_specs}
        self._tool_handler = tool_handler
        self.protocol_version = LATEST_PROTOCOL_VERSION
        self.initialized = False

    def handle_message(self, msg):
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return self._error(None, -32600, "Invalid JSON-RPC 2.0 request.")
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            return self._error(msg.get("id"), -32600, "Missing or invalid method.")
        has_id = "id" in msg
        req_id = msg.get("id")
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if not has_id:
                return None
            return self._error(req_id, -32602, "Params must be a JSON object.")

        # JSON-RPC Notification：不回复响应
        if not has_id:
            if method == "notifications/initialized":
                self.initialized = True
            return None

        try:
            result = self._dispatch(method, params)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except ProtocolError as exc:
            return self._error(req_id, exc.code, exc.message, exc.data)
        except Exception as exc:
            return self._error(req_id, -32603, f"Internal error: {exc}")

    def _dispatch(self, method, params):
        if method == "initialize":
            client_ver = params.get("protocolVersion")
            if isinstance(client_ver, str) and client_ver in SUPPORTED_PROTOCOL_VERSIONS:
                self.protocol_version = client_ver
            else:
                self.protocol_version = LATEST_PROTOCOL_VERSION
            return {
                "protocolVersion": self.protocol_version,
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": {
                    "name": self.name,
                    "version": self.version,
                },
                "instructions": self.instructions,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self._tool_specs}
        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments")
            if not isinstance(name, str) or not name:
                raise ProtocolError(-32602, "Missing tool name.")
            if name not in self._tool_names:
                raise ProtocolError(-32602, f"Unknown or disallowed tool: {name}")
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                raise ProtocolError(-32602, "Tool arguments must be a JSON object.")
            payload = self._tool_handler(name, arguments)
            is_error = not bool(payload.get("ok", False))
            text_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            out = {
                "content": [{"type": "text", "text": text_body}],
                "isError": is_error,
            }
            if self.protocol_version >= "2025-06-18":
                out["structuredContent"] = payload
            return out
        raise ProtocolError(-32601, f"Method not found: {method}")

    @staticmethod
    def _error(req_id, code, message, data=None):
        err = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": req_id, "error": err}


def serve_stdio(server, *, stdin=None, stdout=None, stderr=None):
    """运行单行 JSON-RPC 2.0 stdio 循环，并将 sys.stdout 隔离重定向到 stderr。"""
    in_stream = stdin if stdin is not None else sys.stdin
    proto_out = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr
    write_lock = threading.Lock()

    saved_stdout = sys.stdout
    if stdout is None:
        sys.stdout = err_stream

    def send(obj):
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
        with write_lock:
            proto_out.write(line)
            proto_out.flush()

    try:
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                send(McpServer._error(None, -32700, f"Parse error: {exc.msg}"))
                continue
            reply = server.handle_message(msg)
            if reply is not None:
                send(reply)
    except KeyboardInterrupt:
        return 0
    finally:
        if stdout is None:
            sys.stdout = saved_stdout
    return 0
