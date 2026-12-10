"""cathedral-computer: Python SDK & MCP server for Cathedral sealed desktops."""

from .adapters import AnthropicComputerAdapter, OpenAIComputerAdapter
from .client import CathedralHTTPClient, SDK_VERSION
from .desktop import Desktop
from .errors import (
    CathedralError,
    DesktopAPIError,
    DesktopAuthError,
    DesktopControlDisabledError,
    DesktopInputUncertainError,
    DesktopNotReadyError,
    DesktopSoldOutError,
)
from .mcp_server import DesktopMCPHandler, build_http_server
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

__version__ = SDK_VERSION

__all__ = [
    "ActionResult",
    "AnthropicComputerAdapter",
    "CathedralError",
    "CathedralHTTPClient",
    "Desktop",
    "DesktopAPIError",
    "DesktopAuthError",
    "DesktopControlDisabledError",
    "DesktopInputUncertainError",
    "DesktopMCPHandler",
    "DesktopNotReadyError",
    "DesktopSoldOutError",
    "ExecResult",
    "OpenAIComputerAdapter",
    "ReceiptReport",
    "Screenshot",
    "StepReceipt",
    "TRUST_NOTICE_RECEIPTS",
    "TRUST_NOTICE_VIEWER_PORT",
    "TRUST_NOTICE_VIEWER_TUNNEL",
    "ViewerLink",
    "__version__",
    "build_http_server",
]
