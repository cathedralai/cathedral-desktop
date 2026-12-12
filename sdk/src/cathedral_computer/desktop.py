"""Cathedral Computer Use Desktop client.

Uses Task 080 native endpoints (GET /v1/sandboxes/{id}/desktop/screenshot and
POST /v1/sandboxes/{id}/desktop/input) when enabled on the API, and automatically
falls back to receipted POST /v1/sandboxes/{id}/exec + xdotool/scrot on today's
X11 sealed desktops (e.g. yuBot-style rooms on 20f01a7562ed / 2bbb6194).
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import re
import time
from decimal import Decimal
from typing import Any, Literal

from .client import CathedralHTTPClient, new_idempotency_key, parse_server_timing
from .errors import (
    DesktopAPIError,
    DesktopControlDisabledError,
    DesktopInputUncertainError,
    DesktopNotReadyError,
)
from .models import (
    TRUST_NOTICE_RECEIPTS,
    TRUST_NOTICE_VIEWER_PORT,
    TRUST_NOTICE_VIEWER_TUNNEL,
    ActionResult,
    ExecResult,
    ReceiptReport,
    Screenshot,
    StepReceipt,
    ViewerLink,
)

TransportMode = Literal["auto", "native", "exec"]
ImageFormat = Literal["png", "jpeg"]
MouseButton = Literal["left", "middle", "right"]
ScrollDirection = Literal["up", "down", "left", "right"]

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8"
_SIZE_RE = re.compile(r"^sealed-(\d+)x(\d+)$")
_SANDBOX_UUID_RE = re.compile(
    r"\A[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)


def _validate_sandbox_id(sandbox_id: str) -> str:
    sid = str(sandbox_id or "").strip()
    if not _SANDBOX_UUID_RE.match(sid):
        raise ValueError(f"Invalid sandbox_id (expected UUID): {sandbox_id!r}")
    return sid


def _template_start_state(view: dict[str, Any]) -> str:
    raw = view.get("template_start")
    if isinstance(raw, dict):
        return str(raw.get("state") or "")
    if isinstance(raw, str):
        return raw
    return ""


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_image_dimensions(data: bytes) -> tuple[str, int, int] | None:
    """Parse ('png'|'jpeg', width, height) from image headers."""
    if len(data) >= 24 and data[:8] == _PNG_MAGIC and data[12:16] == b"IHDR":
        return (
            "png",
            int.from_bytes(data[16:20], "big"),
            int.from_bytes(data[20:24], "big"),
        )
    if len(data) >= 12 and data[:2] == _JPEG_MAGIC:
        i = 2
        n = len(data)
        while i + 9 < n:
            if data[i] != 0xFF:
                return None
            marker = data[i + 1]
            length = int.from_bytes(data[i + 2 : i + 4], "big")
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                height = int.from_bytes(data[i + 5 : i + 7], "big")
                width = int.from_bytes(data[i + 7 : i + 9], "big")
                return ("jpeg", width, height)
            if length < 2:
                return None
            i += 2 + length
    return None


# Self-contained stdlib Python helper executed inside an X11 desktop room when
# native /desktop/* endpoints are switched off (503 desktop_control_not_enabled / 404).
# Payload arrives on stdin as JSON (zero shell interpolation / injection surface).
_EXEC_FALLBACK_HELPER = r"""
import base64, json, math, os, shutil, subprocess, sys, tempfile, time

BUTTONS = {"left": "1", "middle": "2", "right": "3"}
SCROLL_BTNS = {"up": "4", "down": "5", "left": "6", "right": "7"}
KEY_MAP = {
    "ctrl": "ctrl", "control": "ctrl", "control_l": "Control_L",
    "alt": "alt", "option": "alt", "alt_l": "Alt_L",
    "shift": "shift", "shift_l": "Shift_L",
    "super": "Super_L", "meta": "Super_L", "cmd": "Super_L", "command": "Super_L", "win": "Super_L",
    "return": "Return", "enter": "Return",
    "esc": "Escape", "escape": "Escape",
    "tab": "Tab", "space": "space", "backspace": "BackSpace", "delete": "Delete", "del": "Delete",
    "up": "Up", "arrowup": "Up", "down": "Down", "arrowdown": "Down",
    "left": "Left", "arrowleft": "Left", "right": "Right", "arrowright": "Right",
    "home": "Home", "end": "End", "pageup": "Page_Up", "page_up": "Page_Up",
    "pagedown": "Page_Down", "page_down": "Page_Down", "insert": "Insert",
}

def norm_key(k):
    parts = [p.strip() for p in str(k).split("+") if p.strip()]
    out = []
    for p in parts:
        out.append(KEY_MAP.get(p.lower(), p))
    return "+".join(out)

def img_dims(data):
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if len(data) >= 12 and data[:2] == b"\xff\xd8":
        i, n = 2, len(data)
        while i + 9 < n and data[i] == 0xFF:
            m = data[i + 1]
            ln = int.from_bytes(data[i + 2:i + 4], "big")
            if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
                return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
            if ln < 2:
                break
            i += 2 + ln
    return 0, 0

def run_xdo(args, env):
    p = subprocess.run(["xdotool", *args], env=env, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"xdotool failed ({p.returncode}): {(p.stderr or p.stdout).strip()[:200]}")
    return p.stdout

def get_geom(env):
    try:
        out = run_xdo(["getdisplaygeometry"], env).split()
        if len(out) >= 2:
            return int(out[0]), int(out[1])
    except Exception:
        pass
    return 1280, 800

def get_cursor(env):
    try:
        out = run_xdo(["getmouselocation", "--shell"], env)
        d = dict(line.split("=", 1) for line in out.split() if "=" in line)
        return {"x": int(d["X"]), "y": int(d["Y"])}
    except Exception:
        return None

def capture(env, fmt, quality, scale, region, dw, dh):
    t0 = time.monotonic()
    ext = "jpg" if fmt == "jpeg" else "png"
    media = "image/jpeg" if fmt == "jpeg" else "image/png"
    fd1, tmp_raw = tempfile.mkstemp(prefix="cc-raw-", suffix=".png", dir="/tmp")
    fd2, tmp_out = tempfile.mkstemp(prefix="cc-out-", suffix="." + ext, dir="/tmp")
    os.close(fd1); os.close(fd2)
    try:
        scrot_cmd = ["scrot", "-o"]
        if region:
            scrot_cmd += ["-a", region]
        if scale == 100 and fmt == "jpeg":
            scrot_cmd += ["-q", str(quality), tmp_out]
            p = subprocess.run(scrot_cmd, env=env, capture_output=True, text=True)
            if p.returncode != 0:
                raise RuntimeError(f"scrot failed: {p.stderr.strip()[:200]}")
            target = tmp_out
        elif scale == 100 and fmt == "png":
            scrot_cmd += [tmp_out]
            p = subprocess.run(scrot_cmd, env=env, capture_output=True, text=True)
            if p.returncode != 0:
                if not region and shutil.which("import"):
                    p2 = subprocess.run(["import", "-window", "root", tmp_out], env=env, capture_output=True, text=True)
                    if p2.returncode != 0:
                        raise RuntimeError(f"import failed: {p2.stderr.strip()[:200]}")
                else:
                    raise RuntimeError(f"scrot failed: {p.stderr.strip()[:200]}")
            target = tmp_out
        else:
            scrot_cmd += [tmp_raw]
            p = subprocess.run(scrot_cmd, env=env, capture_output=True, text=True)
            if p.returncode != 0:
                raise RuntimeError(f"scrot failed: {p.stderr.strip()[:200]}")
            magick = shutil.which("magick") or shutil.which("convert")
            if not magick:
                raise RuntimeError("magick/convert not installed for scaled screenshots")
            cmd = [magick, tmp_raw, "-scale", f"{scale}%"]
            if fmt == "jpeg":
                cmd += ["-quality", str(quality)]
            cmd.append(tmp_out)
            p2 = subprocess.run(cmd, env=env, capture_output=True, text=True)
            if p2.returncode != 0:
                raise RuntimeError(f"magick failed: {p2.stderr.strip()[:200]}")
            target = tmp_out
        raw = open(target, "rb").read()
        w, h = img_dims(raw)
        return {
            "format": fmt,
            "media_type": media,
            "width": w,
            "height": h,
            "desktop_width": dw,
            "desktop_height": dh,
            "scale": scale,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "data_base64": base64.b64encode(raw).decode("ascii"),
        }
    finally:
        for fp in (tmp_raw, tmp_out):
            try:
                os.unlink(fp)
            except OSError:
                pass

def main():
    t_start = time.monotonic()
    req = json.loads(sys.stdin.read())
    env = dict(os.environ)
    env.setdefault("DISPLAY", ":1")
    if not os.path.exists("/tmp/.X11-unix/X1") and "DISPLAY" not in os.environ:
        print(json.dumps({"ok": False, "error": "desktop_not_ready", "input_sent": False, "message": "X11 display :1 not ready"}))
        return 0
    if not shutil.which("xdotool"):
        print(json.dumps({"ok": False, "error": "desktop_not_ready", "input_sent": False, "message": "xdotool not installed in sandbox"}))
        return 0
    dw, dh = get_geom(env)
    mode = req["mode"]
    if mode == "screenshot":
        try:
            shot = capture(env, req.get("format", "jpeg"), int(req.get("quality", 75)), int(req.get("scale", 80)), req.get("region"), dw, dh)
            shot["ok"] = True
            shot["backend"] = "x11"
            print(json.dumps(shot))
        except Exception as exc:
            print(json.dumps({"ok": False, "error": "desktop_not_ready", "input_sent": False, "message": str(exc)}))
        return 0

    cs = req.get("coordinate_space")
    def sx(v):
        if cs and cs.get("width"):
            return max(0, min(dw - 1, int(round(float(v) * dw / float(cs["width"])))))
        return max(0, min(dw - 1, int(v)))
    def sy(v):
        if cs and cs.get("height"):
            return max(0, min(dh - 1, int(round(float(v) * dh / float(cs["height"])))))
        return max(0, min(dh - 1, int(v)))

    executed = 0
    try:
        for act in req.get("actions") or []:
            t = act["type"]
            mods = [norm_key(m) for m in (act.get("modifiers") or [])]
            if t == "move":
                run_xdo(["mousemove", "--sync", str(sx(act["x"])), str(sy(act["y"]))], env)
            elif t in ("click", "double_click", "triple_click"):
                btn = BUTTONS.get(act.get("button") or "left", "1")
                cnt = 2 if t == "double_click" else (3 if t == "triple_click" else int(act.get("count") or 1))
                args = []
                for m in mods:
                    args += ["keydown", m]
                if act.get("x") is not None and act.get("y") is not None:
                    args += ["mousemove", "--sync", str(sx(act["x"])), str(sy(act["y"]))]
                if cnt > 1:
                    args += ["click", "--repeat", str(cnt), "--delay", "80", btn]
                else:
                    args += ["click", btn]
                for m in reversed(mods):
                    args += ["keyup", m]
                run_xdo(args, env)
            elif t == "mouse_down":
                btn = BUTTONS.get(act.get("button") or "left", "1")
                args = []
                if act.get("x") is not None and act.get("y") is not None:
                    args += ["mousemove", "--sync", str(sx(act["x"])), str(sy(act["y"]))]
                args += ["mousedown", btn]
                run_xdo(args, env)
            elif t == "mouse_up":
                btn = BUTTONS.get(act.get("button") or "left", "1")
                args = []
                if act.get("x") is not None and act.get("y") is not None:
                    args += ["mousemove", "--sync", str(sx(act["x"])), str(sy(act["y"]))]
                args += ["mouseup", btn]
                run_xdo(args, env)
            elif t == "drag":
                btn = BUTTONS.get(act.get("button") or "left", "1")
                path = act.get("path")
                if path and len(path) >= 2:
                    pts = [(sx(p[0]), sy(p[1])) for p in path]
                else:
                    p0 = (sx(act["start_x"]), sy(act["start_y"])) if act.get("start_x") is not None else None
                    p1 = (sx(act["x"]), sy(act["y"]))
                    pts = [p0, p1] if p0 else [p1]
                args = ["mousemove", "--sync", str(pts[0][0]), str(pts[0][1]), "mousedown", btn]
                for px, py in pts[1:]:
                    args += ["mousemove", "--sync", str(px), str(py)]
                args += ["mouseup", btn]
                run_xdo(args, env)
            elif t == "scroll":
                args = []
                if act.get("x") is not None and act.get("y") is not None:
                    args += ["mousemove", "--sync", str(sx(act["x"])), str(sy(act["y"]))]
                if act.get("direction"):
                    btn = SCROLL_BTNS[act["direction"]]
                    amt = int(act.get("amount") or 3)
                    args += ["click", "--repeat", str(amt), "--delay", "40", btn]
                else:
                    dx = int(act.get("delta_x") or 0)
                    dy = int(act.get("delta_y") or 0)
                    if dy != 0:
                        btn = SCROLL_BTNS["down" if dy > 0 else "up"]
                        amt = max(1, min(50, int(math.ceil(abs(dy) / 100.0))))
                        args += ["click", "--repeat", str(amt), "--delay", "40", btn]
                    if dx != 0:
                        btn = SCROLL_BTNS["right" if dx > 0 else "left"]
                        amt = max(1, min(50, int(math.ceil(abs(dx) / 100.0))))
                        args += ["click", "--repeat", str(amt), "--delay", "40", btn]
                if args:
                    run_xdo(args, env)
            elif t == "type":
                delay = str(int(act.get("delay_ms") if act.get("delay_ms") is not None else 12))
                run_xdo(["type", "--delay", delay, "--", str(act["text"])], env)
            elif t == "key":
                if act.get("keys"):
                    chord = "+".join(norm_key(k) for k in act["keys"])
                else:
                    chord = norm_key(act["key"])
                run_xdo(["key", "--", chord], env)
            elif t == "hold_key":
                k = norm_key(act["key"])
                run_xdo(["keydown", "--", k], env)
                time.sleep(float(act["duration_ms"]) / 1000.0)
                run_xdo(["keyup", "--", k], env)
            elif t == "wait":
                time.sleep(float(act["duration_ms"]) / 1000.0)
            else:
                raise ValueError(f"unsupported action type: {t}")
            executed += 1

        shot = None
        if req.get("include_screenshot"):
            settle = int(req.get("settle_ms") or 0)
            if settle > 0:
                time.sleep(settle / 1000.0)
            shot = capture(
                env,
                req.get("screenshot_format", "jpeg"),
                int(req.get("screenshot_quality", 75)),
                int(req.get("screenshot_scale", 80)),
                req.get("screenshot_region"),
                dw,
                dh,
            )
        print(json.dumps({
            "ok": True,
            "backend": "x11",
            "actions_executed": executed,
            "duration_ms": int((time.monotonic() - t_start) * 1000),
            "desktop_width": dw,
            "desktop_height": dh,
            "cursor": get_cursor(env),
            "screenshot": shot,
        }))
    except Exception as exc:
        print(json.dumps({
            "ok": False,
            "error": "desktop_input_failed",
            "input_sent": executed > 0,
            "actions_executed": executed,
            "message": str(exc),
        }))
    return 0

if __name__ == "__main__":
    sys.exit(main())
"""


class Desktop:
    """One Linux desktop in a Cathedral confidential room (AMD SEV-SNP).

    Prefer `with Desktop.create(...) as desktop:` so the room is deleted when the block ends.
    Mouse coordinates are desktop pixels. Pass `coordinate_space=(width, height)` to a call
    when your point comes from a screenshot of another size.
    """

    def __init__(
        self,
        sandbox_id: str,
        client: CathedralHTTPClient,
        *,
        transport: TransportMode = "auto",
        desktop_width: int = 1280,
        desktop_height: int = 800,
        initial_steps: list[StepReceipt] | None = None,
    ) -> None:
        self.id = _validate_sandbox_id(sandbox_id)
        self._client = client
        self._transport: TransportMode = transport
        self._native_available: bool | None = None if transport == "auto" else (transport == "native")
        self.desktop_width = desktop_width
        self.desktop_height = desktop_height
        self.last_screenshot_size: tuple[int, int] | None = None
        self._steps: list[StepReceipt] = list(initial_steps or [])
        self._deleted = False

    def __repr__(self) -> str:
        return f"Desktop(id={self.id!r}, transport={self.active_transport!r})"

    @property
    def active_transport(self) -> str:
        """The path in use: `native`, `exec`, or `auto` while the first call has not decided yet."""
        if self._native_available is True:
            return "native"
        if self._native_available is False:
            return "exec"
        return "auto"

    def __enter__(self) -> "Desktop":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self._deleted:
            try:
                self.delete(wait=False)
            except Exception:
                pass

    @classmethod
    def connect(
        cls,
        sandbox_id: str,
        *,
        api_key: str | None = None,
        api_base: str | None = None,
        transport: TransportMode = "auto",
        unsealed_opt_out: bool = False,
        client: CathedralHTTPClient | None = None,
    ) -> "Desktop":
        """Attach to an already-running Cathedral sealed desktop room."""
        http = client or CathedralHTTPClient(
            api_key=api_key, api_base=api_base, unsealed_opt_out=unsealed_opt_out
        )
        return cls(sandbox_id=sandbox_id, client=http, transport=transport)

    @classmethod
    def create(
        cls,
        size: str = "sealed-4x8",
        *,
        keep_alive: bool | None = None,
        max_spend_usd: float | Decimal | str | None = None,
        network: Literal["internet", "deny_all", "allowlist"] = "internet",
        egress_allowlist: list[str] | None = None,
        lifetime_seconds: int | None = None,
        template: str | None = "desktop",
        image: str | None = None,
        labels: dict[str, str] | None = None,
        transport: TransportMode = "auto",
        wait: bool = True,
        wait_timeout_s: float = 180.0,
        api_key: str | None = None,
        api_base: str | None = None,
        unsealed_opt_out: bool = False,
        client: CathedralHTTPClient | None = None,
        idempotency_key: str | None = None,
    ) -> "Desktop":
        """Create a sealed desktop sandbox and wait until it is running and ready."""
        http = client or CathedralHTTPClient(
            api_key=api_key, api_base=api_base, unsealed_opt_out=unsealed_opt_out
        )
        body: dict[str, Any] = {
            "required_hardware": "amd_sev_snp",
            "network": network,
        }
        if image is not None:
            body["template"] = size
            body["image"] = image
        elif template is not None:
            body["template"] = template
            if template == "desktop" and size != "sealed-4x8":
                m = _SIZE_RE.match(size)
                if m:
                    body["resources"] = {"cpu": int(m.group(1)), "memory_gib": int(m.group(2))}
        else:
            body["template"] = size

        if egress_allowlist is not None:
            body["egress_allowlist"] = egress_allowlist

        if keep_alive is True:
            body["keep_alive"] = True
            if lifetime_seconds is not None:
                body["lifetime_seconds"] = int(lifetime_seconds)
        elif keep_alive is False:
            body["keep_alive"] = False
            body["lifetime_seconds"] = int(lifetime_seconds or 3600)
        elif lifetime_seconds is not None:
            body["lifetime_seconds"] = int(lifetime_seconds)

        if max_spend_usd is not None:
            body["max_spend_usd"] = str(Decimal(str(max_spend_usd)))

        merged_labels = {"sdk": "cathedral-computer", **(labels or {})}
        body["labels"] = merged_labels

        idem = idempotency_key or new_idempotency_key("cc-create")
        t0 = time.monotonic()
        view, _ = http.request_json(
            "POST",
            "/v1/sandboxes",
            json_body=body,
            idempotency_key=idem,
            retry_on_transient=True,
        )
        sandbox_id = _validate_sandbox_id(str(view.get("id") or view.get("sandbox_id") or ""))

        if wait:
            deadline = time.monotonic() + wait_timeout_s
            while True:
                state = str(view.get("state") or "")
                tstart = _template_start_state(view)
                if state in ("failed", "deleting", "deleted"):
                    raise DesktopNotReadyError(
                        503,
                        f"sandbox_{state}",
                        f"Desktop {sandbox_id} entered state {state}: {view.get('error_code') or view}",
                        detail=view,
                    )
                if tstart == "failed":
                    raise DesktopNotReadyError(
                        503,
                        "desktop_start_failed",
                        f"Desktop template start failed for {sandbox_id}.",
                        detail=view,
                    )
                if state == "running" and tstart not in ("waiting", "starting"):
                    break
                if time.monotonic() >= deadline:
                    raise DesktopNotReadyError(
                        504,
                        "create_timeout",
                        f"Desktop {sandbox_id} did not become ready within {wait_timeout_s:.0f}s "
                        f"(state={state}, template_start={tstart}).",
                        detail=view,
                    )
                retry_after = view.get("retry_after_s")
                pause = min(max(float(retry_after), 0.3), 5.0) if isinstance(retry_after, (int, float)) else 0.5
                time.sleep(pause)
                view, _ = http.request_json("GET", f"/v1/sandboxes/{sandbox_id}")

        elapsed_ms = (time.monotonic() - t0) * 1000.0
        create_receipt_id = view.get("create_receipt_id") or view.get("room_receipt_id")
        create_receipt_url = (
            f"/v1/receipts/{create_receipt_id}" if isinstance(create_receipt_id, str) and create_receipt_id else None
        )
        step = StepReceipt(
            step=0,
            kind="create",
            transport="api",
            room_receipt_id=create_receipt_id if isinstance(create_receipt_id, str) else None,
            room_receipt_url=create_receipt_url,
            latency_ms=round(elapsed_ms, 2),
            timestamp_utc=_utc_now(),
            summary=f"create size={size} template={body.get('template')} keep_alive={keep_alive}",
        )
        return cls(sandbox_id=sandbox_id, client=http, transport=transport, initial_steps=[step])

    def _record_step(
        self,
        kind: Literal["create", "screenshot", "input", "exec", "delete"],
        transport: str,
        receipt_id: str | None,
        receipt_url: str | None,
        latency_ms: float,
        summary: str,
        server_timing: dict[str, float] | None = None,
    ) -> None:
        self._steps.append(
            StepReceipt(
                step=len(self._steps),
                kind=kind,
                transport=transport,
                room_receipt_id=receipt_id,
                room_receipt_url=receipt_url,
                latency_ms=round(latency_ms, 2),
                timestamp_utc=_utc_now(),
                summary=summary,
                server_timing=server_timing or None,
            )
        )

    def _should_try_native(self) -> bool:
        return self._native_available is not False

    def _should_fallback_error(self, exc: Exception) -> bool:
        if self._transport == "native":
            return False
        if isinstance(exc, DesktopControlDisabledError):
            return True
        if isinstance(exc, DesktopAPIError) and exc.status_code in (404, 405):
            return True
        return False

    def _exec_helper(self, payload: dict[str, Any], *, timeout_seconds: int = 35) -> tuple[dict[str, Any], str | None, str | None]:
        res = self.run(
            ["python3", "-c", _EXEC_FALLBACK_HELPER],
            stdin=json.dumps(payload),
            timeout_seconds=timeout_seconds,
            _record=False,
        )
        if res.exit_code != 0:
            raise DesktopAPIError(
                502,
                "exec_helper_failed",
                f"Fallback helper exited {res.exit_code}: {(res.stderr or res.stdout).strip()[:300]}",
            )
        try:
            data = json.loads(res.stdout.strip())
        except json.JSONDecodeError as exc:
            raise DesktopAPIError(
                502,
                "exec_helper_invalid_json",
                f"Fallback helper returned non-JSON: {res.stdout[:200]}",
            ) from exc
        if not data.get("ok"):
            code = str(data.get("error") or "desktop_exec_failed")
            msg = str(data.get("message") or "Desktop helper failed")
            if code == "desktop_not_ready":
                raise DesktopNotReadyError(503, code, msg, detail=data)
            if data.get("input_sent"):
                raise DesktopInputUncertainError(
                    502,
                    code,
                    msg,
                    actions_executed=int(data.get("actions_executed") or 0),
                    detail=data,
                )
            raise DesktopAPIError(502, code, msg, detail=data)
        return data, res.receipt_id, res.receipt_url

    def _build_screenshot(
        self,
        raw: bytes,
        *,
        fmt: ImageFormat,
        media_type: str,
        width: int,
        height: int,
        desktop_width: int | None,
        desktop_height: int | None,
        scale: int,
        backend: str,
        duration_ms: int,
        receipt_id: str | None,
        receipt_url: str | None,
        server_timing: dict[str, float] | None = None,
    ) -> Screenshot:
        if (width <= 0 or height <= 0) and raw:
            parsed = parse_image_dimensions(raw)
            if parsed:
                width, height = parsed[1], parsed[2]
        if desktop_width and desktop_height:
            self.desktop_width = desktop_width
            self.desktop_height = desktop_height
        if width and height:
            self.last_screenshot_size = (width, height)
        return Screenshot(
            data=raw,
            media_type=media_type,
            format=fmt,
            width=width,
            height=height,
            desktop_width=desktop_width,
            desktop_height=desktop_height,
            scale=scale,
            backend=backend,
            duration_ms=duration_ms,
            receipt_id=receipt_id,
            receipt_url=receipt_url,
            server_timing=server_timing or None,
        )

    def screenshot(
        self,
        *,
        format: ImageFormat = "jpeg",
        quality: int = 75,
        scale: int = 80,
        region: str | None = None,
        display: Literal["auto", "x11", "sway"] = "auto",
        timeout_seconds: int = 15,
    ) -> Screenshot:
        """Capture the current desktop screen (native /desktop/screenshot -> exec fallback)."""
        t0 = time.monotonic()
        if self._should_try_native():
            try:
                _, headers, raw = self._client.request_raw(
                    "GET",
                    f"/v1/sandboxes/{self.id}/desktop/screenshot",
                    params={
                        "format": format,
                        "quality": quality,
                        "scale": scale,
                        "region": region,
                        "encoding": "binary",
                        "display": display,
                        "timeout_seconds": timeout_seconds,
                    },
                    accept="image/jpeg, image/png, application/json",
                    timeout_s=timeout_seconds + 15,
                )
                self._native_available = True
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                media_type = headers.get("content-type", f"image/{format}").split(";", 1)[0].strip()
                backend = f"native:{headers.get('x-desktop-backend', 'x11')}"
                rid = headers.get("x-room-receipt-id")
                rurl = headers.get("x-room-receipt-url")
                st = parse_server_timing(headers.get("server-timing")) or None
                shot = self._build_screenshot(
                    raw,
                    fmt=format,
                    media_type=media_type,
                    width=int(headers.get("x-desktop-width") or 0),
                    height=int(headers.get("x-desktop-height") or 0),
                    desktop_width=int(headers["x-desktop-native-width"])
                    if headers.get("x-desktop-native-width")
                    else None,
                    desktop_height=int(headers["x-desktop-native-height"])
                    if headers.get("x-desktop-native-height")
                    else None,
                    scale=int(headers.get("x-desktop-scale") or scale),
                    backend=backend,
                    duration_ms=int(headers.get("x-desktop-duration-ms") or elapsed_ms),
                    receipt_id=rid,
                    receipt_url=rurl,
                    server_timing=st,
                )
                self._record_step(
                    "screenshot", backend, rid, rurl, elapsed_ms, f"screenshot {format} {scale}%", server_timing=st
                )
                return shot
            except Exception as exc:
                if not self._should_fallback_error(exc):
                    raise
                self._native_available = False

        data, rid, rurl = self._exec_helper(
            {
                "mode": "screenshot",
                "format": format,
                "quality": quality,
                "scale": scale,
                "region": region,
            },
            timeout_seconds=timeout_seconds,
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        raw = base64.b64decode(data["data_base64"])
        backend = f"exec:{data.get('backend', 'x11')}"
        shot = self._build_screenshot(
            raw,
            fmt=format,
            media_type=str(data.get("media_type") or f"image/{format}"),
            width=int(data.get("width") or 0),
            height=int(data.get("height") or 0),
            desktop_width=int(data["desktop_width"]) if data.get("desktop_width") else None,
            desktop_height=int(data["desktop_height"]) if data.get("desktop_height") else None,
            scale=int(data.get("scale") or scale),
            backend=backend,
            duration_ms=int(data.get("duration_ms") or elapsed_ms),
            receipt_id=rid,
            receipt_url=rurl,
        )
        self._record_step("screenshot", backend, rid, rurl, elapsed_ms, f"screenshot {format} {scale}%")
        return shot

    def batch(
        self,
        actions: list[dict[str, Any]],
        *,
        coordinate_space: tuple[int, int] | dict[str, int] | None = None,
        include_screenshot: bool = False,
        settle_ms: int = 150,
        screenshot_format: ImageFormat = "jpeg",
        screenshot_quality: int = 75,
        screenshot_scale: int = 80,
        screenshot_region: str | None = None,
        display: Literal["auto", "x11", "sway"] = "auto",
        timeout_seconds: int = 30,
    ) -> ActionResult:
        """Execute a validated batch of GUI actions (with optional post-action screenshot) in 1 call."""
        if not actions:
            raise ValueError("actions must contain at least one action")

        cs_payload: dict[str, int] | None = None
        if isinstance(coordinate_space, tuple):
            cs_payload = {"width": int(coordinate_space[0]), "height": int(coordinate_space[1])}
        elif isinstance(coordinate_space, dict):
            cs_payload = {"width": int(coordinate_space["width"]), "height": int(coordinate_space["height"])}

        req_body: dict[str, Any] = {
            "actions": actions,
            "display": display,
            "include_screenshot": include_screenshot,
            "settle_ms": settle_ms,
            "screenshot_format": screenshot_format,
            "screenshot_quality": screenshot_quality,
            "screenshot_scale": screenshot_scale,
            "timeout_seconds": timeout_seconds,
        }
        if cs_payload is not None:
            req_body["coordinate_space"] = cs_payload
        if screenshot_region is not None:
            req_body["screenshot_region"] = screenshot_region

        summary = ",".join(str(a.get("type", "?")) for a in actions[:4])
        if len(actions) > 4:
            summary += f"+{len(actions) - 4}"
        if include_screenshot:
            summary += "+shot"

        t0 = time.monotonic()
        if self._should_try_native():
            try:
                body, headers = self._client.request_json(
                    "POST",
                    f"/v1/sandboxes/{self.id}/desktop/input",
                    json_body=req_body,
                    timeout_s=timeout_seconds + 15,
                )
                self._native_available = True
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                st = parse_server_timing(headers.get("server-timing")) or None
                return self._parse_action_result(
                    body,
                    backend_prefix="native",
                    receipt_id=body.get("room_receipt_id"),
                    receipt_url=body.get("room_receipt_url"),
                    elapsed_ms=elapsed_ms,
                    summary=summary,
                    server_timing=st,
                )
            except Exception as exc:
                if not self._should_fallback_error(exc):
                    raise
                self._native_available = False

        helper_payload = {"mode": "input", **req_body}
        data, rid, rurl = self._exec_helper(helper_payload, timeout_seconds=timeout_seconds)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        return self._parse_action_result(
            data,
            backend_prefix="exec",
            receipt_id=rid,
            receipt_url=rurl,
            elapsed_ms=elapsed_ms,
            summary=summary,
        )

    def _parse_action_result(
        self,
        data: dict[str, Any],
        *,
        backend_prefix: str,
        receipt_id: str | None,
        receipt_url: str | None,
        elapsed_ms: float,
        summary: str,
        server_timing: dict[str, float] | None = None,
    ) -> ActionResult:
        backend = f"{backend_prefix}:{data.get('backend', 'x11')}"
        dw = int(data["desktop_width"]) if data.get("desktop_width") else None
        dh = int(data["desktop_height"]) if data.get("desktop_height") else None
        if dw and dh:
            self.desktop_width = dw
            self.desktop_height = dh

        cursor_raw = data.get("cursor")
        cursor = (
            (int(cursor_raw["x"]), int(cursor_raw["y"]))
            if isinstance(cursor_raw, dict) and "x" in cursor_raw and "y" in cursor_raw
            else None
        )

        shot_obj: Screenshot | None = None
        shot_raw = data.get("screenshot")
        if isinstance(shot_raw, dict) and shot_raw.get("data_base64"):
            img_bytes = base64.b64decode(shot_raw["data_base64"])
            fmt: ImageFormat = "jpeg" if shot_raw.get("format") == "jpeg" else "png"
            shot_obj = self._build_screenshot(
                img_bytes,
                fmt=fmt,
                media_type=str(shot_raw.get("media_type") or f"image/{fmt}"),
                width=int(shot_raw.get("width") or 0),
                height=int(shot_raw.get("height") or 0),
                desktop_width=dw,
                desktop_height=dh,
                scale=int(shot_raw.get("scale") or 100),
                backend=backend,
                duration_ms=int(data.get("duration_ms") or elapsed_ms),
                receipt_id=receipt_id,
                receipt_url=receipt_url,
            )

        self._record_step(
            "input", backend, receipt_id, receipt_url, elapsed_ms, summary, server_timing=server_timing
        )
        return ActionResult(
            ok=bool(data.get("ok", True)),
            backend=backend,
            actions_executed=int(data.get("actions_executed") or 0),
            duration_ms=int(data.get("duration_ms") or elapsed_ms),
            desktop_width=dw,
            desktop_height=dh,
            cursor=cursor,
            screenshot=shot_obj,
            receipt_id=receipt_id,
            receipt_url=receipt_url,
            server_timing=server_timing or None,
        )

    def move(self, x: int, y: int, **kwargs: Any) -> ActionResult:
        """Move the pointer to a point, in desktop pixels."""
        return self.batch([{"type": "move", "x": int(x), "y": int(y)}], **kwargs)

    def click(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        button: MouseButton = "left",
        count: int = 1,
        modifiers: list[str] | None = None,
        **kwargs: Any,
    ) -> ActionResult:
        """Click at a point, or at the pointer when `x` and `y` are omitted.

        `count` repeats the click. `modifiers` holds keys such as `ctrl` during the click.
        Extra keyword arguments go to `batch()`, for example `coordinate_space`.
        """
        action: dict[str, Any] = {"type": "click", "button": button, "count": count}
        if x is not None and y is not None:
            action["x"], action["y"] = int(x), int(y)
        if modifiers:
            action["modifiers"] = list(modifiers)
        return self.batch([action], **kwargs)

    def double_click(self, x: int | None = None, y: int | None = None, **kwargs: Any) -> ActionResult:
        """Double click with the left button."""
        action: dict[str, Any] = {"type": "double_click", "button": "left"}
        if x is not None and y is not None:
            action["x"], action["y"] = int(x), int(y)
        return self.batch([action], **kwargs)

    def triple_click(self, x: int | None = None, y: int | None = None, **kwargs: Any) -> ActionResult:
        """Triple click with the left button."""
        action: dict[str, Any] = {"type": "triple_click", "button": "left"}
        if x is not None and y is not None:
            action["x"], action["y"] = int(x), int(y)
        return self.batch([action], **kwargs)

    def right_click(self, x: int | None = None, y: int | None = None, **kwargs: Any) -> ActionResult:
        """Click with the right button."""
        return self.click(x, y, button="right", **kwargs)

    def middle_click(self, x: int | None = None, y: int | None = None, **kwargs: Any) -> ActionResult:
        """Click with the middle button."""
        return self.click(x, y, button="middle", **kwargs)

    def mouse_down(
        self, x: int | None = None, y: int | None = None, *, button: MouseButton = "left", **kwargs: Any
    ) -> ActionResult:
        """Press a mouse button and keep it down."""
        action: dict[str, Any] = {"type": "mouse_down", "button": button}
        if x is not None and y is not None:
            action["x"], action["y"] = int(x), int(y)
        return self.batch([action], **kwargs)

    def mouse_up(
        self, x: int | None = None, y: int | None = None, *, button: MouseButton = "left", **kwargs: Any
    ) -> ActionResult:
        """Release a mouse button."""
        action: dict[str, Any] = {"type": "mouse_up", "button": button}
        if x is not None and y is not None:
            action["x"], action["y"] = int(x), int(y)
        return self.batch([action], **kwargs)

    def drag(
        self,
        start_x: int | None = None,
        start_y: int | None = None,
        x: int | None = None,
        y: int | None = None,
        *,
        path: list[tuple[int, int]] | None = None,
        button: MouseButton = "left",
        **kwargs: Any,
    ) -> ActionResult:
        """Press at the start point, move, and release at (`x`, `y`). `path` drags along several points."""
        action: dict[str, Any] = {"type": "drag", "button": button}
        if path is not None:
            action["path"] = [[int(px), int(py)] for px, py in path]
        else:
            if start_x is not None and start_y is not None:
                action["start_x"], action["start_y"] = int(start_x), int(start_y)
            if x is None or y is None:
                raise ValueError("drag requires x and y (or path)")
            action["x"], action["y"] = int(x), int(y)
        return self.batch([action], **kwargs)

    def type(self, text: str, *, delay_ms: int = 12, **kwargs: Any) -> ActionResult:
        """Type text. `delay_ms` is the pause between keys."""
        return self.batch([{"type": "type", "text": text, "delay_ms": delay_ms}], **kwargs)

    def key(self, key: str | None = None, *, keys: list[str] | None = None, **kwargs: Any) -> ActionResult:
        """Press one key or a combination such as `ctrl+l`. `keys` names the keys of one combination as a list."""
        action: dict[str, Any] = {"type": "key"}
        if keys is not None:
            action["keys"] = list(keys)
        elif key is not None:
            action["key"] = key
        else:
            raise ValueError("key requires key or keys")
        return self.batch([action], **kwargs)

    def hold_key(self, key: str, duration_ms: int, **kwargs: Any) -> ActionResult:
        """Hold a key down for `duration_ms` milliseconds, then release it."""
        return self.batch([{"type": "hold_key", "key": key, "duration_ms": int(duration_ms)}], **kwargs)

    def scroll(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        direction: ScrollDirection | None = "down",
        amount: int = 3,
        delta_x: int | None = None,
        delta_y: int | None = None,
        **kwargs: Any,
    ) -> ActionResult:
        """Scroll at a point by wheel steps (`direction`, `amount`), or by `delta_x` and `delta_y`."""
        action: dict[str, Any] = {"type": "scroll"}
        if x is not None and y is not None:
            action["x"], action["y"] = int(x), int(y)
        if delta_x is not None or delta_y is not None:
            if delta_x is not None:
                action["delta_x"] = int(delta_x)
            if delta_y is not None:
                action["delta_y"] = int(delta_y)
        else:
            action["direction"] = direction or "down"
            action["amount"] = int(amount)
        return self.batch([action], **kwargs)

    def wait(self, duration_ms: int = 1000, **kwargs: Any) -> ActionResult:
        """Wait inside the desktop for `duration_ms` milliseconds."""
        return self.batch([{"type": "wait", "duration_ms": int(duration_ms)}], **kwargs)

    def run(
        self,
        command: str | list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        stdin: str | None = None,
        timeout_seconds: int = 45,
        _record: bool = True,
    ) -> ExecResult:
        """Execute a command inside the sealed desktop via receipted POST .../exec."""
        payload: dict[str, Any] = {
            "command": command,
            "timeout_seconds": int(timeout_seconds),
        }
        if cwd is not None:
            payload["cwd"] = cwd
        if env:
            payload["env"] = dict(env)
        if stdin is not None:
            payload["stdin"] = stdin

        t0 = time.monotonic()
        body, _ = self._client.request_json(
            "POST",
            f"/v1/sandboxes/{self.id}/exec",
            json_body=payload,
            timeout_s=timeout_seconds + 15,
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        rid = body.get("room_receipt_id")
        rurl = body.get("room_receipt_url")
        if _record:
            cmd_summary = command if isinstance(command, str) else " ".join(command[:3])
            self._record_step("exec", "exec", rid, rurl, elapsed_ms, f"run: {cmd_summary[:60]}")
        return ExecResult(
            exit_code=int(body.get("exit_code", 0)),
            stdout=str(body.get("stdout", "")),
            stderr=str(body.get("stderr", "")),
            duration_ms=int(body.get("duration_ms") or elapsed_ms),
            receipt_id=rid,
            receipt_url=rurl,
            timed_out=bool(body.get("timed_out", False)),
        )

    def receipts(
        self,
        *,
        include_remote: bool = True,
        verify: bool = False,
        include_evidence: bool = False,
    ) -> ReceiptReport:
        """Return local per-step guest receipt IDs plus optional remote chain & verification."""
        remote: dict[str, Any] | None = None
        verification: dict[str, Any] | None = None
        evidence: dict[str, Any] | None = None

        if include_remote:
            remote, _ = self._client.request_json("GET", f"/v1/sandboxes/{self.id}/receipts")
        if verify:
            verification, _ = self._client.request_json("GET", f"/v1/sandboxes/{self.id}/receipts/verify")
        if include_evidence:
            evidence, _ = self._client.request_json("GET", f"/v1/sandboxes/{self.id}/evidence")

        return ReceiptReport(
            sandbox_id=self.id,
            steps=list(self._steps),
            remote_receipts=remote,
            verification=verification,
            evidence=evidence,
            trust_notice=TRUST_NOTICE_RECEIPTS,
        )

    def viewer_url(
        self,
        *,
        ttl_seconds: int = 900,
        prefer_private_port: bool = True,
    ) -> ViewerLink:
        """Return a live viewer URL with an explicit honest trust warning.

        Prefers an authenticated private port-6080 grant when enabled; falls back to
        reading the Cloudflare quick-tunnel URL from /work/desktop-url.txt.
        """
        if prefer_private_port:
            try:
                body, _ = self._client.request_json(
                    "POST",
                    f"/v1/sandboxes/{self.id}/ports",
                    json_body={"port": 6080, "ttl_seconds": int(ttl_seconds), "public": False},
                )
                url = str(body.get("url_hint") or "")
                if url:
                    return ViewerLink(
                        url=url,
                        mode="port_6080",
                        port_token=body.get("port_token"),
                        link_id=body.get("link_id"),
                        expires_at=body.get("expires_at"),
                        trust_warning=TRUST_NOTICE_VIEWER_PORT,
                    )
            except DesktopAPIError as exc:
                if exc.status_code not in (403, 404, 409, 503):
                    raise

        res = self.run(["cat", "/work/desktop-url.txt"], timeout_seconds=15)
        tunnel_url = res.stdout.strip()
        if res.exit_code != 0 or not tunnel_url:
            raise DesktopNotReadyError(
                503,
                "viewer_not_available",
                "No private port-6080 viewer or /work/desktop-url.txt quick tunnel found for this room.",
            )
        return ViewerLink(
            url=tunnel_url,
            mode="cloudflare_quick_tunnel",
            trust_warning=TRUST_NOTICE_VIEWER_TUNNEL,
        )

    def delete(
        self,
        *,
        wait: bool = True,
        timeout_s: float = 120.0,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Delete the sealed desktop room idempotently and optionally wait for cleanup."""
        idem = idempotency_key or new_idempotency_key("cc-delete")
        t0 = time.monotonic()
        body, _ = self._client.request_json(
            "DELETE",
            f"/v1/sandboxes/{self.id}",
            idempotency_key=idem,
            retry_on_transient=True,
        )
        self._deleted = True

        cleanup_confirmed = bool(
            body.get("state") == "deleted" and body.get("cleanup_state") == "confirmed"
        )
        if wait and not cleanup_confirmed:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                try:
                    view, _ = self._client.request_json("GET", f"/v1/sandboxes/{self.id}")
                except DesktopAPIError as exc:
                    if exc.status_code == 404:
                        cleanup_confirmed = True
                        break
                    raise
                body = view
                if view.get("state") == "deleted":
                    cleanup_confirmed = view.get("cleanup_state") in (None, "confirmed")
                    if cleanup_confirmed:
                        break
                time.sleep(0.5)

        elapsed_ms = (time.monotonic() - t0) * 1000.0
        rid = body.get("delete_receipt_id") or body.get("room_receipt_id")
        self._record_step(
            "delete",
            "api",
            rid if isinstance(rid, str) else None,
            f"/v1/receipts/{rid}" if isinstance(rid, str) and rid else None,
            elapsed_ms,
            f"delete cleanup_confirmed={cleanup_confirmed}",
        )
        return {
            "sandbox_id": self.id,
            "deleted": True,
            "cleanup_confirmed": cleanup_confirmed,
            "latency_ms": round(elapsed_ms, 2),
        }
