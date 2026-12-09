# Cathedral Computer Use SDK (TypeScript / ESM)

Zero-dependency TypeScript/ESM SDK for driving Cathedral sealed desktops on Node 20+ using native `fetch`.

## Trust Boundary and Honest Scope

Read these boundaries before deploying:

- **What receipts cover:** Guest-signed receipts cover `exec`, file, and native desktop screenshot/input API calls only.
- **Live viewer boundary:** When `viewerUrl()` falls back to `/work/desktop-url.txt`, the URL goes through a Cloudflare quick tunnel: Cloudflare sees the screen in plaintext and anyone with the link has full control of the desktop. On the private port-6080 viewer path (when enabled), Cathedral's edge and broker relay the unencrypted VNC WebSocket stream using your port token.
- **Manual VNC actions are NOT receipted:** Anything a human clicks or types directly in the live VNC viewer (including during takeover) bypasses the API and produces no room receipt. The VNC screen stream is not signed.
- **API transit today:** Native `/desktop/*` and plaintext `/exec` calls transit Cathedral's API and broker in plaintext. Never claim this SDK hides the screen from Cathedral or from everyone.

## Requirements

- Node 20+ (uses native `fetch` and `node --test`, zero npm dependencies required).
- Set `CATHEDRAL_API_KEY`, point `CATHEDRAL_KEY_FILE` to a `chmod 600` key file, pass `apiKey`, or log in with `ctcli`.

## 10-Line Claude Example

See [examples/claude_10_lines.mjs](./examples/claude_10_lines.mjs):

```js
import Anthropic from "@anthropic-ai/sdk";
import { AnthropicComputerAdapter, Desktop } from "@cathedral/computer";

const desktop = await Desktop.create({ size: "sealed-4x8", maxSpendUsd: 0.25 });
try {
  const [adapter, claude] = [new AnthropicComputerAdapter(desktop), new Anthropic()];
  const messages = [{ role: "user", content: "Open https://example.com in the browser and take a screenshot." }];
  for (let step = 0; step < 8; step++) {
    const resp = await claude.beta.messages.create({ model: "claude-sonnet-4-5", max_tokens: 1024, tools: [adapter.toolDefinition()], messages, betas: ["computer-use-2025-01-24"] });
    messages.push({ role: "assistant", content: resp.content });
    const toolUses = resp.content.filter((b) => b.type === "tool_use");
    if (!toolUses.length) break;
    messages.push({ role: "user", content: await adapter.handleTurn(toolUses) });
  }
  await (await desktop.screenshot()).save("sealed-page.png");
  console.log("Guest receipts:", (await desktop.receipts({ includeRemote: false })).stepReceiptIds);
} finally {
  await desktop.delete();
}
```

## Direct SDK Usage

```js
import { Desktop } from "./src/index.mjs";

const desktop = await Desktop.create({ size: "sealed-4x8", maxSpendUsd: 0.50 });
try {
  const shot = await desktop.screenshot({ format: "jpeg", scale: 80 });
  await desktop.click(512, 64);
  await desktop.doubleClick(512, 64);
  await desktop.type("https://example.com");
  await desktop.key("Return");
  await desktop.scroll({ direction: "down", amount: 3 });
  await desktop.drag({ startX: 100, startY: 100, x: 400, y: 300 });
  const res = await desktop.batch(
    [{ type: "click", x: 400, y: 300 }, { type: "type", text: "hello" }],
    { includeScreenshot: true, coordinateSpace: [shot.width, shot.height] },
  );
  const report = await desktop.receipts({ verify: true });
  const viewer = await desktop.viewerUrl(); // viewer.trustWarning states the exact viewer boundary
} finally {
  await desktop.delete();
}
```

## Automatic Native -> Exec Fallback

`transport: "auto"` (default) tries Cathedral's native `GET /v1/sandboxes/{id}/desktop/screenshot` and `POST /v1/sandboxes/{id}/desktop/input` endpoints first. When those endpoints return `503 desktop_control_not_enabled` or `404`, the SDK automatically falls back to receipted `POST /v1/sandboxes/{id}/exec` + `xdotool`/`scrot` (payload sent via stdin JSON, zero shell interpolation).

## Human Takeover and Handback (`409 desktop_human_in_control`)

```js
const status = await desktop.takeover({ ttlSeconds: 300 });
// Agent calls with waitOnTakeover: true pause on 409 desktop_human_in_control
// and resume cleanly once handback() returns control to the agent:
const res = await desktop.click(200, 150, { waitOnTakeover: true });
await desktop.handback({ leaseId: status.leaseId });
```

## Safe Failure and Security Semantics

- **Never auto-retries uncertain input failures:** `DesktopInputUncertainError` (for example HTTP `502` with `input_sent: true` and partial `actions_executed`) is always surfaced immediately so the caller or model takes a fresh screenshot before deciding what to do.
- **Never follows redirects with `Authorization`:** All HTTP calls use `redirect: "manual"` and reject `3xx` responses so bearer tokens are never sent to another origin.
- **Never prints API keys:** `CathedralHTTPClient` stores the API key in a private field, redacts it from error strings, and omits it from `toString()`, `toJSON()`, and `util.inspect()`.

## Running Tests

```sh
node --test sdk/ts/tests/*.test.mjs
```
