"""Data models and honest trust notices for cathedral-computer."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

TRUST_NOTICE_RECEIPTS = (
    "Guest-signed receipts cover exec, file, and native desktop screenshot/input API calls only. "
    "Manual actions in the VNC viewer are not receipted, and the viewer screen stream is not signed."
)

TRUST_NOTICE_VIEWER_TUNNEL = (
    "This viewer URL goes through a Cloudflare quick tunnel: Cloudflare sees the screen in plaintext, "
    "anyone with the link has full control of the desktop, and manual VNC actions are not receipted."
)

TRUST_NOTICE_VIEWER_PORT = (
    "This private port-6080 viewer stream is relayed in plaintext by Cathedral's edge and broker "
    "using your port token. Manual VNC actions are not receipted, and the stream is not signed."
)


@dataclass(frozen=True)
class Screenshot:
    """A captured desktop screenshot with dimensions, backend, and guest receipt reference."""

    data: bytes
    media_type: str
    format: Literal["png", "jpeg"]
    width: int
    height: int
    desktop_width: int | None
    desktop_height: int | None
    scale: int
    backend: str
    duration_ms: int
    receipt_id: str | None = None
    receipt_url: str | None = None
    server_timing: dict[str, float] | None = None

    @property
    def base64(self) -> str:
        return base64.b64encode(self.data).decode("ascii")

    @property
    def data_url(self) -> str:
        return f"data:{self.media_type};base64,{self.base64}"

    def save(self, path: str | Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(self.data)
        return out


@dataclass(frozen=True)
class ActionResult:
    """Result of one GUI action or batched input call."""

    ok: bool
    backend: str
    actions_executed: int
    duration_ms: int
    desktop_width: int | None = None
    desktop_height: int | None = None
    cursor: tuple[int, int] | None = None
    screenshot: Screenshot | None = None
    receipt_id: str | None = None
    receipt_url: str | None = None
    server_timing: dict[str, float] | None = None


@dataclass(frozen=True)
class ExecResult:
    """Result of a receipted command execution inside the desktop room."""

    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    receipt_id: str | None = None
    receipt_url: str | None = None
    server_timing: dict[str, float] | None = None
    timed_out: bool = False


@dataclass(frozen=True)
class StepReceipt:
    """One recorded step in a Desktop session's local audit trail."""

    step: int
    kind: Literal["create", "screenshot", "input", "exec", "delete"]
    transport: str
    room_receipt_id: str | None
    room_receipt_url: str | None
    latency_ms: float
    timestamp_utc: str
    summary: str
    server_timing: dict[str, float] | None = None


@dataclass(frozen=True)
class ViewerLink:
    """Live viewer link with explicit transport mode and honest trust notice."""

    url: str
    mode: Literal["port_6080", "cloudflare_quick_tunnel"]
    port_token: str | None = None
    link_id: str | None = None
    expires_at: str | None = None
    trust_warning: str = TRUST_NOTICE_VIEWER_TUNNEL


@dataclass(frozen=True)
class ReceiptReport:
    """Combined local step receipts and remote signed receipt chain for a desktop."""

    sandbox_id: str
    steps: list[StepReceipt] = field(default_factory=list)
    remote_receipts: dict[str, Any] | None = None
    verification: dict[str, Any] | None = None
    evidence: dict[str, Any] | None = None
    trust_notice: str = TRUST_NOTICE_RECEIPTS

    @property
    def step_receipt_ids(self) -> list[str]:
        return [s.room_receipt_id for s in self.steps if s.room_receipt_id]
