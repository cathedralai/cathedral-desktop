"""Zero-dependency HTTP client for Cathedral's sandbox and desktop APIs.

Security properties:
- Never follows redirects (prevents Authorization header leakage).
- Always sends an explicit User-Agent (avoids Cloudflare 403 1010 on Python-urllib).
- Never logs, formats, or exposes API keys in repr() or exceptions.
- Enforces 0600 permissions when reading CATHEDRAL_KEY_FILE on POSIX hosts.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from .errors import (
    DesktopAPIError,
    DesktopAuthError,
    DesktopControlDisabledError,
    DesktopInputUncertainError,
    DesktopNotReadyError,
    DesktopSoldOutError,
)

SDK_VERSION = "0.1.0"
DEFAULT_API_BASE = "https://cathedral.computer"
USER_AGENT = f"cathedral-computer-python/{SDK_VERSION}"
CLIENT_HEADER = f"cathedral-computer-python/{SDK_VERSION}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects so Bearer tokens are never resent to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _read_ctcli_config() -> dict[str, Any]:
    raw_path = os.environ.get("CTCLI_CONFIG") or "~/.config/cathedral/ctcli.json"
    path = Path(raw_path).expanduser()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("auth") if isinstance(data, dict) and isinstance(data.get("auth"), dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_key_file(path_str: str) -> str:
    path = Path(path_str).expanduser()
    if not path.is_file():
        raise DesktopAuthError(f"CATHEDRAL_KEY_FILE does not exist: {path}")
    if os.name == "posix":
        st = path.stat()
        if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise DesktopAuthError(
                f"CATHEDRAL_KEY_FILE {path} is group/world-readable; run chmod 600 on it."
            )
    key = path.read_text(encoding="utf-8").strip().splitlines()[0].strip()
    if not key:
        raise DesktopAuthError(f"CATHEDRAL_KEY_FILE {path} is empty.")
    return key


def resolve_credentials(
    api_key: str | None = None,
    api_base: str | None = None,
) -> tuple[str, str]:
    """Resolve (api_key, api_base) from args, env vars, key file, or ctcli login."""
    auth_cfg = _read_ctcli_config()
    resolved_key = (
        api_key
        or os.environ.get("CATHEDRAL_API_KEY")
        or os.environ.get("CTCLI_API_KEY")
        or (
            _read_key_file(os.environ["CATHEDRAL_KEY_FILE"])
            if os.environ.get("CATHEDRAL_KEY_FILE")
            else None
        )
        or (auth_cfg.get("api_key") if isinstance(auth_cfg.get("api_key"), str) else None)
    )
    if not resolved_key:
        raise DesktopAuthError(
            "No Cathedral API key found. Set CATHEDRAL_API_KEY, CATHEDRAL_KEY_FILE, "
            "pass api_key=..., or log in with ctcli."
        )

    resolved_base = (
        api_base
        or os.environ.get("CATHEDRAL_API_BASE")
        or os.environ.get("CTCLI_API_BASE")
        or (auth_cfg.get("api_base") if isinstance(auth_cfg.get("api_base"), str) else None)
        or DEFAULT_API_BASE
    ).rstrip("/")
    if resolved_base in (
        "https://cathedral.computer/api/workers",
        "https://www.cathedral.computer/api/workers",
    ):
        resolved_base = resolved_base[: -len("/api/workers")]
    return resolved_key.strip(), resolved_base


def new_idempotency_key(prefix: str = "cc") -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


_SERVER_TIMING_RE = re.compile(r"\b([a-z_]{1,32});dur=(\d+(?:\.\d+)?)")


def parse_server_timing(header: str | None) -> dict[str, float]:
    """Parse W3C Server-Timing durations (e.g. ``db;dur=12.3, broker;dur=450.0, box;dur=80, total;dur=470.2``)."""
    if not header or not isinstance(header, str):
        return {}
    out: dict[str, float] = {}
    for match in _SERVER_TIMING_RE.finditer(header):
        try:
            out[match.group(1)] = round(float(match.group(2)), 2)
        except ValueError:
            continue
    return out


def _extract_error(status: int, raw: bytes) -> tuple[str, str, dict[str, Any]]:
    text = raw.decode("utf-8", errors="replace").strip()
    try:
        parsed = json.loads(text) if text else {}
    except json.JSONDecodeError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {"raw": text[:400]}
    detail = parsed.get("detail") if isinstance(parsed.get("detail"), dict) else parsed
    code = str(detail.get("error") or parsed.get("error") or f"http_{status}")
    msg = str(detail.get("message") or parsed.get("message") or text[:400] or f"HTTP {status}")
    return code, msg, detail


def _raise_api_error(
    status: int,
    raw: bytes,
    *,
    idempotency_key: str | None = None,
) -> None:
    code, msg, detail = _extract_error(status, raw)
    if status == 401:
        raise DesktopAuthError(f"HTTP {status} ({code}): {msg}")
    if status == 403:
        if code.endswith("_disabled") or code.endswith("_not_enabled"):
            raise DesktopAPIError(status, code, msg, detail=detail, idempotency_key=idempotency_key)
        raise DesktopAuthError(f"HTTP {status} ({code}): {msg}")
    if status == 503 and code == "desktop_control_not_enabled":
        raise DesktopControlDisabledError(
            status, code, msg, detail=detail, idempotency_key=idempotency_key
        )
    if status == 503 and code == "desktop_not_ready":
        raise DesktopNotReadyError(status, code, msg, detail=detail, idempotency_key=idempotency_key)
    if status == 502 and code == "desktop_input_failed" and detail.get("input_sent", True):
        raise DesktopInputUncertainError(
            status,
            code,
            msg,
            actions_executed=int(detail.get("actions_executed") or 0),
            detail=detail,
        )
    if (
        status in (429, 503)
        and (
            detail.get("sold_out") is True
            or "sold_out" in code
            or "capacity" in code
        )
    ):
        raise DesktopSoldOutError(status, code, msg, detail=detail, idempotency_key=idempotency_key)
    raise DesktopAPIError(status, code, msg, detail=detail, idempotency_key=idempotency_key)


class CathedralHTTPClient:
    """Minimal authenticated JSON/binary HTTP client for Cathedral APIs."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        api_base: str | None = None,
        timeout_s: float = 60.0,
        unsealed_opt_out: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        key, base = resolve_credentials(api_key=api_key, api_base=api_base)
        self._api_key = key
        self.api_base = base
        self.timeout_s = timeout_s
        self.unsealed_opt_out = unsealed_opt_out
        self._extra_headers = dict(extra_headers or {})
        self._opener = urllib.request.build_opener(_NoRedirect)

    def __repr__(self) -> str:
        return f"CathedralHTTPClient(api_base={self.api_base!r})"

    def request_raw(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        accept: str = "application/json",
        timeout_s: float | None = None,
        retry_on_transient: bool = False,
    ) -> tuple[int, dict[str, str], bytes]:
        url = self.api_base + path
        if params:
            clean = {k: str(v) for k, v in params.items() if v is not None}
            if clean:
                url = f"{url}?{urllib.parse.urlencode(clean)}"

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": accept,
            "User-Agent": USER_AGENT,
            "X-Cathedral-Client": CLIENT_HEADER,
            **self._extra_headers,
        }
        if self.unsealed_opt_out:
            headers["X-Cathedral-Unsealed"] = "1"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        data: bytes | None = None
        if json_body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(json_body).encode("utf-8")

        attempts = 2 if retry_on_transient else 1
        effective_timeout = timeout_s or self.timeout_s
        for attempt in range(1, attempts + 1):
            req = urllib.request.Request(url, data=data, method=method.upper(), headers=headers)
            try:
                with self._opener.open(req, timeout=effective_timeout) as resp:
                    status = int(resp.status)
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    return status, resp_headers, resp.read()
            except urllib.error.HTTPError as err:
                raw = err.read()
                if retry_on_transient and err.code in (502, 504) and attempt < attempts:
                    time.sleep(0.5)
                    continue
                _raise_api_error(int(err.code), raw, idempotency_key=idempotency_key)
            except urllib.error.URLError as err:
                if retry_on_transient and attempt < attempts:
                    time.sleep(0.5)
                    continue
                raise DesktopAPIError(
                    0,
                    "network_error",
                    f"Request to {path} failed: {err.reason}",
                    idempotency_key=idempotency_key,
                ) from err
        raise AssertionError("unreachable")

    def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        timeout_s: float | None = None,
        retry_on_transient: bool = False,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        status, headers, raw = self.request_raw(
            method,
            path,
            params=params,
            json_body=json_body,
            idempotency_key=idempotency_key,
            accept="application/json",
            timeout_s=timeout_s,
            retry_on_transient=retry_on_transient,
        )
        if status == 204 or not raw:
            return {}, headers
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DesktopAPIError(
                status, "invalid_json", f"API returned non-JSON response on {path}"
            ) from exc
        return (parsed if isinstance(parsed, dict) else {"items": parsed}), headers
