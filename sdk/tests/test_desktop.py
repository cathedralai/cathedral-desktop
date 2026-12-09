"""Unit and local-HTTP integration tests for cathedral_computer.Desktop."""

from __future__ import annotations

import base64
import json
import os
import stat
import struct
import subprocess
import sys
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from cathedral_computer import (
    TRUST_NOTICE_RECEIPTS,
    TRUST_NOTICE_VIEWER_PORT,
    TRUST_NOTICE_VIEWER_TUNNEL,
    CathedralHTTPClient,
    Desktop,
    DesktopAuthError,
    DesktopInputUncertainError,
    DesktopNotReadyError,
    DesktopSoldOutError,
)
from cathedral_computer.desktop import _EXEC_FALLBACK_HELPER

TEST_SANDBOX_ID = "00000000-0000-4000-8000-000000000001"


def make_tiny_png(width: int = 16, height: int = 10) -> bytes:
    """Build a valid minimal RGB PNG with the given dimensions."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + (b"\x10\x20\x30" * width) for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


TINY_PNG = make_tiny_png(1024, 640)


class MockCathedralState:
    def __init__(self, *, native_enabled: bool = True, ports_enabled: bool = True) -> None:
        self.native_enabled = native_enabled
        self.ports_enabled = ports_enabled
        self.fail_input_partial = False
        self.fail_template_start = False
        self.sold_out = False
        self.requests: list[dict[str, Any]] = []
        self.poll_count = 0
        self.receipt_seq = 0

    def next_receipt(self) -> tuple[str, str]:
        self.receipt_seq += 1
        rid = f"rcpt-{self.receipt_seq:04d}"
        return rid, f"/v1/receipts/{rid}"


def start_mock_server(state: MockCathedralState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send(self, status: int, body: bytes, ctype: str = "application/json", headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or "0")
            return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}

        def _record(self, body: Any = None) -> None:
            state.requests.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "ua": self.headers.get("User-Agent"),
                    "auth": self.headers.get("Authorization"),
                    "idem": self.headers.get("Idempotency-Key"),
                    "body": body,
                }
            )

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            self._record()
            if parsed.path == f"/v1/sandboxes/{TEST_SANDBOX_ID}":
                state.poll_count += 1
                if state.fail_template_start:
                    self._send(200, json.dumps({"id": TEST_SANDBOX_ID, "state": "running", "template_start": {"state": "failed"}, "retry_after_s": 0}).encode())
                elif state.poll_count == 1:
                    self._send(200, json.dumps({"id": TEST_SANDBOX_ID, "state": "running", "template_start": {"state": "starting"}, "retry_after_s": 0}).encode())
                else:
                    self._send(200, json.dumps({"id": TEST_SANDBOX_ID, "state": "running", "template_start": {"state": "started"}, "create_receipt_id": "rcpt-create"}).encode())
                return
            if parsed.path == f"/v1/sandboxes/{TEST_SANDBOX_ID}/desktop/screenshot":
                if not state.native_enabled:
                    self._send(503, json.dumps({"detail": {"error": "desktop_control_not_enabled", "input_sent": False, "message": "disabled"}}).encode())
                    return
                rid, rurl = state.next_receipt()
                qs = parse_qs(parsed.query)
                scale = int(qs.get("scale", ["80"])[0])
                self._send(
                    200,
                    TINY_PNG,
                    ctype="image/png",
                    headers={
                        "X-Desktop-Width": "1024",
                        "X-Desktop-Height": "640",
                        "X-Desktop-Native-Width": "1280",
                        "X-Desktop-Native-Height": "800",
                        "X-Desktop-Scale": str(scale),
                        "X-Desktop-Backend": "x11",
                        "X-Desktop-Duration-Ms": "42",
                        "X-Room-Receipt-Id": rid,
                        "X-Room-Receipt-Url": rurl,
                    },
                )
                return
            if parsed.path == f"/v1/sandboxes/{TEST_SANDBOX_ID}/receipts":
                self._send(200, json.dumps({"receipts": [{"n": 1, "event": "create"}]}).encode())
                return
            if parsed.path == f"/v1/sandboxes/{TEST_SANDBOX_ID}/receipts/verify":
                self._send(200, json.dumps({"ok": True, "verified_count": state.receipt_seq + 1}).encode())
                return
            self._send(404, json.dumps({"error": "not_found"}).encode())

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            body = self._read_json()
            self._record(body)
            if parsed.path == "/v1/sandboxes":
                if state.sold_out:
                    self._send(503, json.dumps({"detail": {"error": "sealed_pool_sold_out", "sold_out": True, "message": "sold out"}}).encode())
                    return
                self._send(202, json.dumps({"id": TEST_SANDBOX_ID, "state": "creating", "retry_after_s": 0}).encode())
                return
            if parsed.path == f"/v1/sandboxes/{TEST_SANDBOX_ID}/desktop/input":
                if not state.native_enabled:
                    self._send(503, json.dumps({"detail": {"error": "desktop_control_not_enabled", "input_sent": False, "message": "disabled"}}).encode())
                    return
                if state.fail_input_partial:
                    self._send(502, json.dumps({"detail": {"error": "desktop_input_failed", "input_sent": True, "actions_executed": 1, "message": "xdotool died"}}).encode())
                    return
                rid, rurl = state.next_receipt()
                resp: dict[str, Any] = {
                    "ok": True,
                    "backend": "x11",
                    "actions_executed": len(body.get("actions") or []),
                    "duration_ms": 55,
                    "desktop_width": 1280,
                    "desktop_height": 800,
                    "cursor": {"x": 512, "y": 320},
                    "room_receipt_id": rid,
                    "room_receipt_url": rurl,
                }
                if body.get("include_screenshot"):
                    resp["screenshot"] = {
                        "format": "png",
                        "media_type": "image/png",
                        "width": 1024,
                        "height": 640,
                        "scale": body.get("screenshot_scale", 80),
                        "data_base64": base64.b64encode(TINY_PNG).decode("ascii"),
                    }
                self._send(200, json.dumps(resp).encode())
                return
            if parsed.path == f"/v1/sandboxes/{TEST_SANDBOX_ID}/exec":
                rid, rurl = state.next_receipt()
                cmd = body.get("command")
                if cmd == ["cat", "/work/desktop-url.txt"]:
                    self._send(200, json.dumps({
                        "exit_code": 0,
                        "stdout": "https://demo-room.trycloudflare.com/#p=secretpass&room=sb-1\n",
                        "stderr": "",
                        "duration_ms": 20,
                        "room_receipt_id": rid,
                        "room_receipt_url": rurl,
                    }).encode())
                    return
                if isinstance(cmd, list) and cmd[:2] == ["python3", "-c"]:
                    payload = json.loads(body.get("stdin") or "{}")
                    if payload.get("mode") == "screenshot":
                        out = {
                            "ok": True,
                            "backend": "x11",
                            "format": "png",
                            "media_type": "image/png",
                            "width": 1024,
                            "height": 640,
                            "desktop_width": 1280,
                            "desktop_height": 800,
                            "scale": payload.get("scale", 80),
                            "duration_ms": 60,
                            "data_base64": base64.b64encode(TINY_PNG).decode("ascii"),
                        }
                    else:
                        out = {
                            "ok": True,
                            "backend": "x11",
                            "actions_executed": len(payload.get("actions") or []),
                            "duration_ms": 70,
                            "desktop_width": 1280,
                            "desktop_height": 800,
                            "cursor": {"x": 640, "y": 400},
                            "screenshot": (
                                {
                                    "format": "png",
                                    "media_type": "image/png",
                                    "width": 1024,
                                    "height": 640,
                                    "scale": payload.get("screenshot_scale", 80),
                                    "data_base64": base64.b64encode(TINY_PNG).decode("ascii"),
                                }
                                if payload.get("include_screenshot")
                                else None
                            ),
                        }
                    self._send(200, json.dumps({
                        "exit_code": 0,
                        "stdout": json.dumps(out),
                        "stderr": "",
                        "duration_ms": 75,
                        "room_receipt_id": rid,
                        "room_receipt_url": rurl,
                    }).encode())
                    return
                self._send(200, json.dumps({
                    "exit_code": 0,
                    "stdout": "hello\n",
                    "stderr": "",
                    "duration_ms": 15,
                    "room_receipt_id": rid,
                    "room_receipt_url": rurl,
                }).encode())
                return
            if parsed.path == f"/v1/sandboxes/{TEST_SANDBOX_ID}/ports":
                if not state.ports_enabled:
                    self._send(403, json.dumps({"detail": {"error": "ports_disabled", "message": "off"}}).encode())
                    return
                self._send(201, json.dumps({
                    "port": 6080,
                    "url_hint": f"https://6080-{TEST_SANDBOX_ID}.cathedralusercontent.com/",
                    "port_token": "tok_abc",
                    "link_id": "lnk-1",
                    "expires_at": "2026-12-09T10:00:00Z",
                    "public": False,
                }).encode())
                return
            self._send(404, json.dumps({"error": "not_found"}).encode())

        def do_DELETE(self) -> None:  # noqa: N802
            self._record()
            rid, _ = state.next_receipt()
            self._send(200, json.dumps({
                "id": TEST_SANDBOX_ID,
                "state": "deleted",
                "cleanup_state": "confirmed",
                "delete_receipt_id": rid,
            }).encode())

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_native_lifecycle_and_receipts():
    state = MockCathedralState(native_enabled=True, ports_enabled=True)
    srv, base = start_mock_server(state)
    try:
        d = Desktop.create(size="sealed-4x8", keep_alive=True, max_spend_usd=0.25, api_key="test-secret-key", api_base=base)
        assert d.id == TEST_SANDBOX_ID
        assert state.poll_count == 2, "must poll while template_start is {state: 'starting'} until {state: 'started'}"
        assert "test-secret-key" not in repr(d)
        assert "test-secret-key" not in repr(d._client)

        shot = d.screenshot(format="png", scale=80)
        assert shot.backend == "native:x11"
        assert (shot.width, shot.height) == (1024, 640)
        assert shot.receipt_id == "rcpt-0001"

        res = d.batch(
            [
                {"type": "click", "x": 512, "y": 64, "button": "left"},
                {"type": "type", "text": "https://example.com"},
                {"type": "key", "key": "Return"},
            ],
            coordinate_space=(shot.width, shot.height),
            include_screenshot=True,
        )
        assert res.actions_executed == 3
        assert res.backend == "native:x11"
        assert res.screenshot is not None
        assert res.receipt_id == "rcpt-0002"

        viewer = d.viewer_url()
        assert viewer.mode == "port_6080"
        assert viewer.trust_warning == TRUST_NOTICE_VIEWER_PORT

        report = d.receipts(verify=True)
        assert report.trust_notice == TRUST_NOTICE_RECEIPTS
        assert report.verification == {"ok": True, "verified_count": 3}
        assert "rcpt-0001" in report.step_receipt_ids
        assert "rcpt-0002" in report.step_receipt_ids

        del_out = d.delete()
        assert del_out["deleted"] is True
        assert del_out["cleanup_confirmed"] is True

        # Verify explicit User-Agent & Idempotency-Key sent on create/delete
        create_req = next(r for r in state.requests if r["method"] == "POST" and r["path"] == "/v1/sandboxes")
        assert create_req["ua"].startswith("cathedral-computer-python/")
        assert create_req["idem"].startswith("cc-create-")
        assert create_req["body"]["keep_alive"] is True
        assert create_req["body"]["max_spend_usd"] == "0.25"
    finally:
        srv.shutdown()


def test_auto_fallback_to_exec_when_native_disabled():
    state = MockCathedralState(native_enabled=False, ports_enabled=False)
    srv, base = start_mock_server(state)
    try:
        with Desktop.create(api_key="k", api_base=base) as d:
            shot = d.screenshot(format="png", scale=80)
            assert shot.backend == "exec:x11"
            assert d.active_transport == "exec"
            assert shot.receipt_id == "rcpt-0001"

            # Subsequent click should skip /desktop/input completely (no extra 503 hop)
            res = d.click(100, 200, include_screenshot=True)
            assert res.backend == "exec:x11"
            assert res.screenshot is not None
            assert res.receipt_id == "rcpt-0002"

            native_input_calls = [r for r in state.requests if "/desktop/input" in r["path"]]
            assert native_input_calls == []

            # Viewer falls back to Cloudflare quick tunnel with explicit trust warning
            viewer = d.viewer_url()
            assert viewer.mode == "cloudflare_quick_tunnel"
            assert "trycloudflare.com" in viewer.url
            assert "Cloudflare sees the screen" in viewer.trust_warning
            assert viewer.trust_warning == TRUST_NOTICE_VIEWER_TUNNEL
    finally:
        srv.shutdown()


def test_partial_input_failure_never_auto_retries():
    state = MockCathedralState(native_enabled=True)
    state.fail_input_partial = True
    srv, base = start_mock_server(state)
    try:
        d = Desktop.connect(TEST_SANDBOX_ID, api_key="k", api_base=base)
        with pytest.raises(DesktopInputUncertainError) as exc_info:
            d.batch([{"type": "click", "x": 10, "y": 10}, {"type": "type", "text": "hi"}])
        assert exc_info.value.input_sent is True
        assert exc_info.value.actions_executed == 1
        # Must NOT have fallen back to /exec after input_sent=True
        exec_calls = [r for r in state.requests if "/exec" in r["path"]]
        assert exec_calls == []
    finally:
        srv.shutdown()


def test_default_create_omits_keep_alive_and_catches_failed_template_start_and_bad_uuid():
    state = MockCathedralState(native_enabled=True)
    srv, base = start_mock_server(state)
    try:
        with Desktop.create(api_key="k", api_base=base) as d:
            assert d.id == TEST_SANDBOX_ID
        create_req = next(r for r in state.requests if r["method"] == "POST" and r["path"] == "/v1/sandboxes")
        assert "keep_alive" not in create_req["body"], "default create must omit keep_alive so free-credit/trial accounts do not get 422"
        assert state.poll_count == 2

        state.fail_template_start = True
        with pytest.raises(DesktopNotReadyError) as exc_info:
            Desktop.create(api_key="k", api_base=base)
        assert exc_info.value.code == "desktop_start_failed"

        with pytest.raises(ValueError, match="Invalid sandbox_id"):
            Desktop.connect("../billing", api_key="k", api_base=base)
    finally:
        srv.shutdown()


def test_sold_out_and_missing_key():
    state = MockCathedralState()
    state.sold_out = True
    srv, base = start_mock_server(state)
    try:
        with pytest.raises(DesktopSoldOutError):
            Desktop.create(api_key="k", api_base=base)
    finally:
        srv.shutdown()

    with pytest.raises(DesktopAuthError):
        CathedralHTTPClient(api_key="", api_base=base)


def test_exec_fallback_helper_subprocess_x11_rescaling_and_shot(tmp_path: Path):
    """Run the actual _EXEC_FALLBACK_HELPER script against fake xdotool/scrot/magick binaries."""
    if os.name != "posix":
        pytest.skip("POSIX executable stubs required")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    xdo_log = tmp_path / "xdo.log"
    png_fixture = tmp_path / "fixture.png"
    png_fixture.write_bytes(make_tiny_png(1024, 640))

    xdo = bin_dir / "xdotool"
    xdo.write_text(
        f"""#!/usr/bin/env python3
import sys
args = sys.argv[1:]
with open({str(xdo_log)!r}, "a") as fh:
    fh.write(" ".join(args) + "\\n")
if args == ["getdisplaygeometry"]:
    print("1280 800")
elif args[:1] == ["getmouselocation"]:
    print("X=640\\nY=400\\nSCREEN=0")
""",
        encoding="utf-8",
    )
    xdo.chmod(xdo.stat().st_mode | stat.S_IXUSR)

    scrot = bin_dir / "scrot"
    scrot.write_text(
        f"""#!/usr/bin/env python3
import shutil, sys
shutil.copyfile({str(png_fixture)!r}, sys.argv[-1])
""",
        encoding="utf-8",
    )
    scrot.chmod(scrot.stat().st_mode | stat.S_IXUSR)

    magick = bin_dir / "magick"
    magick.write_text(
        """#!/usr/bin/env python3
import shutil, sys
shutil.copyfile(sys.argv[1], sys.argv[-1])
""",
        encoding="utf-8",
    )
    magick.chmod(magick.stat().st_mode | stat.S_IXUSR)

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["DISPLAY"] = ":1"

    payload = {
        "mode": "input",
        "coordinate_space": {"width": 1024, "height": 640},
        "actions": [
            {"type": "click", "x": 512, "y": 320, "button": "left"},
            {"type": "type", "text": "https://example.com"},
            {"type": "key", "keys": ["CTRL", "l"]},
            {"type": "scroll", "x": 512, "y": 320, "direction": "down", "amount": 2},
        ],
        "include_screenshot": True,
        "settle_ms": 0,
        "screenshot_format": "png",
        "screenshot_scale": 80,
    }
    proc = subprocess.run(
        [sys.executable, "-c", _EXEC_FALLBACK_HELPER],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["ok"] is True
    assert out["actions_executed"] == 4
    assert out["desktop_width"] == 1280
    assert out["desktop_height"] == 800
    assert out["cursor"] == {"x": 640, "y": 400}
    assert out["screenshot"]["width"] == 1024
    assert out["screenshot"]["height"] == 640

    # Verify coordinate rescaling: (512, 320) in 1024x640 -> (640, 400) in 1280x800!
    logged = xdo_log.read_text(encoding="utf-8")
    assert "mousemove --sync 640 400 click 1" in logged
    assert "type --delay 12 -- https://example.com" in logged
    assert "key -- ctrl+l" in logged
    assert "click --repeat 2 --delay 40 5" in logged

