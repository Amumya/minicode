"""MCP（Model Context Protocol）客户端。

协议版本（截至 2026-11）：
* 2026-07-28：无 initialize 握手；每个请求在 _meta 中携带协议版本、客户端信息与能力，
  响应为 {result: {resultType: "complete", ...}}。
* 2025-11-25 及更早：先 initialize 握手 → notifications/initialized，
  之后可调用 tools/list 与 tools/call；响应无 resultType。
* 两代协议均为 JSON-RPC 2.0，stdio 传输按行分隔。

客户端策略：优先按现代版本发起请求，失败后按版本从新到旧回退。

安全边界：
* 配置中的 command 字段允许 MCP server 在本机执行任意代码，属于协议的固有信任边界。
* server 必须显式设置 "enabled": true；工具必须显式列入 "allow"；两者缺一不可，默认不放行。
* 本模块仅负责连接、列出工具与调用；权限判断由 tools/mcp.py 的适配器完成。
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from minicode import __version__

# 现代协议版本（无握手）
MODERN_VERSION = "2026-07-28"
# 旧版协议版本，从新到旧尝试
LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2024-11-05")

# 单个工具结果的字符上限：外部 server 输出不可控，与 bash 输出限制属于同类问题。
MAX_RESULT_CHARS = 20_000
# 启动/握手超时、单次请求超时
START_TIMEOUT = 15.0
REQUEST_TIMEOUT = 30.0
# stderr 最多留多少行用于报错
STDERR_LINES = 200

CONFIG_RELATIVE = Path(".minicode") / "mcp.json"


class McpError(RuntimeError):
    """连接/协议/调用层面的错误。message 要能直接给用户看。"""


# ------------------------------------------------------------------ 配置


@dataclass
class ServerConfig:
    name: str
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    enabled: bool = False          # 默认关：配置写错/忘记开不应该默默执行外部代码
    allow: list[str] = field(default_factory=list)   # 枚举白名单，默认拒绝未知工具
    timeout: float = REQUEST_TIMEOUT
    # 远端 MCP：Streamable HTTP 端点；与 command 二选一。
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    def is_remote(self) -> bool:
        return bool(self.url)

    def argv(self) -> list[str]:
        return [self.command, *self.args] if self.command else []

    def describe(self) -> str:
        return self.url if self.url else " ".join(self.argv())


def config_path(workspace: Path) -> Path:
    return Path(workspace) / CONFIG_RELATIVE


def load_servers(workspace: Path, path: Path | None = None) -> list[ServerConfig]:
    """读 `<workspace>/.minicode/mcp.json`（或显式指定的 path）。不存在返回空列表。"""
    path = Path(path) if path is not None else config_path(workspace)
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise McpError(f"读不了 MCP 配置 {path}：{exc}") from exc

    items = raw.get("servers") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        raise McpError(f"MCP 配置格式不对：{path} 里应有 servers 数组")

    servers: list[ServerConfig] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise McpError(f"servers[{index}] 不是对象")
        name = str(item.get("name", "")).strip()
        if not name:
            raise McpError(f"servers[{index}] 缺少 name")
        if name in seen:
            raise McpError(f"server 名字重复：{name}")
        seen.add(name)
        command = str(item.get("command", "")).strip()
        url = str(item.get("url", "")).strip()
        if not command and not url:
            raise McpError(f"server {name} 缺少 command 或 url")
        if command and url:
            raise McpError(f"server {name} 的 command 和 url 只能选一个")
        headers = item.get("headers") or {}
        if not isinstance(headers, dict):
            raise McpError(f"server {name} 的 headers 应该是对象")
        if url:
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise McpError(f"server {name} 的 url 必须是 http(s) 地址")
            if args := item.get("args"):
                raise McpError(f"server {name} 是远端 server，不能有 args")
            if item.get("env"):
                raise McpError(f"server {name} 是远端 server，不能有 env")
            if item.get("cwd"):
                raise McpError(f"server {name} 是远端 server，不能有 cwd")
        args = item.get("args") or []
        if not isinstance(args, list):
            raise McpError(f"server {name} 的 args 应该是数组")
        env = item.get("env") or {}
        if not isinstance(env, dict):
            raise McpError(f"server {name} 的 env 应该是对象")
        allow = item.get("allow") or []
        if not isinstance(allow, list):
            raise McpError(f"server {name} 的 allow 应该是数组")
        try:
            timeout = float(item.get("timeout", REQUEST_TIMEOUT))
        except (TypeError, ValueError):
            raise McpError(f"server {name} 的 timeout 不是数字") from None
        servers.append(ServerConfig(
            name=name,
            command=command,
            args=[str(a) for a in args],
            env={str(k): str(v) for k, v in env.items()},
            cwd=(str(item["cwd"]) if item.get("cwd") else None),
            enabled=bool(item.get("enabled", False)),
            allow=[str(t) for t in allow],
            timeout=timeout,
            url=url,
            headers={str(k): str(v) for k, v in headers.items()},
        ))
    return servers


# ------------------------------------------------------------------ 结果渲染


def render_tool_result(result: dict) -> tuple[str, bool]:
    """把 tools/call 的 result 变成 (给模型看的文本, 是否错误)。"""
    is_error = result.get("isError") is True
    parts: list[str] = []
    for item in result.get("content") or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text":
            parts.append(str(item.get("text", "")))
        elif kind == "image":
            parts.append(f"[图片 {item.get('mimeType', '?')}，已省略]")
        elif kind == "audio":
            parts.append(f"[音频 {item.get('mimeType', '?')}，已省略]")
        elif kind == "resource":
            res = item.get("resource") or {}
            parts.append(f"[资源 {res.get('uri', '?')}]")
        else:
            parts.append(f"[{kind or '未知内容'}]")
    structured = result.get("structuredContent")
    if structured is not None and not parts:
        parts.append(json.dumps(structured, ensure_ascii=False))
    text = "\n".join(p for p in parts if p)
    if not text:
        text = "（server 返回了空内容）"
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + f"\n…[截断，原始长度 {len(text)} 字符]"
    return text, is_error


def _supported_versions_from_error(error: dict) -> list[str]:
    """从 UnsupportedProtocolVersionError（code -32022）里尽量抠出支持的版本列表。"""
    data = error.get("data")
    found: list[str] = []

    def walk(node) -> None:
        if isinstance(node, str):
            if len(node) >= 8 and node[:4].isdigit() and node.count("-") >= 2:
                found.append(node)
        elif isinstance(node, list):
            for child in node:
                walk(child)
        elif isinstance(node, dict):
            for value in node.values():
                walk(value)

    walk(data)
    return found


# ------------------------------------------------------------------ 客户端


class McpClient:
    """一个 MCP server 子进程 + 一条请求/响应通道。"""

    def __init__(self, config: ServerConfig, cwd: Path | None = None) -> None:
        self.config = config
        self.cwd = cwd
        self.proc: subprocess.Popen | None = None
        self.mode = ""              # "modern" / "legacy"
        self.protocol_version = ""
        self.server_info: dict = {}
        self._queue: "queue.Queue[dict]" = queue.Queue()
        self._stderr: list[str] = []
        self._stderr_lock = threading.Lock()
        self._next_id = 1
        self._eof = threading.Event()
        self._threads: list[threading.Thread] = []
        self._remote = config.is_remote()
        self._started = False
        self._session_id = ""
        self.startup_ms = 0.0
        self.last_call_ms = 0.0

    # ---------------------------------------------------------------- 生命周期

    def start(self) -> None:
        if self._started:
            return
        if self._remote:
            self._started = True
            self.mode = "modern"
            self.protocol_version = MODERN_VERSION
            started = time.perf_counter()
            try:
                self._handshake()
            finally:
                self.startup_ms = round((time.perf_counter() - started) * 1000, 1)
            return
        # 子进程是独立 Python：Windows 管道默认 gbk，显式注入 UTF-8
        env = {**os.environ, **(self.config.env or {})}
        if os.name == "nt":
            env.setdefault("PYTHONIOENCODING", "utf-8")
            env.setdefault("PYTHONUTF8", "1")
        cwd = self.config.cwd or (str(self.cwd) if self.cwd else None)
        popen_kwargs: dict = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
            "env": env,
            "cwd": cwd,
        }
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        try:
            self.proc = subprocess.Popen(self.config.argv(), **popen_kwargs)
        except FileNotFoundError as exc:
            raise McpError(f"起不来 server {self.config.name}：找不到 {self.config.command}") from exc
        except OSError as exc:
            raise McpError(f"起不来 server {self.config.name}：{exc}") from exc

        self._threads = [
            threading.Thread(target=self._read_stdout, name=f"mcp-out-{self.config.name}", daemon=True),
            threading.Thread(target=self._read_stderr, name=f"mcp-err-{self.config.name}", daemon=True),
        ]
        for thread in self._threads:
            thread.start()
        self._started = True
        started = time.perf_counter()
        try:
            self._handshake()
        finally:
            self.startup_ms = round((time.perf_counter() - started) * 1000, 1)

    def close(self) -> None:
        if self._remote:
            self._close_http_session()
            self._started = False
            return
        proc = self.proc
        self.proc = None
        self._started = False
        if proc is None:
            return
        self._eof.set()
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        _kill_process_tree(proc)
        for thread in self._threads:
            thread.join(timeout=2)
        self._threads = []

    # ---------------------------------------------------------------- 读线程

    def _read_stdout(self) -> None:
        proc = self.proc
        assert proc is not None and proc.stdout is not None
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    # server 往 stdout 打日志是常见毛病：不崩，记下来给诊断用
                    self._note_diagnostic(line)
                    continue
                if isinstance(message, dict):
                    self._queue.put(message)
        except (OSError, ValueError):
            pass
        finally:
            self._eof.set()

    def _read_stderr(self) -> None:
        proc = self.proc
        assert proc is not None and proc.stderr is not None
        try:
            for line in proc.stderr:
                self._note_diagnostic(line.rstrip())
        except (OSError, ValueError):
            pass

    def _note_diagnostic(self, line: str) -> None:
        with self._stderr_lock:
            self._stderr.append(line)
            if len(self._stderr) > STDERR_LINES:
                del self._stderr[: len(self._stderr) - STDERR_LINES]

    def stderr_tail(self, lines: int = 12) -> str:
        with self._stderr_lock:
            return "\n".join(self._stderr[-lines:])

    # ---------------------------------------------------------------- 请求/响应

    def _write(self, message: dict) -> None:
        if self._remote:
            self._http_request(message, timeout=self.config.timeout)
            return
        proc = self.proc
        if proc is None or proc.stdin is None:
            raise McpError(f"server {self.config.name} 没有在运行")
        try:
            proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except OSError as exc:
            raise McpError(f"给 server {self.config.name} 写请求失败：{exc}") from exc

    def _meta(self) -> dict:
        return {
            "io.modelcontextprotocol/protocolVersion": MODERN_VERSION,
            "io.modelcontextprotocol/clientInfo": {"name": "minicode", "version": __version__},
            "io.modelcontextprotocol/clientCapabilities": {},
        }

    def _request(self, method: str, params: dict | None = None, timeout: float | None = None) -> dict:
        """发一个请求并等对应 id 的响应。返回 result；错误抛 McpError。"""
        request_id = self._next_id
        self._next_id += 1
        message: dict = {"jsonrpc": "2.0", "id": request_id, "method": method}
        payload = dict(params or {})
        if self.mode == "modern":
            payload["_meta"] = self._meta()
        if payload:
            message["params"] = payload
        if self._remote:
            return self._http_request(message, timeout=timeout or self.config.timeout)
        self._write(message)

        deadline = time.perf_counter() + (timeout or self.config.timeout)
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise McpError(f"server {self.config.name} 在 {timeout or self.config.timeout:.0f}s 内没回应 {method}")
            try:
                incoming = self._queue.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                if self._eof.is_set() and self.proc is not None and self.proc.poll() is not None:
                    raise McpError(self._died_message(method))
                continue
            if incoming.get("id") != request_id:
                # 通知（无 id）或者已经超时请求的迟到响应：丢掉
                continue
            if "error" in incoming:
                error = incoming.get("error") or {}
                raise _McpResponseError(error, method, self.config.name)
            result = incoming.get("result")
            if not isinstance(result, dict):
                raise McpError(f"server {self.config.name} 对 {method} 返回了非法结果：{incoming!r}"[:300])
            return result

    # ---------------------------------------------------------------- HTTP 传输

    def _http_headers(self, message: dict | None = None) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": f"minicode/{__version__}",
        }
        headers.update(self.config.headers)
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        method = (message or {}).get("method")
        if method:
            # GitHub 等远端实现要求把 JSON-RPC method 也放进协议头。
            if method != "initialize":
                headers["Mcp-Method"] = str(method)
            if method == "tools/call":
                name = ((message or {}).get("params") or {}).get("name")
                if name:
                    headers["Mcp-Name"] = str(name)
        return headers

    def _http_request(self, message: dict, timeout: float | None = None) -> dict | None:
        """向远端 MCP 发一个 JSON-RPC 请求，处理 JSON / SSE 两种响应。"""
        request_id = message.get("id")
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")
        headers = self._http_headers(message)
        if message.get("method") == "initialize":
            # initialize 本身就是协商版本，不能提前声明新版协议头。
            headers.pop("MCP-Protocol-Version", None)
        request = urllib.request.Request(
            self.config.url,
            data=body,
            headers=headers,
            method="POST",
        )
        wait = timeout or self.config.timeout
        try:
            with urllib.request.urlopen(request, timeout=wait) as response:
                sid = response.headers.get("Mcp-Session-Id")
                if sid:
                    self._session_id = sid
                content_type = (response.headers.get("Content-Type") or "").lower()
                if request_id is None:
                    response.read()
                    return None
                if "text/event-stream" in content_type:
                    return self._read_sse_response(response, request_id, wait)
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            text = raw.decode("utf-8", "replace").strip()
            try:
                payload = json.loads(text)
            except ValueError:
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
                raise _McpResponseError(payload["error"], str(message.get("method")), self.config.name) from exc
            self._note_diagnostic(f"HTTP {exc.code}: {text[:400]}")
            raise McpError(
                f"远端 MCP {self.config.name} 返回 HTTP {exc.code}: {text[:300] or exc.reason}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise McpError(f"连接远端 MCP {self.config.name} 失败：{exc}") from exc

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            self._note_diagnostic(f"非 JSON 响应：{raw[:300]!r}")
            raise McpError(f"远端 MCP {self.config.name} 返回了非 JSON 响应") from exc
        return self._pick_response(payload, request_id, str(message.get("method")))

    def _read_sse_response(self, response, request_id: int, timeout: float) -> dict:
        """读取 Streamable HTTP 的 SSE 响应，直到拿到对应 id 的 JSON-RPC 消息。"""
        deadline = time.monotonic() + timeout
        data_lines: list[str] = []
        for raw_line in response:
            if time.monotonic() > deadline:
                raise McpError(f"远端 MCP {self.config.name} 的 SSE 响应超时")
            line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
            if line == "":
                if not data_lines:
                    continue
                payload_text = "\n".join(data_lines)
                data_lines = []
                try:
                    payload = json.loads(payload_text)
                except ValueError:
                    continue
                if isinstance(payload, dict) and payload.get("id") == request_id:
                    return self._pick_response(payload, request_id, "SSE")
                continue
            if line.startswith(":"):
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        raise McpError(f"远端 MCP {self.config.name} 的 SSE 没有返回请求 {request_id} 的结果")

    def _pick_response(self, payload, request_id: int, method: str) -> dict:
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict) and item.get("id") == request_id:
                    payload = item
                    break
        if not isinstance(payload, dict):
            raise McpError(f"远端 MCP {self.config.name} 对 {method} 返回了非法响应")
        if "error" in payload:
            raise _McpResponseError(payload.get("error") or {}, method, self.config.name)
        result = payload.get("result")
        if not isinstance(result, dict):
            raise McpError(f"远端 MCP {self.config.name} 对 {method} 返回了非法结果")
        return result

    def _close_http_session(self) -> None:
        if not self._session_id:
            return
        request = urllib.request.Request(
            self.config.url,
            headers=self._http_headers(),
            method="DELETE",
        )
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                response.read()
        except Exception:  # noqa: BLE001 - 关闭失败不影响主流程
            pass
        self._session_id = ""

    # ---------------------------------------------------------------- 进程收尾

    def _died_message(self, method: str) -> str:
        tail = self.stderr_tail()
        code = self.proc.returncode if self.proc is not None else None
        message = f"server {self.config.name} 在 {method} 期间退出（退出码 {code}）"
        if tail:
            message += f"；stderr 末尾：\n{tail}"
        return message

    # ---------------------------------------------------------------- 握手

    def _handshake(self) -> None:
        # 1) 现代协议：直接 tools/list，带 _meta。成功就没有握手。
        self.mode = "modern"
        self.protocol_version = MODERN_VERSION
        try:
            result = self._request("tools/list", {}, timeout=START_TIMEOUT)
        except _McpResponseError as exc:
            supported = _supported_versions_from_error(exc.error)
            legacy = [v for v in supported if v in LEGACY_VERSIONS]
            self._queue = queue.Queue()   # 丢掉可能残留的响应
            if not self._legacy_handshake(legacy):
                raise McpError(
                    f"server {self.config.name} 既不认现代协议 {MODERN_VERSION}，"
                    f"旧版握手也失败（它支持的版本：{', '.join(supported) or '未知'}）"
                ) from exc
            self._tools_cache = []
            return
        except McpError:
            # 连接层面失败（server 直接退出/没反应）：也试一次旧版
            self._queue = queue.Queue()
            if not self._legacy_handshake([]):
                raise
            self._tools_cache = []
            return
        self._tools_cache = list(result.get("tools") or [])

    def _legacy_handshake(self, preferred: list[str]) -> bool:
        candidates = list(dict.fromkeys([*preferred, *LEGACY_VERSIONS]))
        errors: list[str] = []
        # 关键：initialize 不能携带现代 _meta；先切到 legacy 再发请求。
        self.mode = "legacy"
        for version in candidates:
            try:
                result = self._request(
                    "initialize",
                    {
                        "protocolVersion": version,
                        "capabilities": {},
                        "clientInfo": {"name": "minicode", "version": __version__},
                    },
                    timeout=START_TIMEOUT,
                )
            except (McpError, _McpResponseError) as exc:
                errors.append(f"{version}: {exc}")
                continue
            self.mode = "legacy"
            self.protocol_version = str(result.get("protocolVersion") or version)
            self.server_info = result.get("serverInfo") or {}
            caps = result.get("capabilities") or {}
            if "tools" not in caps:
                raise McpError(f"server {self.config.name} 的旧版握手没声明 tools 能力：{caps!r}"[:300])
            try:
                self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})
            except McpError:
                pass
            self._tools_cache = []
            return True
        self.mode = "modern"
        self._legacy_errors = errors
        return False

    def _ensure_started(self) -> None:
        if not self._started:
            self.start()

    # ---------------------------------------------------------------- 能力

    def list_tools(self) -> list[dict]:
        self._ensure_started()
        if self.mode == "modern":
            result = self._request("tools/list", {})
            return list(result.get("tools") or [])
        cached = getattr(self, "_tools_cache", None)
        if cached:
            return list(cached)
        result = self._request("tools/list", {})
        self._tools_cache = list(result.get("tools") or [])
        return list(self._tools_cache)

    def call_tool(self, name: str, arguments: dict | None = None) -> tuple[str, bool, float]:
        """调一个工具。返回 (文本, 是否错误, 耗时毫秒)。"""
        self._ensure_started()
        started = time.perf_counter()
        result = self._request(
            "tools/call",
            {"name": name, "arguments": dict(arguments or {})},
        )
        self.last_call_ms = round((time.perf_counter() - started) * 1000, 1)
        result_type = result.get("resultType", "complete")
        if result_type != "complete":
            raise McpError(
                f"MCP 工具 {name} 返回了 {result_type}（需要客户端补充输入，暂不支持）"
            )
        text, is_error = render_tool_result(result)
        return text, is_error, self.last_call_ms


class _McpResponseError(McpError):
    """server 明确回了一个 JSON-RPC error。"""

    def __init__(self, error: dict, method: str, server: str) -> None:
        self.error = error
        code = error.get("code")
        message = error.get("message", "")
        super().__init__(f"server {server} 对 {method} 返回错误 [{code}] {message}"[:500])


# ------------------------------------------------------------------ 进程收尾


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """连同子进程一起杀掉（和 bash 工具踩过同一个坑：只杀父进程会留孤儿）。"""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, timeout=10,
            )
            return
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            import signal

            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except (OSError, ProcessLookupError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def find_command(command: str) -> str | None:
    """`minicode mcp check` 用：确认命令找得到。"""
    if Path(command).exists():
        return command
    return shutil.which(command)
