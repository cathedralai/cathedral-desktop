# @cathedral/computer

Give an AI agent its own Linux desktop inside a confidential room. This is the TypeScript SDK for Cathedral desktops. It runs on Node 20 or later and has no dependencies.

```js
import { Desktop } from "@cathedral/computer";

const desktop = await Desktop.create({ maxSpendUsd: 0.25 });
try {
  const shot = await desktop.screenshot();
  await shot.save("desktop.png");
  await desktop.click(640, 400);
  await desktop.type("hello from the SDK");
  await desktop.key("Return");
  const result = await desktop.run("uname -a");
  console.log(result.stdout);
} finally {
  await desktop.delete();
}
```

The Python SDK and the MCP server are in the [parent folder](../README.md).

Please read [What is protected, and what is not](#what-is-protected-and-what-is-not) before you put private work on a desktop.

## Contents

- [Install](#install)
- [Sign in](#sign-in)
- [Let Claude drive the desktop](#let-claude-drive-the-desktop)
- [The desktop API](#the-desktop-api)
- [A person takes over](#a-person-takes-over)
- [Cost and lifetime](#cost-and-lifetime)
- [Network](#network)
- [Receipts](#receipts)
- [Watch the desktop](#watch-the-desktop)
- [Errors](#errors)
- [What is protected, and what is not](#what-is-protected-and-what-is-not)
- [Development](#development)

## Install

The package is not on npm yet. Install it from a clone:

```sh
git clone https://github.com/cathedralai/cathedral-desktop
npm install ./cathedral-desktop/sdk/ts
```

The package is an ES module with TypeScript types. Use `import`, not `require`.

## Sign in

You need a Cathedral API key from your account at [cathedral.computer](https://cathedral.computer). The SDK looks for the key in this order and uses the first one it finds:

| Order | Source | Notes |
| --- | --- | --- |
| 1 | `apiKey` option | `Desktop.create({ apiKey })` |
| 2 | `CATHEDRAL_API_KEY` | environment variable |
| 3 | `CTCLI_API_KEY` | environment variable |
| 4 | `CATHEDRAL_KEY_FILE` | path to a file that holds the key on its first line. The file mode must be `600`. |
| 5 | `ctcli` login | `~/.config/cathedral/ctcli.json`, or the file that `CTCLI_CONFIG` names |

The SDK protects the key:

- It sends the key only to the Cathedral API address, and it never follows a redirect with the key.
- It refuses a plain `http://` API address, except for `localhost`. `allowInsecureHttp: true` turns this check off for local tests.
- The client keeps the key in a private field. The key does not appear in error texts, `toString()`, `toJSON()` or `util.inspect()`.

## Let Claude drive the desktop

`AnthropicComputerAdapter` connects Claude's computer-use tool to a desktop. It declares the tool, runs each action that Claude asks for, and returns the results with a fresh screenshot.

```sh
npm install @anthropic-ai/sdk
```

```js
import Anthropic from "@anthropic-ai/sdk";
import { AnthropicComputerAdapter, Desktop } from "@cathedral/computer";

const claude = new Anthropic();
const task = "Open https://example.com in the browser and tell me the title of the page.";

const desktop = await Desktop.create({ maxSpendUsd: 0.5 });
try {
  const adapter = new AnthropicComputerAdapter(desktop);
  const messages = [{ role: "user", content: task }];
  let reply;
  for (let step = 0; step < 20; step++) {
    reply = await claude.messages.create({
      model: "claude-opus-5-5",
      max_tokens: 4096,
      tools: [adapter.toolDefinition()],
      messages,
    });
    messages.push({ role: "assistant", content: reply.content });
    const calls = reply.content.filter((block) => block.type === "tool_use");
    if (calls.length === 0) break;
    messages.push({ role: "user", content: await adapter.handleTurn(calls) });
  }
  console.log(reply.content.filter((block) => block.type === "text").map((block) => block.text).join(""));
} finally {
  await desktop.delete();
}
```

How it works:

- `adapter.toolDefinition()` returns the `tools` entry for Anthropic's computer-use toolset (`computer_toolset_20260801`). Current Claude models use this toolset. It needs no beta header.
- `adapter.handleTurn(calls)` runs every call of one reply in order and returns one result for each call. If one action fails, the later actions of that reply are not run, and Claude is told so.
- An action that fails comes back to Claude as an error result. It does not throw in your loop.
- The adapter reads Claude's coordinates as points on a 1280 by 800 screenshot. If you change `screenshotScale`, also set `displayWidth` and `displayHeight` to the size of the screenshots.
- Older models use the tool versions `computer_20251124` or `computer_20250124`. Pass `toolVersion` to the adapter, call `claude.beta.messages.create`, and add the matching beta header (`computer-use-2025-11-24` or `computer-use-2025-01-24`).

For OpenAI's computer-use model, use `OpenAIComputerAdapter`.

## The desktop API

All calls return a promise.

### Start and stop

| Call | What it does |
| --- | --- |
| `Desktop.create(options)` | Starts a desktop and waits until it is ready. |
| `Desktop.connect(sandboxId, options)` | Attaches to a desktop that already runs. This call is not async. |
| `desktop.delete()` | Deletes the desktop and waits until the cleanup is confirmed. |

`desktop.id` is the id of the room. Always delete in a `finally` block.

### See

```js
const shot = await desktop.screenshot({ format: "jpeg", quality: 80, scale: 100 });
await shot.save("screen.jpg"); // write the image to a file
shot.width;                    // size of the image in pixels
shot.base64;                   // base64 text, for model APIs
shot.receiptId;                // receipt of this step
```

`screenshot()` takes `format` (`"png"` or `"jpeg"`, default PNG), `quality` (JPEG), `scale` (percent, default 100) and `region` (`{ x, y, w, h }`).

### Mouse and keyboard

| Call | What it does |
| --- | --- |
| `desktop.click(x, y)` | Left click. Option: `button` (`"left"`, `"right"` or `"middle"`). |
| `desktop.doubleClick(x, y)`, `desktop.tripleClick(x, y)` | Double and triple click. |
| `desktop.rightClick(x, y)`, `desktop.middleClick(x, y)` | Click with another button. |
| `desktop.move(x, y)` | Moves the pointer. |
| `desktop.drag({ startX, startY, x, y })` | Presses at the start, moves, and releases at the end. |
| `desktop.mouseDown({ x, y })`, `desktop.mouseUp({ x, y })` | Press and release as separate steps. These two take one options object. |
| `desktop.scroll({ x, y, direction: "down", amount: 3 })` | Scrolls at a point. |
| `desktop.type("text")` | Types text. |
| `desktop.key("Return")` | Presses one key or a combination, for example `"ctrl+l"`. |
| `desktop.holdKey("shift", 500)` | Holds a key for a time in milliseconds. |
| `desktop.wait(1000)` | Waits inside the desktop, in milliseconds. |

Mouse coordinates are **desktop pixels**. The desktop is 1280 by 800 by default. A screenshot at `scale: 100` has the same pixels. If you read a point from a smaller screenshot, name the size of that image: `desktop.click(512, 320, { coordinateSpace: [shot.width, shot.height] })`.

### Several actions in one call

```js
const result = await desktop.batch(
  [
    { type: "click", x: 640, y: 80 },
    { type: "type", text: "https://example.com" },
    { type: "key", key: "Return" },
    { type: "wait", duration_ms: 1500 },
  ],
  { includeScreenshot: true },
);
await result.screenshot.save("after.png");
console.log(result.actionsExecuted, result.receiptId);
```

One batch takes 1 to 64 actions.

### Shell

```js
const result = await desktop.run("ls -la /work", { timeoutSeconds: 30 });
console.log(result.exitCode, result.stdout, result.stderr);
```

A string runs through `sh -lc`. An array runs as given. `run()` also takes `cwd`, `env` and `stdin`. A command that ends with a non-zero exit code does not throw. Read `result.exitCode`.

## A person takes over

A person can take control of the desktop through the live view, and give it back. While the person has control, agent input is refused with `DesktopHumanInControlError`, so the agent and the person never act at the same time.

```js
const status = await desktop.takeover({ ttlSeconds: 300 });   // a person takes control
console.log(status.humanInControl, status.expiresAt);

// An agent call can wait for the handback instead of failing:
const pending = desktop.click(200, 150, { waitOnTakeover: true });

await desktop.handback({ leaseId: status.leaseId });           // control goes back to the agent
await pending;
```

`desktop.controlStatus()` tells you who has control. The takeover ends by itself when its time is over.

## Cost and lifetime

A desktop costs money while it runs. By default it stays on until you delete it. These options of `Desktop.create()` keep the cost under your control:

| Option | What it does |
| --- | --- |
| `maxSpendUsd: 0.25` | The most the whole run may cost, in US dollars. The desktop ends when it reaches this limit. |
| `lifetimeSeconds: 1800` | A stop timer. The desktop ends after this time (60 seconds to 24 hours). |
| `keepAlive: false` | Asks for a fixed lifetime. Without `lifetimeSeconds` the SDK asks for one hour. |
| `keepAlive: true` | Asks Cathedral to renew the desktop until you delete it or a limit that you set is reached. |

A desktop also ends when the balance of the account is empty. Accounts that only have free signup credit keep a limit of 24 hours.

Rules that save money:

- Delete in a `finally` block.
- Set `maxSpendUsd` on every desktop that an agent controls.
- `create()` waits up to `waitTimeoutMs` (default 180000) for the desktop. If the wait ends first, `DesktopNotReadyError` names the room id in its message, and the room can still exist. Delete it with `Desktop.connect(roomId).delete()`.

## Network

A desktop starts with the public internet on (`network: "internet"`). This is the only network mode that the API accepts for a desktop today.

`Desktop.create()` also has the values `"allowlist"` and `"deny_all"` and the option `egressAllowlist`. For a desktop the API answers them with `422 template_option_unavailable` and starts nothing. `DesktopAPIError` carries that answer.

A desktop has the size `sealed-4x8`: 4 CPUs and 8 GiB of memory. The API refuses other sizes for a desktop today.

## Receipts

Each step that goes through the API (a screenshot, an input batch, a shell command) returns a receipt id. The receipt records hashes of the request and of the output. It is signed by a key that is made inside the confidential virtual machine that runs the desktop, and the attestation report of the AMD processor commits to that key. A verifier checks the receipts against AMD's certificates, with no Cathedral key in that path.

```js
const report = await desktop.receipts({ verify: true });
for (const step of report.steps) console.log(step.step, step.kind, step.receiptId);
console.log(report.verification);
console.log(report.trustNotice);
```

`verify: true` asks the Cathedral API to verify the chain. For a check of your own, get the attestation evidence with `includeEvidence: true` and verify it against AMD's certificates.

## Watch the desktop

```js
const viewer = await desktop.viewerUrl();
console.log(viewer.url, viewer.mode);
console.log(viewer.trustWarning);
```

`viewerUrl()` returns a link to a live view of the desktop in a browser. A person can also click and type through this view. Read `viewer.trustWarning` before you share the link: it states who can see the screen on that path.

## Errors

All errors are subclasses of `CathedralError`. Each has `statusCode`, `code` and `apiMessage`.

| Error | When |
| --- | --- |
| `DesktopAuthError` | The key is missing, cannot be read, or was refused. |
| `DesktopSoldOutError` | No desktop is free at this moment. Nothing was charged. Try again later. |
| `DesktopNotReadyError` | The desktop did not start, or its display is not up yet. |
| `DesktopControlDisabledError` | The direct desktop endpoints are switched off. With `transport: "auto"` the SDK handles this for you. |
| `DesktopHumanInControlError` | A person has control of the desktop. Nothing was sent. |
| `DesktopInputUncertainError` | An input batch failed after some actions were sent. The SDK never repeats such a batch. Take a screenshot, then decide. `actionsExecuted` tells you how far it got. |
| `DesktopAPIError` | Any other error from the API. |

`transport: "auto"` is the default. The SDK first uses the direct desktop endpoints. If they are switched off, it runs the same actions through the shell endpoint with standard X11 tools inside the room. Both paths return receipts.

## What is protected, and what is not

We state the limits plainly, so that you can decide what to run on a desktop.

**Protected**

- Each desktop is a room inside a confidential virtual machine (AMD SEV-SNP). The processor encrypts the memory of that machine.
- Each API step has a receipt that is signed inside that machine. The receipts can be checked against AMD's certificates.

**Not protected today**

- **Desktops share a machine.** Several rooms, also rooms of other customers, can run in one confidential virtual machine. The room runtime separates them from each other, not the processor. A room has no attestation report of its own: the report is for the machine. See [Isolation and attestation](https://cathedral.computer/docs/sandboxes/isolation/).
- **API calls are readable by Cathedral.** Screenshots, input and shell commands pass through Cathedral's API and broker without end-to-end encryption. Do not describe this SDK as hiding the screen from Cathedral.
- **The live view is readable on its path.** On the private viewer path (`mode: "port_6080"`), Cathedral's edge and broker relay the screen without encryption. On the tunnel path (`mode: "cloudflare_quick_tunnel"`), Cloudflare can see the screen, and any person who has the link can control the desktop.
- **Manual actions have no receipt.** What a person clicks or types in the live view, also during a takeover, does not go through the API, so no receipt records it. The video of the live view is not signed.
- **Receipts cover API steps only.** They cover shell commands, file operations, and the direct screenshot and input calls.

The same statements are in the package as `TRUST_NOTICE_RECEIPTS`, `TRUST_NOTICE_VIEWER_PORT`, `TRUST_NOTICE_VIEWER_TUNNEL` and `TRUST_NOTICE_TAKEOVER`.

## Development

```sh
cd sdk/ts
npm test
```

The tests use Node's own test runner and a local test server. They need no install, no API key, and start no desktop. `tests/readme.test.mjs` checks the code examples in this file.

This is version 0.1.0. The API can still change before 1.0.

License: MIT.
