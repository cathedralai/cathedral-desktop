"""Tests for cathedral-computer MCP server (JSON-RPC + remote Streamable HTTP + auth isolation)."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from typing import Any

from cathedral_computer import CathedralHTTPClient, DesktopMCPHandler, build_http_server
from test_desktop import TEST_SANDBOX_ID, MockCathedralState, start_mock_server


def _post_mcp(
    url: str,
    payload: dict[str, Any],
    token: str | None = None,
    *,
    content_type: str = "application/json",
    origin: str | None = None,
) -> tuple[int, dict[str, Any]]:
    headers = {"Content-Type": content_type}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if origin is not None:
        headers["Origin"] = origin
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return int(exc.code), json.loads(exc.read().decode("utf-8"))


def test_mcp_http_full_tool_flow_and_auth_isolation():
    api_state = MockCathedralState(native_enabled=True, ports_enabled=False)
    api_srv, api_base = start_mock_server(api_state)

    handler = DesktopMCPHandler(
        api_base=api_base,
        client_factory=lambda k: CathedralHTTPClient(api_key=k, api_base=api_base),
    )
    mcp_srv = build_http_server(handler, host="127.0.0.1", port=0)
    t = threading.Thread(target=mcp_srv.serve_forever, daemon=True)
    t.start()
    mcp_url = f"http://127.0.0.1:{mcp_srv.server_address[1]}/mcp"

    try:
        # 1. initialize + tools/list work without auth and advertise exact required tools + honest trust text
        st, init_resp = _post_mcp(mcp_url, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert st == 200
        instructions = init_resp["result"]["instructions"]
        assert "Cloudflare" in instructions
        assert "not receipted" in instructions

        st, list_resp = _post_mcp(mcp_url, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert st == 200
        names = {tool["name"] for tool in list_resp["result"]["tools"]}
        assert {"create", "screenshot", "click", "type", "key", "scroll", "run", "delete", "receipts", "viewer_url"} <= names

        # 2. tools/call without Bearer token returns 401
        st, unauth = _post_mcp(mcp_url, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "create", "arguments": {}}})
        assert st == 401

        # 3. Full flow as user A (create -> screenshot -> click -> type -> key -> scroll -> run -> viewer_url -> receipts -> delete)
        st, r_create = _post_mcp(mcp_url, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "create", "arguments": {"size": "sealed-4x8"}}}, token="user-A-key")
        assert st == 200
        created = json.loads(r_create["result"]["content"][0]["text"])
        assert created["desktop_id"] == TEST_SANDBOX_ID

        # Isolation check: user B cannot implicitly use user A's active desktop
        st, r_iso = _post_mcp(mcp_url, {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "screenshot", "arguments": {}}}, token="user-B-key")
        assert st == 200
        assert r_iso["result"]["isError"] is True
        assert "No desktop_id supplied" in r_iso["result"]["content"][0]["text"]

        # User A drives all core tools using session active desktop
        for req_id, tool_name, tool_args in [
            (6, "screenshot", {"format": "png", "scale": 80}),
            (7, "click", {"x": 200, "y": 100}),
            (8, "type", {"text": "hello"}),
            (9, "key", {"key": "Return"}),
            (10, "scroll", {"direction": "down", "amount": 2}),
            (11, "run", {"command": ["echo", "ok"]}),
            (12, "viewer_url", {}),
            (13, "receipts", {"verify": True}),
            (14, "delete", {}),
        ]:
            st, resp = _post_mcp(
                mcp_url,
                {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": tool_name, "arguments": tool_args}},
                token="user-A-key",
            )
            assert st == 200
            assert not resp["result"].get("isError"), f"{tool_name} failed: {resp}"
            if tool_name in ("screenshot", "click", "type", "key", "scroll"):
                assert any(c.get("type") == "image" for c in resp["result"]["content"])
            if tool_name == "viewer_url":
                vmeta = json.loads(resp["result"]["content"][0]["text"])
                assert "Cloudflare sees the screen" in vmeta["trust_warning"]
    finally:
        mcp_srv.shutdown()
        api_srv.shutdown()


def test_mcp_http_rejects_cross_origin_and_non_json_even_with_env_key():
    api_state = MockCathedralState(native_enabled=True)
    api_srv, api_base = start_mock_server(api_state)
    handler = DesktopMCPHandler(
        api_base=api_base,
        client_factory=lambda k: CathedralHTTPClient(api_key=k, api_base=api_base),
    )
    mcp_srv = build_http_server(handler, host="127.0.0.1", port=0, fallback_api_key="env-key")
    t = threading.Thread(target=mcp_srv.serve_forever, daemon=True)
    t.start()
    mcp_url = f"http://127.0.0.1:{mcp_srv.server_address[1]}/mcp"
    try:
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "create", "arguments": {}}}
        st, body = _post_mcp(mcp_url, call, origin="https://evil.example")
        assert st == 403
        assert body["error"] == "origin_not_allowed"

        st, body = _post_mcp(mcp_url, call, content_type="text/plain")
        assert st == 415
        assert body["error"] == "unsupported_media_type"

        # Local origin + application/json succeeds.
        st, ok = _post_mcp(mcp_url, {"jsonrpc": "2.0", "id": 2, "method": "initialize"}, origin="http://127.0.0.1:3000")
        assert st == 200
        assert "protocolVersion" in ok["result"]
    finally:
        mcp_srv.shutdown()
        api_srv.shutdown()
