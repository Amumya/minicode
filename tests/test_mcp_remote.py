"""远端 MCP（Streamable HTTP）传输测试；不依赖外网。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from minicode.mcp import McpClient, McpError, ServerConfig, load_servers
from minicode.tools.mcp import McpSession


class RemoteState:
    def __init__(self, mode: str = "json") -> None:
        self.mode = mode
        self.initialized = False
        self.session = "sess-001"
        self.requests: list[dict] = []
        self.headers: list[dict] = []


def make_handler(state: RemoteState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # silence test server
            pass

        def _send(self, status: int, payload: dict | None = None,
                  content_type: str = "application/json", extra: dict | None = None):
            body = b"" if payload is None else json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            state.requests.append(data)
            state.headers.append(dict(self.headers))
            request_id = data.get("id")
            method = data.get("method", "")
            extra = {"Mcp-Session-Id": state.session}
            if state.mode == "error":
                self._send(401, {"error": "unauthorized"}, extra=extra)
                return
            # 模拟 GitHub：非 initialize 的请求必须带协议头
            if method != "initialize" and self.headers.get("Mcp-Method") != method:
                self._send(200, {"jsonrpc": "2.0", "id": request_id,
                                 "error": {"code": -32020,
                                           "message": "missing Mcp-Method header"}}, extra=extra)
                return
            if method == "tools/call" and not self.headers.get("Mcp-Name"):
                self._send(200, {"jsonrpc": "2.0", "id": request_id,
                                 "error": {"code": -32020,
                                           "message": "missing Mcp-Name header"}}, extra=extra)
                return

            if request_id is None:
                self._send(202, None, extra=extra)
                return

            def response(result: dict):
                payload = {"jsonrpc": "2.0", "id": request_id, "result": result}
                if state.mode == "sse":
                    body = (
                        "event: message\n"
                        f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Mcp-Session-Id", state.session)
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self._send(200, payload, extra=extra)

            if method == "tools/list":
                if state.mode == "legacy" and not state.initialized:
                    self._send(200, {
                        "jsonrpc": "2.0", "id": request_id,
                        "error": {
                            "code": -32022,
                            "message": "unsupported protocol",
                            "data": {"supported": ["2025-11-25"]},
                        },
                    }, extra=extra)
                    return
                response({"tools": [{
                    "name": "echo",
                    "description": "回显",
                    "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
                }]})
                return
            if method == "initialize":
                state.initialized = True
                response({
                    "protocolVersion": "2025-11-25",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "remote-fixture", "version": "1"},
                })
                return
            if method == "tools/call":
                response({"content": [{"type": "text", "text": "remote-ok"}], "isError": False})
                return
            self._send(200, {
                "jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32601, "message": "method not found"},
            }, extra=extra)

        def do_DELETE(self):
            self._send(200, {"deleted": True})

    return Handler


@pytest.fixture()
def remote_server():
    state = RemoteState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, f"http://127.0.0.1:{server.server_port}/mcp"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_remote_json_roundtrip_and_session(remote_server):
    state, url = remote_server
    client = McpClient(ServerConfig(
        name="remote", url=url, enabled=True, allow=["echo"],
        headers={"Authorization": "Bearer test"}, timeout=3,
    ))
    try:
        client.start()
        tools = client.list_tools()
        text, is_error, _ms = client.call_tool("echo", {"text": "hi"})
        assert [t["name"] for t in tools] == ["echo"]
        assert text == "remote-ok"
        assert not is_error
        assert client.mode == "modern"
        # 第一次响应带回 session；后续请求必须继续携带
        assert any(h.get("Mcp-Session-Id") == state.session for h in state.headers)
        assert all(h.get("Authorization") == "Bearer test" for h in state.headers)
    finally:
        client.close()


def test_remote_legacy_initialize_fallback(remote_server):
    state, url = remote_server
    state.mode = "legacy"
    client = McpClient(ServerConfig(name="remote-old", url=url, enabled=True,
                                    allow=["echo"], timeout=3))
    try:
        client.start()
        assert client.mode == "legacy"
        assert client.protocol_version == "2025-11-25"
        assert client.list_tools()[0]["name"] == "echo"
        assert state.initialized is True
    finally:
        client.close()


def test_remote_sse_response(remote_server):
    state, url = remote_server
    state.mode = "sse"
    client = McpClient(ServerConfig(name="remote-sse", url=url, enabled=True,
                                    allow=["echo"], timeout=3))
    try:
        client.start()
        assert client.list_tools()[0]["name"] == "echo"
        assert client.call_tool("echo", {"text": "x"})[0] == "remote-ok"
    finally:
        client.close()


def test_remote_http_error_is_readable(remote_server):
    state, url = remote_server
    state.mode = "error"
    client = McpClient(ServerConfig(name="bad", url=url, enabled=True,
                                    allow=["echo"], timeout=1))
    with pytest.raises(McpError) as exc:
        client.start()
    assert "bad" in str(exc.value)


def test_remote_config_parsing(tmp_path):
    path = tmp_path / ".minicode" / "mcp.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"servers": [{
        "name": "remote",
        "url": "https://example.com/mcp",
        "headers": {"Authorization": "Bearer x"},
        "enabled": True,
        "allow": ["echo"],
    }]}), encoding="utf-8")
    config = load_servers(tmp_path)[0]
    assert config.is_remote()
    assert config.describe() == "https://example.com/mcp"
    assert config.headers["Authorization"] == "Bearer x"


def test_remote_config_rejects_command_and_url(tmp_path):
    path = tmp_path / ".minicode" / "mcp.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"servers": [{
        "name": "remote", "command": "npx", "url": "https://example.com/mcp",
    }]}), encoding="utf-8")
    with pytest.raises(McpError):
        load_servers(tmp_path)


def test_allow_star_registers_all_remote_tools(remote_server, tmp_path):
    state, url = remote_server
    session = McpSession().connect(
        [ServerConfig(name="remote", url=url, enabled=True, allow=["*"], timeout=3)],
        tmp_path,
    )
    try:
        assert [tool.tool for tool in session.tools] == ["echo"]
        assert session.report["servers"][0]["tools_not_allowed"] == []
        assert any("allow=[\"*\"]" in w for w in session.report["warnings"])
        result = session.tools[0].run({"text": "x"}, tmp_path)
        assert result.exit_code == 0
        assert "remote-ok" in result.content
    finally:
        session.close()
