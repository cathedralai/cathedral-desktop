# cathedral-computer

Give an AI agent its own Linux desktop inside a confidential room. This is the Python SDK and the MCP server for Cathedral desktops.

```python
from cathedral_computer import Desktop

with Desktop.create(max_spend_usd=0.25) as desktop:
    desktop.screenshot(scale=100).save("desktop.jpg")
    desktop.click(640, 400)
    desktop.type("hello from the SDK")
    desktop.key("Return")
    print(desktop.run("uname -a").stdout)
```

The `with` block deletes the room when it ends, also after an error.

## What you get

- **A full desktop for each agent.** Every desktop is a room inside a confidential virtual machine on AMD SEV-SNP hardware. The processor encrypts the memory of that machine.
- **One small API.** Screenshot, click, type, keys, scroll, drag, and shell commands.
- **Adapters for computer-use models.** Claude and OpenAI computer-use calls map to desktop actions with one line.
- **An MCP server.** Claude Code, Codex, and Cursor can use a desktop as a tool.
- **A receipt for each step.** Each API step returns a receipt that is signed inside the confidential machine. See [Receipts](#receipts).
- **No dependencies.** The package uses the Python standard library only. Python 3.10 or later.

Please read [What is protected, and what is not](#what-is-protected-and-what-is-not) before you put private work on a desktop.

## Contents

- [Install](#install)
- [Sign in](#sign-in)
- [Let Claude drive the desktop](#let-claude-drive-the-desktop)
- [The desktop API](#the-desktop-api)
- [Coordinates](#coordinates)
- [Cost and lifetime](#cost-and-lifetime)
- [Network](#network)
- [Receipts](#receipts)
- [Watch the desktop](#watch-the-desktop)
- [Errors](#errors)
- [MCP server](#mcp-server)
- [What is protected, and what is not](#what-is-protected-and-what-is-not)
- [Python and TypeScript](#python-and-typescript)
- [Development](#development)

## Install

The package is not on PyPI yet. Install it from GitHub:

```sh
pip install "git+https://github.com/cathedralai/cathedral-desktop@main#subdirectory=sdk"
```

To work on the SDK itself, clone the repository and run `pip install -e "sdk/[dev]"`.

## Sign in

You need a Cathedral API key from your account at [cathedral.computer](https://cathedral.computer). The SDK looks for the key in this order and uses the first one it finds:

| Order | Source | Notes |
| --- | --- | --- |
| 1 | `api_key=` argument | `Desktop.create(api_key=...)` |
| 2 | `CATHEDRAL_API_KEY` | environment variable |
| 3 | `CTCLI_API_KEY` | environment variable |
| 4 | `CATHEDRAL_KEY_FILE` | path to a file that holds the key on its first line. The file mode must be `600`. |
| 5 | `ctcli` login | `~/.config/cathedral/ctcli.json`, or the file that `CTCLI_CONFIG` names |

```sh
export CATHEDRAL_API_KEY="..."
```

The SDK sends the key only to the Cathedral API address, and it never follows a redirect with the key.

## Let Claude drive the desktop

`AnthropicComputerAdapter` connects Claude's computer-use tool to a desktop. It declares the tool, runs each action that Claude asks for, and returns the results with a fresh screenshot.

```sh
pip install anthropic
```

```python
import anthropic
from cathedral_computer import AnthropicComputerAdapter, Desktop

claude = anthropic.Anthropic()
task = "Open https://example.com in the browser and tell me the title of the page."

with Desktop.create(max_spend_usd=0.50) as desktop:
    adapter = AnthropicComputerAdapter(desktop)
    messages = [{"role": "user", "content": task}]
    for _ in range(20):
        reply = claude.messages.create(
            model="claude-opus-5-5",
            max_tokens=4096,
            tools=[adapter.tool_definition()],
            messages=messages,
        )
        messages.append({"role": "assistant", "content": reply.content})
        calls = [block for block in reply.content if block.type == "tool_use"]
        if not calls:
            break
        messages.append({"role": "user", "content": adapter.handle_turn(calls)})
    print("".join(block.text for block in reply.content if block.type == "text"))
```

How it works:

- `adapter.tool_definition()` returns the `tools` entry for Anthropic's computer-use toolset (`computer_toolset_20260801`). Current Claude models use this toolset. It needs no beta header.
- `adapter.handle_turn(calls)` runs every call of one reply in order and returns one result for each call. If one action fails, the later actions of that reply are not run, and Claude is told so.
- An action that fails comes back to Claude as an error result. It does not raise in your loop.
- Older models use the tool versions `computer_20251124` or `computer_20250124`. Pass `tool_version=` to the adapter, call `claude.beta.messages.create`, and add the matching beta header (`computer-use-2025-11-24` or `computer-use-2025-01-24`).

For OpenAI's computer-use model, use `OpenAIComputerAdapter`. A complete loop is in [`examples/openai_computer_use.py`](examples/openai_computer_use.py).

## The desktop API

### Start and stop

| Call | What it does |
| --- | --- |
| `Desktop.create(...)` | Starts a desktop and waits until it is ready. Returns a `Desktop`. |
| `Desktop.connect(sandbox_id)` | Attaches to a desktop that already runs. |
| `desktop.delete()` | Deletes the desktop and waits until the cleanup is confirmed. |
| `with Desktop.create(...) as desktop:` | Asks for the delete when the block ends, also after an error. It does not wait for the cleanup and it ignores a delete that fails. Call `desktop.delete()` yourself when you must be sure. |

`desktop.id` is the id of the room. Keep it if you want to attach again later.

### See

```python
shot = desktop.screenshot(format="png", scale=100)
shot.save("screen.png")          # write the image to a file
shot.width, shot.height          # size of the image in pixels
shot.data                        # the image bytes
shot.base64                      # base64 text, for model APIs
shot.receipt_id                  # receipt of this step
```

`screenshot()` takes `format` (`"jpeg"` or `"png"`), `quality` (JPEG, default 75), `scale` (percent, default 80) and `region` (`"X,Y,W,H"`).

### Mouse

| Call | What it does |
| --- | --- |
| `desktop.click(x, y)` | Left click. Options: `button="left" \| "middle" \| "right"`, `count`, `modifiers=["ctrl"]`. |
| `desktop.double_click(x, y)`, `desktop.triple_click(x, y)` | Double and triple click. |
| `desktop.right_click(x, y)`, `desktop.middle_click(x, y)` | Click with another button. |
| `desktop.move(x, y)` | Moves the pointer. |
| `desktop.drag(start_x, start_y, x, y)` | Presses at the start, moves, and releases at the end. `path=[(x, y), ...]` drags along several points. |
| `desktop.mouse_down(x, y)`, `desktop.mouse_up(x, y)` | Press and release as separate steps. |
| `desktop.scroll(x, y, direction="down", amount=3)` | Scrolls at a point. Directions: `up`, `down`, `left`, `right`. |

Without `x` and `y`, a click acts at the current pointer position.

### Keyboard

| Call | What it does |
| --- | --- |
| `desktop.type("text")` | Types text. `delay_ms` sets the pause between keys (default 12). |
| `desktop.key("Return")` | Presses one key or a combination, for example `"ctrl+l"` or `"alt+Tab"`. |
| `desktop.hold_key("shift", 500)` | Holds a key for a time in milliseconds. |
| `desktop.wait(1000)` | Waits inside the desktop, in milliseconds. |

### Several actions in one call

`batch()` sends a list of actions in one request and can return a screenshot of the result. Use it when the steps belong together.

```python
result = desktop.batch(
    [
        {"type": "click", "x": 640, "y": 80},
        {"type": "type", "text": "https://example.com"},
        {"type": "key", "key": "Return"},
        {"type": "wait", "duration_ms": 1500},
    ],
    include_screenshot=True,
)
result.screenshot.save("after.jpg")
print(result.actions_executed, result.receipt_id)
```

Every mouse and keyboard call above is a `batch()` with one action, and takes the same options.

### Shell

```python
result = desktop.run("ls -la /work", timeout_seconds=30)
print(result.exit_code, result.stdout, result.stderr)
```

`run()` takes a string or a list of arguments, and the options `cwd`, `env` and `stdin`. A command that ends with a non-zero exit code does not raise. Read `result.exit_code`.

## Coordinates

Mouse coordinates are **desktop pixels**. The desktop is 1280 by 800 by default (`desktop.desktop_width`, `desktop.desktop_height`).

A screenshot is scaled to 80 percent by default, so a point you read from that image is not a desktop pixel. There are two correct ways to click a point from a screenshot:

```python
# 1. Take the screenshot at full size. Image pixels are desktop pixels.
shot = desktop.screenshot(scale=100)
desktop.click(640, 400)

# 2. Keep the smaller image and name its size. The desktop converts the point.
shot = desktop.screenshot()
desktop.click(512, 320, coordinate_space=(shot.width, shot.height))
```

The model adapters do this conversion for you.

## Cost and lifetime

A desktop costs money while it runs. By default it stays on until you delete it. These options of `Desktop.create()` keep the cost under your control:

| Option | What it does |
| --- | --- |
| `max_spend_usd=0.25` | The most the whole run may cost, in US dollars. The desktop ends when it reaches this limit. |
| `lifetime_seconds=1800` | A stop timer. The desktop ends after this time (60 seconds to 24 hours). |
| `keep_alive=False` | Asks for a fixed lifetime. Without `lifetime_seconds` the SDK asks for one hour. |
| `keep_alive=True` | Asks Cathedral to renew the desktop until you delete it or a limit that you set is reached. |

A desktop also ends when the balance of the account is empty. Accounts that only have free signup credit keep a limit of 24 hours.

Rules that save money:

- Use the `with` block, or call `desktop.delete()` in a `finally` block.
- Set `max_spend_usd` on every desktop that an agent controls.
- `create()` waits up to `wait_timeout_s` (default 180) for the desktop. If the wait ends first, `DesktopNotReadyError` names the room id in its message, and the room can still exist. Delete it with `Desktop.connect(room_id).delete()`.

Other options of `create()`: `labels` (your own tags) and `wait=False` (return before the desktop is ready).

A desktop has the size `sealed-4x8`: 4 CPUs and 8 GiB of memory. `create()` has a `size` option, but the API refuses other sizes for a desktop today.

## Network

A desktop starts with the public internet on (`network="internet"`). This is the only network mode that the API accepts for a desktop today.

`Desktop.create()` also has the values `"allowlist"` and `"deny_all"` and the option `egress_allowlist`. For a desktop the API answers them with `422 template_option_unavailable` and starts nothing. `DesktopAPIError` carries that answer.

## Receipts

Each step that goes through the API (a screenshot, an input batch, a shell command) returns a receipt id. The receipt records hashes of the request and of the output. It is signed by a key that is made inside the confidential virtual machine that runs the desktop, and the attestation report of the AMD processor commits to that key. A verifier checks the receipts against AMD's certificates, with no Cathedral key in that path.

```python
report = desktop.receipts(verify=True)
for step in report.steps:
    print(step.step, step.kind, step.room_receipt_id)
print(report.verification)
print(report.trust_notice)
```

- `report.steps` lists the steps this `Desktop` object made, with the receipt id of each.
- `report.remote_receipts` is the receipt chain as the room reports it.
- `verify=True` asks the Cathedral API to verify the chain. For a check of your own, get the attestation evidence with `include_evidence=True` and verify it against AMD's certificates.
- `report.trust_notice` states what receipts cover. The same text is in the next sections.

## Watch the desktop

```python
viewer = desktop.viewer_url()
print(viewer.url)
print(viewer.trust_warning)
```

`viewer_url()` returns a link to a live view of the desktop in a browser. A person can also click and type through this view. Read `viewer.trust_warning` before you share the link: it states who can see the screen on that path. `viewer.mode` tells you which path the link uses.

## Errors

All errors are subclasses of `CathedralError`.

| Error | When |
| --- | --- |
| `DesktopAuthError` | The key is missing, cannot be read, or was refused. |
| `DesktopSoldOutError` | No desktop is free at this moment. Nothing was charged. Try again later. |
| `DesktopNotReadyError` | The desktop did not start, or its display is not up yet. |
| `DesktopControlDisabledError` | The direct desktop endpoints are switched off. With `transport="auto"` the SDK handles this for you. |
| `DesktopInputUncertainError` | An input batch failed after some actions were sent. The SDK never repeats such a batch. Take a screenshot, then decide. `actions_executed` tells you how far it got. |
| `DesktopAPIError` | Any other error from the API. It has `status_code`, `code` and `message`. |

```python
from cathedral_computer import Desktop, DesktopInputUncertainError, DesktopSoldOutError

try:
    desktop = Desktop.create(max_spend_usd=0.25)
except DesktopSoldOutError:
    raise SystemExit("No desktop is free at this moment. Try again in a minute.")

with desktop:
    try:
        desktop.batch([{"type": "click", "x": 100, "y": 100}, {"type": "type", "text": "hello"}])
    except DesktopInputUncertainError as error:
        print("The batch stopped after", error.actions_executed, "actions.")
        desktop.screenshot().save("check-before-retry.jpg")
```

### Transport

`transport="auto"` is the default. The SDK first uses the direct desktop endpoints. If they are switched off, it runs the same actions through the shell endpoint with standard X11 tools inside the room. Both paths return receipts. `desktop.active_transport` tells you which path is in use. Set `transport="native"` or `transport="exec"` to force one path.

## MCP server

The package installs the command `cathedral-computer-mcp`. It gives an MCP client these tools: `create`, `screenshot`, `click`, `type`, `key`, `scroll`, `run`, `delete`, `receipts` and `viewer_url`.

**Claude Code (stdio):**

```sh
claude mcp add cathedral-computer -e CATHEDRAL_KEY_FILE=/path/to/cathedral.key -- cathedral-computer-mcp
```

**HTTP on your own machine:**

```sh
cathedral-computer-mcp --transport http --host 127.0.0.1 --port 8765
```

The server answers MCP requests at `POST /mcp`. Each request carries the caller's key as `Authorization: Bearer <cathedral_api_key>`. Desktops are kept apart for each key. The server does not write keys to disk or to logs.

| Option | What it does |
| --- | --- |
| `--transport stdio \| http` | `stdio` is the default. |
| `--host`, `--port` | Where the HTTP server listens. Default `127.0.0.1:8765`. |
| `--api-base` | Another Cathedral API address. |
| `--allow-env-key` | HTTP only. Uses `CATHEDRAL_API_KEY` when a request has no `Authorization` header. |

Limits today: the HTTP mode has no TLS, so keep it on `127.0.0.1` or put your own gateway in front of it. The server does not delete desktops when it stops. Call the `delete` tool, and set `max_spend_usd` when you create.

## What is protected, and what is not

We state the limits plainly, so that you can decide what to run on a desktop.

**Protected**

- Each desktop is a room inside a confidential virtual machine (AMD SEV-SNP). The processor encrypts the memory of that machine.
- Each API step has a receipt that is signed inside that machine. The receipts can be checked against AMD's certificates.

**Not protected today**

- **Desktops share a machine.** Several rooms, also rooms of other customers, can run in one confidential virtual machine. The room runtime separates them from each other, not the processor. A room has no attestation report of its own: the report is for the machine. See [Isolation and attestation](https://cathedral.computer/docs/sandboxes/isolation/).
- **API calls are readable by Cathedral.** Screenshots, input and shell commands pass through Cathedral's API and broker without end-to-end encryption. Do not describe this SDK as hiding the screen from Cathedral.
- **The live view is readable on its path.** On the private viewer path, Cathedral's edge and broker relay the screen without encryption. On the tunnel path, the link goes through a Cloudflare quick tunnel: Cloudflare can see the screen, and any person who has the link can control the desktop. `viewer.trust_warning` tells you which case you have.
- **Manual actions have no receipt.** What a person clicks or types in the live view does not go through the API, so no receipt records it. The video of the live view is not signed.
- **Receipts cover API steps only.** They cover shell commands, file operations, and the direct screenshot and input calls.

The same statements are in the package as `TRUST_NOTICE_RECEIPTS`, `TRUST_NOTICE_VIEWER_PORT` and `TRUST_NOTICE_VIEWER_TUNNEL`.

## Python and TypeScript

The TypeScript SDK is in [`ts/`](ts/README.md). It has the same calls with camelCase names. The differences today:

| | Python | TypeScript |
| --- | --- | --- |
| Calls | Blocking | `async` |
| Screenshot default | JPEG, scale 80 | PNG, scale 100 |
| Human takeover (`takeover`, `handback`) | Not yet | Yes |
| Plain `http://` API address | Accepted. Use it for local tests only. | Refused, except for `localhost` |
| MCP server | Yes | No |

## Development

```sh
git clone https://github.com/cathedralai/cathedral-desktop
cd cathedral-desktop/sdk
pip install -e ".[dev]"
pytest
```

The tests use a local test server. They need no API key and start no desktop. The code examples in this file are run by `tests/test_readme_examples.py`, so they stay correct.

`tests/live_bench.py` starts real desktops on your own account and measures each step. It costs money:

```sh
CATHEDRAL_API_KEY="..." python tests/live_bench.py --n 3
```

Layout:

| Path | Content |
| --- | --- |
| `src/cathedral_computer/desktop.py` | `Desktop` |
| `src/cathedral_computer/adapters.py` | Claude and OpenAI adapters |
| `src/cathedral_computer/mcp_server.py` | MCP server |
| `src/cathedral_computer/client.py`, `errors.py`, `models.py` | HTTP client, errors, result types |
| `examples/` | Complete agent loops |
| `ts/` | TypeScript SDK |

This is version 0.1.0. The API can still change before 1.0.

License: MIT.
