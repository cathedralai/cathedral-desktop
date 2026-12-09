# `cathedral-computer` (Python SDK & MCP Server)

Python SDK and MCP server for driving Linux desktops inside Cathedral AMD SEV-SNP sealed rooms, with guest-signed Ed25519 receipts on every API step.

> **Status:** Unreleased development package (`sdk/` on a feature branch; not yet published to PyPI). Zero external runtime dependencies (Python 3.10+ stdlib).

## Honest Trust Boundaries (Read First)

- **What guest-signed receipts cover:** Receipts cover `exec`, file operations, and (once enabled) native `/desktop/screenshot` and `/desktop/input` API calls only. Each receipt records `SHA-256` hashes of the request/command and output, signed by the sealed guest key attested in the AMD SEV-SNP report.
- **Live viewer visibility & control:** The current viewer (`--tunnel`) goes through a **Cloudflare quick tunnel**. **Cloudflare sees the screen in plaintext, and anyone holding the viewer link has full control of the desktop.** On the private port-6080 viewer path (when enabled), Cathedral's edge and broker relay the unencrypted VNC WebSocket stream.
- **Manual VNC actions are NOT receipted:** Anything a person clicks or types by hand in the live VNC viewer bypasses the API and produces no room receipt. The VNC screen stream is not signed either.
- **API transit today:** Native `/desktop/*` and plaintext `/exec` transit Cathedral's API and broker in plaintext. Never describe this SDK as hiding the screen from everyone or from Cathedral.

## Install (Local Development)

```sh
pip install -e sdk/
# Optional model SDK extras:
pip install -e "sdk/[anthropic]"
pip install -e "sdk/[openai]"
```

Set `CATHEDRAL_API_KEY` (or point `CATHEDRAL_KEY_FILE` to a `chmod 600` key file, or log in with `ctcli`).

## 10-Line Claude Example

```python
import anthropic
from cathedral_computer import AnthropicComputerAdapter, Desktop

with Desktop.create(size="sealed-4x8", keep_alive=True, max_spend_usd=0.25) as desktop:
    adapter, claude = AnthropicComputerAdapter(desktop), anthropic.Anthropic()
    messages = [{"role": "user", "content": "Open https://example.com in the browser and take a screenshot."}]
    for _ in range(8):
        resp = claude.beta.messages.create(model="claude-sonnet-4-5", max_tokens=1024, tools=[adapter.tool_definition()], messages=messages, betas=["computer-use-2025-01-24"])
        messages.append({"role": "assistant", "content": resp.content})
        tool_uses = [b for b in resp.content if b.type == "tool_use"]
        if not tool_uses:
            break
        messages.append({"role": "user", "content": adapter.handle_turn(tool_uses)})
    desktop.screenshot().save("sealed-page.jpg")
    print("Guest receipts:", desktop.receipts(include_remote=False).step_receipt_ids)
```

## Direct SDK Usage

```python
from cathedral_computer import Desktop

with Desktop.create(size="sealed-4x8", keep_alive=True, max_spend_usd=0.50) as d:
    shot = d.screenshot(format="jpeg", scale=80)
    d.click(512, 64)
    d.type("https://example.com")
    d.key("Return")
    d.scroll(direction="down", amount=3)
    res = d.batch(
        [{"type": "click", "x": 400, "y": 300}, {"type": "type", "text": "hello"}],
        include_screenshot=True,
        coordinate_space=(shot.width, shot.height),
    )
    report = d.receipts(verify=True)
    viewer = d.viewer_url()  # viewer.trust_warning states the exact viewer boundary
```

### Automatic Native -> Exec Fallback

`transport="auto"` (default) tries Cathedral's native `/v1/sandboxes/{id}/desktop/screenshot` and `/desktop/input` endpoints first. When those endpoints are switched off (`503 desktop_control_not_enabled` or `404`), the SDK automatically falls back to receipted `POST /v1/sandboxes/{id}/exec` + `xdotool`/`scrot` on X11 rooms (`DISPLAY=:1`) with zero code changes.

## MCP Server (Claude Code, Codex, Cursor)

Exposes `create`, `screenshot`, `click`, `type`, `key`, `scroll`, `run`, `delete` (plus read-only `receipts` and `viewer_url`):

### Local stdio (Claude Code)
```sh
claude mcp add cathedral-computer -e CATHEDRAL_KEY_FILE=/path/to/cathedral.key -- cathedral-computer-mcp
```

### Remote Streamable HTTP (`/mcp`)
```sh
cathedral-computer-mcp --transport http --host 127.0.0.1 --port 8765
```
Clients authenticate per request with `Authorization: Bearer <cathedral_api_key>`. Sessions are isolated per caller key hash; API keys are never written to disk or logged.

## Tests & Live Benchmark

```sh
# Unit + mock HTTP + adapter + MCP tests (no API key required)
pytest sdk/tests

# Real-room benchmark on your own account (n=3 rooms, 5 steps/room, per-step latency)
CATHEDRAL_API_KEY=<your-key> python3 sdk/tests/live_bench.py --n 3
```
