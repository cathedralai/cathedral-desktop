"""MCP server for Cathedral sealed computer-use desktops (stdio + remote Streamable HTTP).

Exposes core desktop tools for Claude Code, Codex, Cursor, and any MCP client:
  create, screenshot, click, type, key, scroll, run, delete
plus read-only helpers:
  receipts, viewer_url

Zero external runtime dependencies (JSON-RPC 2.0 over stdio or HTTP POST /mcp).
Security properties:
- Remote HTTP mode takes the caller's Cathedral API key per request via
  `Authorization: Bearer <key>` and isolates desktop sessions per SHA-256(key).
- API keys are never written to disk or logged.
- Tool descriptions state the honest trust boundary (viewer visibility and
  unreceipted manual VNC actions).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlparse

from .client import CathedralHTTPClient, SDK_VERSION, resolve_credentials
from .desktop import Desktop
from .models import TRUST_NOTICE_RECEIPTS, Screenshot

PROTOCOL_VERSION = "2025-03-26"

SERVER_INSTRUCTIONS = (
    "Cathedral sealed computer-use desktops run inside AMD SEV-SNP rooms. "
    "Guest-signed receipts cover create, exec (run), file, and desktop screenshot/input calls only. "
    "The live viewer uses a Cloudflare quick tunnel (or broker-relayed port 6080 when enabled): "
    "manual actions in the viewer are not receipted, and Cloudflare/the relay can see the viewer stream. "
    "Always delete desktops you create when done."
)

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "create",
        "description": (
            "Create a Cathedral sealed desktop (AMD SEV-SNP) and wait until ready. "
            "Every step taken via MCP receives a guest-signed receipt. "
            "Returns desktop_id (also stored as the active desktop for this session)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "size": {"type": "string", "default": "sealed-4x8"},
                "keep_alive": {"type": ["boolean", "null"], "default": None},
                "max_spend_usd": {"type": ["number", "string", "null"]},
                "network": {"type": "string", "enum": ["internet", "deny_all", "allowlist"], "default": "internet"},
                "lifetime_seconds": {"type": ["integer", "null"]},
                "labels": {"type": "object", "additionalProperties": {"type": "string"}},
            },
        },
    },
    {
        "name": "screenshot",
        "description": (
            "Capture a screenshot of the sealed desktop. Returns the image and its guest-signed receipt_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "desktop_id": {"type": "string", "description": "Optional if create was called in this session."},
                "format": {"type": "string", "enum": ["jpeg", "png"], "default": "jpeg"},
                "quality": {"type": "integer", "minimum": 1, "maximum": 100, "default": 75},
                "scale": {"type": "integer", "minimum": 10, "maximum": 100, "default": 80},
                "region": {"type": "string", "description": "Optional X,Y,W,H crop rectangle."},
            },
        },
    },
    {
        "name": "click",
        "description": (
            "Click at (x, y) on the sealed desktop (coordinates match the latest screenshot). "
            "Optionally captures a post-action screenshot in the same receipted call."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["x", "y"],
            "properties": {
                "desktop_id": {"type": "string"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "button": {"type": "string", "enum": ["left", "middle", "right"], "default": "left"},
                "count": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
                "modifiers": {"type": "array", "items": {"type": "string"}},
                "include_screenshot": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "type",
        "description": "Type literal text into the focused window on the sealed desktop (receipted).",
        "inputSchema": {
            "type": "object",
            "required": ["text"],
            "properties": {
                "desktop_id": {"type": "string"},
                "text": {"type": "string"},
                "delay_ms": {"type": "integer", "minimum": 0, "maximum": 200, "default": 12},
                "include_screenshot": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "key",
        "description": "Press a key or chord (e.g. 'Return', 'ctrl+l', 'Alt+F4') on the sealed desktop (receipted).",
        "inputSchema": {
            "type": "object",
            "required": ["key"],
            "properties": {
                "desktop_id": {"type": "string"},
                "key": {"type": "string"},
                "include_screenshot": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "scroll",
        "description": "Scroll at optional (x, y) in a direction ('up', 'down', 'left', 'right') (receipted).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "desktop_id": {"type": "string"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "direction": {"type": "string", "enum": ["up", "down", "left", "right"], "default": "down"},
                "amount": {"type": "integer", "minimum": 1, "maximum": 50, "default": 3},
                "include_screenshot": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "run",
        "description": "Run a shell string or argv list inside the sealed desktop via receipted exec.",
        "inputSchema": {
            "type": "object",
            "required": ["command"],
            "properties": {
                "desktop_id": {"type": "string"},
                "command": {"oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
                "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 45, "default": 45},
            },
        },
    },
    {
        "name": "delete",
        "description": "Delete a sealed desktop and confirm cleanup.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "desktop_id": {"type": "string"},
                "wait": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "receipts",
        "description": (
            "Return guest-signed receipt IDs for actions on this desktop, with optional remote chain verification. "
            "Covers exec, file, and desktop input/screenshot calls only (not manual VNC actions)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "desktop_id": {"type": "string"},
                "verify": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "viewer_url",
        "description": (
            "Return a live viewer URL for human inspection. Note: Cloudflare quick-tunnel links expose the screen "
            "to Cloudflare and grant full control to anyone with the URL; manual VNC input is not receipted."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "desktop_id": {"type": "string"},
                "ttl_seconds": {"type": "integer", "minimum": 60, "maximum": 3600, "default": 900},
            },
        },
    },
]


def _key_scope(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:24]


def _image_and_meta(meta: dict[str, Any], shot: Screenshot | None) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = [{"type": "text", "text": json.dumps(meta)}]
    if shot is not None:
        content.append({"type": "image", "data": shot.base64, "mimeType": shot.media_type})
    return content


class DesktopMCPHandler:
    """Stateless-key, per-caller-scoped MCP dispatcher for Cathedral sealed desktops."""

    def __init__(
        self,
        *,
        api_base: str | None = None,
        client_factory: Callable[[str], CathedralHTTPClient] | None = None,
    ) -> None:
        self._api_base = api_base
        self._client_factory = client_factory
        self._lock = threading.Lock()
        self._desktops: dict[tuple[str, str], Desktop] = {}
        self._active_id: dict[str, str] = {}

    def _make_client(self, api_key: str) -> CathedralHTTPClient:
        if self._client_factory is not None:
            return self._client_factory(api_key)
        return CathedralHTTPClient(api_key=api_key, api_base=self._api_base)

    def _get_desktop(self, api_key: str, desktop_id: str | None) -> Desktop:
        scope = _key_scope(api_key)
        with self._lock:
            did = desktop_id or self._active_id.get(scope)
            if not did:
                raise ValueError("No desktop_id supplied and no active desktop in this session. Call create first.")
            desktop = self._desktops.get((scope, did))
            if desktop is None:
                desktop = Desktop.connect(did, client=self._make_client(api_key))
                self._desktops[(scope, did)] = desktop
            return desktop

    def _call_tool(self, api_key: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
        scope = _key_scope(api_key)
        if name == "create":
            raw_keep_alive = args.get("keep_alive")
            keep_alive = raw_keep_alive if isinstance(raw_keep_alive, bool) else None
            desktop = Desktop.create(
                size=str(args.get("size") or "sealed-4x8"),
                keep_alive=keep_alive,
                max_spend_usd=args.get("max_spend_usd"),
                network=args.get("network") or "internet",
                lifetime_seconds=args.get("lifetime_seconds"),
                labels=args.get("labels"),
                client=self._make_client(api_key),
            )
            with self._lock:
                self._desktops[(scope, desktop.id)] = desktop
                self._active_id[scope] = desktop.id
            first = desktop._steps[0] if desktop._steps else None
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "desktop_id": desktop.id,
                                "state": "running",
                                "receipt_id": first.room_receipt_id if first else None,
                                "latency_ms": first.latency_ms if first else None,
                                "trust_notice": TRUST_NOTICE_RECEIPTS,
                            }
                        ),
                    }
                ]
            }

        desktop = self._get_desktop(api_key, args.get("desktop_id"))
        cs = desktop.last_screenshot_size

        if name == "screenshot":
            shot = desktop.screenshot(
                format=args.get("format") or "jpeg",
                quality=int(args.get("quality", 75)),
                scale=int(args.get("scale", 80)),
                region=args.get("region"),
            )
            return {
                "content": _image_and_meta(
                    {
                        "desktop_id": desktop.id,
                        "width": shot.width,
                        "height": shot.height,
                        "desktop_width": shot.desktop_width,
                        "desktop_height": shot.desktop_height,
                        "backend": shot.backend,
                        "duration_ms": shot.duration_ms,
                        "receipt_id": shot.receipt_id,
                        "receipt_url": shot.receipt_url,
                    },
                    shot,
                )
            }

        if name == "click":
            res = desktop.click(
                int(args["x"]),
                int(args["y"]),
                button=args.get("button") or "left",
                count=int(args.get("count", 1)),
                modifiers=args.get("modifiers"),
                coordinate_space=cs,
                include_screenshot=bool(args.get("include_screenshot", True)),
            )
            return {
                "content": _image_and_meta(
                    {
                        "desktop_id": desktop.id,
                        "ok": res.ok,
                        "actions_executed": res.actions_executed,
                        "backend": res.backend,
                        "duration_ms": res.duration_ms,
                        "receipt_id": res.receipt_id,
                        "receipt_url": res.receipt_url,
                    },
                    res.screenshot,
                )
            }

        if name == "type":
            res = desktop.type(
                str(args["text"]),
                delay_ms=int(args.get("delay_ms", 12)),
                include_screenshot=bool(args.get("include_screenshot", True)),
            )
            return {
                "content": _image_and_meta(
                    {
                        "desktop_id": desktop.id,
                        "ok": res.ok,
                        "actions_executed": res.actions_executed,
                        "backend": res.backend,
                        "duration_ms": res.duration_ms,
                        "receipt_id": res.receipt_id,
                        "receipt_url": res.receipt_url,
                    },
                    res.screenshot,
                )
            }

        if name == "key":
            res = desktop.key(
                str(args["key"]),
                include_screenshot=bool(args.get("include_screenshot", True)),
            )
            return {
                "content": _image_and_meta(
                    {
                        "desktop_id": desktop.id,
                        "ok": res.ok,
                        "actions_executed": res.actions_executed,
                        "backend": res.backend,
                        "duration_ms": res.duration_ms,
                        "receipt_id": res.receipt_id,
                        "receipt_url": res.receipt_url,
                    },
                    res.screenshot,
                )
            }

        if name == "scroll":
            res = desktop.scroll(
                x=int(args["x"]) if args.get("x") is not None else None,
                y=int(args["y"]) if args.get("y") is not None else None,
                direction=args.get("direction") or "down",
                amount=int(args.get("amount", 3)),
                coordinate_space=cs,
                include_screenshot=bool(args.get("include_screenshot", True)),
            )
            return {
                "content": _image_and_meta(
                    {
                        "desktop_id": desktop.id,
                        "ok": res.ok,
                        "actions_executed": res.actions_executed,
                        "backend": res.backend,
                        "duration_ms": res.duration_ms,
                        "receipt_id": res.receipt_id,
                        "receipt_url": res.receipt_url,
                    },
                    res.screenshot,
                )
            }

        if name == "run":
            res = desktop.run(
                args["command"],
                timeout_seconds=int(args.get("timeout_seconds", 45)),
            )
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "desktop_id": desktop.id,
                                "exit_code": res.exit_code,
                                "stdout": res.stdout,
                                "stderr": res.stderr,
                                "duration_ms": res.duration_ms,
                                "receipt_id": res.receipt_id,
                                "receipt_url": res.receipt_url,
                                "timed_out": res.timed_out,
                            }
                        ),
                    }
                ]
            }

        if name == "delete":
            out = desktop.delete(wait=bool(args.get("wait", True)))
            with self._lock:
                self._desktops.pop((scope, desktop.id), None)
                if self._active_id.get(scope) == desktop.id:
                    self._active_id.pop(scope, None)
            out["step_receipt_ids"] = [s.room_receipt_id for s in desktop._steps if s.room_receipt_id]
            return {"content": [{"type": "text", "text": json.dumps(out)}]}

        if name == "receipts":
            report = desktop.receipts(include_remote=True, verify=bool(args.get("verify", False)))
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "desktop_id": desktop.id,
                                "step_receipt_ids": report.step_receipt_ids,
                                "steps": [s.__dict__ for s in report.steps],
                                "remote_receipts": report.remote_receipts,
                                "verification": report.verification,
                                "trust_notice": report.trust_notice,
                            }
                        ),
                    }
                ]
            }

        if name == "viewer_url":
            link = desktop.viewer_url(ttl_seconds=int(args.get("ttl_seconds", 900)))
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "desktop_id": desktop.id,
                                "url": link.url,
                                "mode": link.mode,
                                "expires_at": link.expires_at,
                                "has_port_token": bool(link.port_token),
                                "port_token": link.port_token,
                                "trust_warning": link.trust_warning,
                            }
                        ),
                    }
                ]
            }

        raise ValueError(f"Unknown tool: {name}")

    def handle_jsonrpc(self, req: dict[str, Any], *, api_key: str | None) -> dict[str, Any] | None:
        """Process one MCP JSON-RPC 2.0 request and return a response dict (or None for notifications)."""
        req_id = req.get("id")
        method = str(req.get("method") or "")
        params = req.get("params") or {}

        if method == "notifications/initialized":
            return None
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "cathedral-computer-mcp", "version": SDK_VERSION},
                    "instructions": SERVER_INSTRUCTIONS,
                },
            }
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFINITIONS}}
        if method == "tools/call":
            if not api_key:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32001, "message": "Missing Cathedral API key (Authorization: Bearer <key>)."},
                }
            tool_name = str(params.get("name") or "")
            tool_args = dict(params.get("arguments") or {})
            try:
                result = self._call_tool(api_key, tool_name, tool_args)
                return {"jsonrpc": "2.0", "id": req_id, "result": result}
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                    },
                }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def run_stdio(handler: DesktopMCPHandler, *, api_key: str) -> int:
    """Run MCP server over newline-delimited JSON-RPC on stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        resp = handler.handle_jsonrpc(msg, api_key=api_key)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0


def build_http_server(
    handler: DesktopMCPHandler,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    fallback_api_key: str | None = None,
) -> ThreadingHTTPServer:
    """Create a Streamable HTTP MCP server serving POST /mcp and GET /healthz."""

    class _MCPHTTPHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            # Never log headers or API keys.
            return

        def _send_json(self, status: int, body: dict[str, Any] | None) -> None:
            raw = b"" if body is None else json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/healthz":
                self._send_json(200, {"ok": True, "server": "cathedral-computer-mcp", "version": SDK_VERSION})
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path not in ("/mcp", "/"):
                self._send_json(404, {"error": "not_found"})
                return
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                parsed_origin = urlparse(origin)
                if parsed_origin.scheme not in ("http", "https") or (parsed_origin.hostname or "").lower() not in (
                    "localhost",
                    "127.0.0.1",
                    "::1",
                ):
                    self._send_json(403, {"error": "origin_not_allowed"})
                    return
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json(415, {"error": "unsupported_media_type"})
                return
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > 4 * 1024 * 1024:
                self._send_json(400, {"error": "invalid_content_length"})
                return
            try:
                msg = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON"}})
                return

            auth = self.headers.get("Authorization") or ""
            bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            effective_key = bearer or fallback_api_key

            if msg.get("method") == "tools/call" and not effective_key:
                self._send_json(
                    401,
                    {
                        "jsonrpc": "2.0",
                        "id": msg.get("id"),
                        "error": {"code": -32001, "message": "Authorization: Bearer <cathedral_api_key> required."},
                    },
                )
                return

            resp = handler.handle_jsonrpc(msg, api_key=effective_key)
            if resp is None:
                self._send_json(202, None)
            else:
                self._send_json(200, resp)

    return ThreadingHTTPServer((host, port), _MCPHTTPHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cathedral sealed computer-use MCP server (stdio or HTTP).")
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="HTTP bind port (default: 8765)")
    parser.add_argument("--api-base", default=None, help="Override Cathedral API base URL")
    parser.add_argument(
        "--allow-env-key",
        action="store_true",
        help="In HTTP mode, allow falling back to CATHEDRAL_API_KEY env var when Authorization header is omitted.",
    )
    args = parser.parse_args(argv)

    if args.transport == "stdio":
        key, base = resolve_credentials(api_base=args.api_base)
        return run_stdio(DesktopMCPHandler(api_base=base), api_key=key)

    fallback_key: str | None = None
    base = args.api_base
    if args.allow_env_key:
        fallback_key, base = resolve_credentials(api_base=args.api_base)
    srv = build_http_server(
        DesktopMCPHandler(api_base=base),
        host=args.host,
        port=args.port,
        fallback_api_key=fallback_key,
    )
    print(f"cathedral-computer-mcp listening on http://{args.host}:{args.port}/mcp", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
