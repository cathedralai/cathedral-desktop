import assert from "node:assert/strict";
import test from "node:test";

import {
  AnthropicComputerAdapter,
  Desktop,
  OpenAIComputerAdapter,
} from "../src/index.mjs";
import { startMockServer } from "./mock_server.mjs";

test("AnthropicComputerAdapter fuses multi-action turn + trailing screenshot into 1 batch call", async () => {
  const mock = await startMockServer();
  try {
    const d = Desktop.connect("sb-test-001", { apiKey: "cc_test_key", apiBase: mock.baseUrl });
    const adapter = new AnthropicComputerAdapter(d, {
      toolVersion: "computer_20250124",
      displayWidth: 1280,
      displayHeight: 800,
      settleMs: 0,
    });

    const def = adapter.toolDefinition();
    assert.equal(def.type, "computer_20250124");
    assert.equal(def.name, "computer");
    assert.equal(def.display_width_px, 1280);

    const results = await adapter.handleTurn([
      { id: "tu_1", name: "computer", input: { action: "mouse_move", coordinate: [200, 100] } },
      { id: "tu_2", name: "computer", input: { action: "left_click", coordinate: [200, 100] } },
      { id: "tu_3", name: "computer", input: { action: "type", text: "https://example.com" } },
      { id: "tu_4", name: "computer", input: { action: "screenshot" } },
    ]);

    assert.equal(results.length, 4);
    assert.equal(results[3].tool_use_id, "tu_4");
    assert.equal(results[3].content[0].type, "image");

    const inputCalls = mock.state.requests.filter((r) => r.path.endsWith("/desktop/input"));
    const shotCalls = mock.state.requests.filter((r) => r.path.endsWith("/desktop/screenshot"));
    assert.equal(inputCalls.length, 1, "All 3 actions + trailing screenshot must fuse into 1 /desktop/input call");
    assert.equal(shotCalls.length, 0);
    assert.equal(inputCalls[0].body.actions.length, 3);
    assert.equal(inputCalls[0].body.include_screenshot, true);

    // cursor_position uses last cursor reported by the batch response.
    const posRes = await adapter.handle({ id: "tu_pos", input: { action: "cursor_position" } });
    assert.equal(posRes.content[0].text, "X=420,Y=210");

    // left_click_drag must emit #2584 wire schema (start_x/start_y + x/y, not end_x/end_y).
    const dragRes = await adapter.handle({
      id: "tu_drag",
      input: { action: "left_click_drag", start_coordinate: [10, 20], coordinate: [300, 250] },
    });
    assert.notEqual(dragRes.is_error, true);
    const dragReq = mock.state.requests.filter((r) => r.path.endsWith("/desktop/input")).at(-1);
    assert.deepEqual(dragReq.body.actions[0], {
      type: "drag",
      start_x: 10,
      start_y: 20,
      x: 300,
      y: 250,
      button: "left",
    });
  } finally {
    await mock.close();
  }
});

test("AnthropicComputerAdapter surfaces uncertain input error as is_error without retrying", async () => {
  const mock = await startMockServer();
  mock.state.inputFailure = {
    status: 502,
    body: {
      detail: {
        error: "desktop_input_failed",
        message: "lost connection",
        input_sent: true,
        actions_executed: 1,
      },
    },
  };
  try {
    const d = Desktop.connect("sb-test-001", { apiKey: "cc_test_key", apiBase: mock.baseUrl });
    const adapter = new AnthropicComputerAdapter(d, { settleMs: 0 });
    const out = await adapter.handle({ id: "tu_err", input: { action: "left_click", coordinate: [10, 10] } });
    assert.equal(out.is_error, true);
    assert.match(out.content[0].text, /1 actions may have executed/);
    assert.equal(mock.state.requests.filter((r) => r.path.endsWith("/desktop/input")).length, 1);
  } finally {
    await mock.close();
  }
});

test("OpenAIComputerAdapter handles actions and enforces pending_safety_checks approval hook", async () => {
  const mock = await startMockServer();
  try {
    const d = Desktop.connect("sb-test-001", { apiKey: "cc_test_key", apiBase: mock.baseUrl });
    const adapter = new OpenAIComputerAdapter(d, {
      displayWidth: 1280,
      displayHeight: 800,
      settleMs: 0,
    });

    const def = adapter.toolDefinition();
    assert.equal(def.type, "computer_use_preview");
    assert.equal(def.environment, "linux");

    // Pending safety check without hook must refuse BEFORE executing input.
    await assert.rejects(
      () =>
        adapter.handle({
          call_id: "call_unsafe",
          action: { type: "click", x: 50, y: 50, button: "left" },
          pending_safety_checks: [{ id: "chk_1", code: "sensitive_domain", message: "confirm?" }],
        }),
      /pending_safety_checks/,
    );
    assert.equal(mock.state.requests.filter((r) => r.path.endsWith("/desktop/input")).length, 0);

    // Hook returning false must also refuse.
    await assert.rejects(
      () =>
        adapter.handle(
          {
            call_id: "call_denied",
            action: { type: "click", x: 50, y: 50, button: "left" },
            pending_safety_checks: [{ id: "chk_2", code: "sensitive_domain", message: "confirm?" }],
          },
          { onSafetyCheck: () => false },
        ),
      /rejected/,
    );
    assert.equal(mock.state.requests.filter((r) => r.path.endsWith("/desktop/input")).length, 0);

    // Hook returning true executes and acknowledges safety checks.
    const out = await adapter.handle(
      {
        call_id: "call_ok",
        action: { type: "drag", path: [{ x: 10, y: 10 }, { x: 100, y: 100 }] },
        pending_safety_checks: [{ id: "chk_3", code: "sensitive_domain", message: "confirm?" }],
      },
      { onSafetyCheck: () => true },
    );
    assert.equal(out.type, "computer_call_output");
    assert.equal(out.call_id, "call_ok");
    assert.equal(out.acknowledged_safety_checks.length, 1);
    assert.equal(out.acknowledged_safety_checks[0].id, "chk_3");
    assert.equal(out.output.type, "input_image");
    assert.ok(out.output.image_url.startsWith("data:image/png;base64,"));

    // Also cover screenshot, keypress, scroll, type, wait.
    const shotOut = await adapter.handle({ call_id: "call_shot", action: { type: "screenshot" } });
    assert.equal(shotOut.output.type, "input_image");

    const keyOut = await adapter.handle({ call_id: "call_key", action: { type: "keypress", keys: ["CTRL", "L"] } });
    assert.equal(keyOut.call_id, "call_key");

    const scrollOut = await adapter.handle({
      call_id: "call_scroll",
      action: { type: "scroll", x: 300, y: 300, scroll_x: 0, scroll_y: 4 },
    });
    assert.equal(scrollOut.call_id, "call_scroll");
  } finally {
    await mock.close();
  }
});

test("AnthropicComputerAdapter.handleTurn does not duplicate tool_result ids when trailing screenshot fails", async () => {
  const mock = await startMockServer();
  mock.state.omitBatchScreenshot = true;
  mock.state.screenshotFailure = {
    status: 409,
    body: {
      detail: {
        error: "desktop_human_in_control",
        message: "human took over before screenshot",
        holder: "user-42",
        lease_id: "lease-1",
      },
    },
  };
  try {
    const d = Desktop.connect("sb-test-001", { apiKey: "cc_test_key", apiBase: mock.baseUrl });
    const adapter = new AnthropicComputerAdapter(d, { settleMs: 0 });

    const results = await adapter.handleTurn([
      { id: "tu_a", name: "computer", input: { action: "left_click", coordinate: [100, 120] } },
      { id: "tu_b", name: "computer", input: { action: "screenshot" } },
    ]);

    assert.equal(results.length, 2, "Must emit exactly one tool_result per tool_use");
    assert.deepEqual(
      results.map((r) => r.tool_use_id),
      ["tu_a", "tu_b"],
      "tool_use_id values must be unique and in order",
    );
    assert.notEqual(results[0].is_error, true, "Executed click must not be falsely reported as failed");
    assert.equal(results[1].is_error, true, "Failed trailing screenshot must report is_error");
    assert.match(results[1].content[0].text, /human took over before screenshot/);

    assert.equal(mock.state.requests.filter((r) => r.path.endsWith("/desktop/input")).length, 1);
    assert.equal(mock.state.requests.filter((r) => r.path.endsWith("/desktop/screenshot")).length, 1);
  } finally {
    await mock.close();
  }
});

test("AnthropicComputerAdapter.handleTurn all-or-nothing preflight sends 0 calls on malformed turn", async () => {
  const mock = await startMockServer();
  try {
    const d = Desktop.connect("sb-test-001", { apiKey: "cc_test_key", apiBase: mock.baseUrl });
    const adapter = new AnthropicComputerAdapter(d, { settleMs: 0 });

    // [left_click, bogus]: must fail preflight with 0 HTTP requests sent.
    const results = await adapter.handleTurn([
      { id: "tu_click", name: "computer", input: { action: "left_click", coordinate: [50, 60] } },
      { id: "tu_bogus", name: "computer", input: { action: "bogus" } },
    ]);
    assert.equal(results.length, 2);
    assert.deepEqual(results.map((r) => r.tool_use_id), ["tu_click", "tu_bogus"]);
    assert.equal(results[0].is_error, true);
    assert.equal(results[1].is_error, true);
    assert.match(results[0].content[0].text, /Unsupported Anthropic computer action: bogus/);
    assert.equal(mock.state.requests.length, 0, "Malformed turn must send zero network/batch calls");

    // [left_click, mouse_move without coordinate]: also rejected in preflight with 0 requests.
    const missingCoordResults = await adapter.handleTurn([
      { id: "tu_click_2", name: "computer", input: { action: "left_click", coordinate: [10, 20] } },
      { id: "tu_move_bad", name: "computer", input: { action: "mouse_move" } },
    ]);
    assert.equal(missingCoordResults.length, 2);
    assert.equal(missingCoordResults[0].is_error, true);
    assert.equal(missingCoordResults[1].is_error, true);
    assert.equal(mock.state.requests.length, 0, "Missing coordinate in later action must send zero calls");
  } finally {
    await mock.close();
  }
});

// ---- computer_toolset_20260801 ----

function fakeShot() {
  return {
    mediaType: "image/jpeg",
    base64: "ZmFrZQ==",
    width: 1024,
    height: 640,
  };
}

/** A desktop double: records calls, can fail a chosen batch, reports a chosen cursor. */
function fakeDesktop({ failOnBatch = 0, cursor = { x: 500, y: 300 } } = {}) {
  const calls = [];
  let batches = 0;
  return {
    calls,
    async batch(actions, options = {}) {
      batches += 1;
      calls.push({ kind: "batch", actions, options });
      if (failOnBatch && batches === failOnBatch) throw new Error("desktop exploded");
      return {
        ok: true,
        actionsExecuted: actions.length,
        cursor: [cursor.x, cursor.y],
        desktopWidth: 1280,
        desktopHeight: 800,
        screenshot: options.includeScreenshot ? fakeShot() : null,
      };
    },
    async screenshot(options = {}) {
      calls.push({ kind: "screenshot", options });
      return fakeShot();
    },
  };
}

const member = (id, name, input = {}) => ({ type: "tool_use", id, name, toolset_name: "computer", input });

test("toolset is the default and its definition has only type and configs", () => {
  const adapter = new AnthropicComputerAdapter(fakeDesktop());
  assert.equal(adapter.toolVersion, "computer_toolset_20260801");
  assert.deepEqual(adapter.toolDefinition(), {
    type: "computer_toolset_20260801",
    configs: { zoom: { enabled: false } },
  });
  assert.deepEqual(Object.keys(adapter.toolDefinition()).sort(), ["configs", "type"]);
});

test("a member block runs and its result echoes toolset_name", async () => {
  const desk = fakeDesktop();
  const adapter = new AnthropicComputerAdapter(desk);
  const res = await adapter.handle(member("tu1", "left_click", { coordinate: [512, 742] }));
  assert.equal(res.tool_use_id, "tu1");
  assert.equal(res.toolset_name, "computer");
  assert.equal(res.is_error, undefined);
  assert.deepEqual(desk.calls[0].actions, [{ type: "click", button: "left", x: 512, y: 742 }]);

  const shot = await adapter.handle(member("tu2", "screenshot"));
  assert.equal(shot.toolset_name, "computer");
  assert.equal(shot.content[0].type, "image");

  const mods = await adapter.handle(member("tu3", "left_click", { coordinate: [1, 2], text: "ctrl+shift" }));
  assert.equal(mods.toolset_name, "computer");
  assert.deepEqual(desk.calls.at(-1).actions[0].modifiers, ["ctrl", "shift"]);
});

test("a three-call turn returns three results in order, each with toolset_name", async () => {
  const desk = fakeDesktop();
  const adapter = new AnthropicComputerAdapter(desk);
  const results = await adapter.handleTurn([
    member("a", "left_click", { coordinate: [10, 10] }),
    member("b", "type", { text: "hi" }),
    member("c", "screenshot"),
  ]);
  assert.deepEqual(results.map((r) => r.tool_use_id), ["a", "b", "c"]);
  assert.ok(results.every((r) => r.toolset_name === "computer"));
  assert.ok(results.every((r) => !r.is_error));
  assert.equal(results[2].content[0].type, "image");
  assert.equal(desk.calls.filter((c) => c.kind === "batch").length, 1);
});

test("after the first failure every later call is answered Not executed", async () => {
  const desk = fakeDesktop({ failOnBatch: 2 });
  const adapter = new AnthropicComputerAdapter(desk);
  const results = await adapter.handleTurn([
    member("a", "left_click", { coordinate: [10, 10] }),
    member("b", "cursor_position"),
    member("c", "type", { text: "hi" }),
  ]);
  assert.deepEqual(results.map((r) => r.tool_use_id), ["a", "b", "c"]);
  assert.ok(results.every((r) => r.toolset_name === "computer"));
  assert.equal(results[0].is_error, undefined);
  assert.equal(results[1].is_error, true);
  assert.equal(results[2].is_error, true);
  assert.equal(results[2].content[0].text, "Not executed: an earlier computer action in this turn failed.");
});

test("an invalid call sends nothing and every call still gets a result", async () => {
  const desk = fakeDesktop();
  const adapter = new AnthropicComputerAdapter(desk);
  const results = await adapter.handleTurn([
    member("a", "left_click", { coordinate: [1, 1] }),
    member("b", "zoom", { region: [0, 0, 5, 5] }),
    member("c", "type", { text: "x" }),
  ]);
  assert.equal(desk.calls.length, 0);
  assert.deepEqual(results.map((r) => r.tool_use_id), ["a", "b", "c"]);
  assert.ok(results.every((r) => r.is_error && r.toolset_name === "computer"));
  assert.match(results[1].content[0].text, /zoom is turned off/);
  assert.match(results[2].content[0].text, /^Not executed/);
});

test("zoom and an unknown member give is_error results, not exceptions", async () => {
  const adapter = new AnthropicComputerAdapter(fakeDesktop());
  const zoom = await adapter.handle(member("z", "zoom", { region: [0, 0, 10, 10] }));
  assert.equal(zoom.is_error, true);
  assert.equal(zoom.toolset_name, "computer");
  const odd = await adapter.handle(member("u", "teleport"));
  assert.equal(odd.is_error, true);
  assert.match(odd.content[0].text, /teleport/);
});

test("key honours repeat and rejects 0, 101 and non-numbers", async () => {
  const desk = fakeDesktop();
  const adapter = new AnthropicComputerAdapter(desk);
  const res = await adapter.handle(member("k", "key", { text: "Down", repeat: 3 }));
  assert.equal(res.is_error, undefined);
  assert.deepEqual(desk.calls[0].actions, Array(3).fill({ type: "key", key: "Down" }));

  desk.calls.length = 0;
  for (const bad of [0, 101, "three", 2.5]) {
    const out = await adapter.handle(member("k2", "key", { text: "Down", repeat: bad }));
    assert.equal(out.is_error, true);
    assert.equal(out.toolset_name, "computer");
    assert.match(out.content[0].text, /repeat/);
  }
  assert.equal(desk.calls.length, 0);

  // 100 repeats exceed one desktop batch (64), so they go in two calls.
  await adapter.handle(member("k3", "key", { text: "Tab", repeat: 100 }));
  const batches = desk.calls.filter((c) => c.kind === "batch");
  assert.deepEqual(batches.map((b) => b.actions.length), [64, 36]);
  assert.deepEqual(batches.map((b) => b.options.includeScreenshot), [false, true]);
});

test("cursor_position answers in screenshot pixels at scale 80", async () => {
  const desk = fakeDesktop({ cursor: { x: 500, y: 300 } }); // desktop pixels on 1280 x 800
  const adapter = new AnthropicComputerAdapter(desk, {
    displayWidth: 1024,
    displayHeight: 640,
    screenshotScale: 80,
  });
  const res = await adapter.handle(member("p", "cursor_position"));
  assert.equal(res.content[0].text, "X=400,Y=240");
  assert.equal(res.toolset_name, "computer");
});

test("a cut wait or hold_key says what was really done", async () => {
  const desk = fakeDesktop();
  const adapter = new AnthropicComputerAdapter(desk);
  const res = await adapter.handle(member("w", "wait", { duration: 60 }), { includeScreenshot: false });
  assert.deepEqual(desk.calls[0].actions, [{ type: "wait", duration_ms: 10000 }]);
  assert.equal(res.content[0].text, "Waited 10 s (the limit for one call); 60 s was asked.");

  const held = await adapter.handle(member("h", "hold_key", { text: "shift", duration: 20 }), { includeScreenshot: false });
  assert.equal(desk.calls.at(-1).actions[0].duration_ms, 5000);
  assert.equal(held.content[0].text, "Held shift for 5 s (the limit for one call); 20 s was asked.");

  const full = await adapter.handle(member("w2", "wait", { duration: 2 }), { includeScreenshot: false });
  assert.doesNotMatch(full.content[0].text, /limit/);
});

test("old versions keep their shape and their results have no toolset_name", async () => {
  const desk = fakeDesktop();
  for (const toolVersion of ["computer_20250124", "computer_20251124"]) {
    const adapter = new AnthropicComputerAdapter(desk, { toolVersion });
    assert.equal(adapter.toolDefinition().name, "computer");
    const tu = { type: "tool_use", id: "old1", name: "computer", input: { action: "left_click", coordinate: [5, 6] } };
    const res = await adapter.handle(tu);
    assert.equal("toolset_name" in res, false);
    assert.equal(res.is_error, undefined);
    const turn = await adapter.handleTurn([tu, { ...tu, id: "old2", input: { action: "screenshot" } }]);
    assert.deepEqual(turn.map((r) => r.tool_use_id), ["old1", "old2"]);
    assert.ok(turn.every((r) => !("toolset_name" in r)));
    const bad = await adapter.handle({ ...tu, input: { action: "bogus" } });
    assert.equal(bad.is_error, true);
    assert.equal("toolset_name" in bad, false);
  }
});

// ---- progress of earlier batches when a later batch fails ----

test("a later batch failure keeps calls that already ran", async () => {
  const desk = fakeDesktop({ failOnBatch: 2 });
  const results = await new AnthropicComputerAdapter(desk).handleTurn([
    member("a", "key", { text: "Down", repeat: 64 }),
    member("b", "type", { text: "hi" }),
  ]);
  assert.deepEqual(results.map((r) => r.tool_use_id), ["a", "b"]);
  assert.ok(results.every((r) => r.toolset_name === "computer"));
  assert.equal(results[0].is_error, undefined);
  assert.equal(results[1].is_error, true);
  assert.doesNotMatch(results[1].content[0].text, /sent before the failure/);
  assert.deepEqual(desk.calls.map((c) => c.actions.length), [64, 1]);
});

test("calls sharing the failed batch get the error and the screenshot is Not executed", async () => {
  const desk = fakeDesktop({ failOnBatch: 2 });
  const results = await new AnthropicComputerAdapter(desk).handleTurn([
    member("a", "key", { text: "Down", repeat: 64 }),
    member("b", "type", { text: "hi" }),
    member("c", "left_click", { coordinate: [5, 5] }),
    member("d", "screenshot"),
  ]);
  assert.deepEqual(results.map((r) => r.tool_use_id), ["a", "b", "c", "d"]);
  assert.ok(results.every((r) => r.toolset_name === "computer"));
  assert.equal(results[0].is_error, undefined);
  assert.equal(results[1].is_error, true);
  assert.equal(results[2].is_error, true);
  assert.doesNotMatch(results[1].content[0].text, /Not executed/);
  assert.doesNotMatch(results[2].content[0].text, /Not executed/);
  assert.equal(results[3].is_error, true);
  assert.equal(results[3].content[0].text, "Not executed: an earlier computer action in this turn failed.");
  assert.deepEqual(desk.calls.filter((c) => c.kind === "batch").map((c) => c.actions.length), [64, 2]);
  assert.equal(desk.calls.some((c) => c.kind === "screenshot"), false);
});

test("a split key repeat that fails in its second batch says how far it got", async () => {
  const turn = await new AnthropicComputerAdapter(fakeDesktop({ failOnBatch: 2 })).handleTurn([
    member("a", "key", { text: "Down", repeat: 100 }),
    member("b", "screenshot"),
  ]);
  assert.equal(turn[0].is_error, true);
  assert.match(turn[0].content[0].text, /64 of 100 key presses were sent before the failure\./);
  assert.match(turn[1].content[0].text, /^Not executed/);

  const single = await new AnthropicComputerAdapter(fakeDesktop({ failOnBatch: 2 })).handle(
    member("a", "key", { text: "Down", repeat: 100 }),
  );
  assert.equal(single.is_error, true);
  assert.equal(single.toolset_name, "computer");
  assert.match(single.content[0].text, /64 of 100 key presses were sent before the failure\.$/);
});

test("a first batch failure marks the later call Not executed", async () => {
  const desk = fakeDesktop({ failOnBatch: 1 });
  const results = await new AnthropicComputerAdapter(desk).handleTurn([
    member("a", "key", { text: "Down", repeat: 100 }),
    member("b", "type", { text: "hi" }),
  ]);
  assert.equal(results[0].is_error, true);
  assert.doesNotMatch(results[0].content[0].text, /sent before the failure/);
  assert.equal(results[1].content[0].text, "Not executed: an earlier computer action in this turn failed.");
  assert.equal(desk.calls.length, 1);
});

test("normal turns still go out as one batch in every version", async () => {
  for (const toolVersion of ["computer_toolset_20260801", "computer_20250124", "computer_20251124"]) {
    const desk = fakeDesktop();
    const adapter = new AnthropicComputerAdapter(desk, { toolVersion });
    const toolset = toolVersion === "computer_toolset_20260801";
    const turn = toolset
      ? [member("a", "left_click", { coordinate: [1, 1] }), member("b", "key", { text: "Tab", repeat: 3 }), member("c", "type", { text: "x" })]
      : [
          { id: "a", name: "computer", input: { action: "left_click", coordinate: [1, 1] } },
          { id: "b", name: "computer", input: { action: "key", text: "Tab" } },
          { id: "c", name: "computer", input: { action: "type", text: "x" } },
        ];
    const results = await adapter.handleTurn(turn);
    assert.equal(desk.calls.length, 1);
    assert.equal(desk.calls[0].options.includeScreenshot, true);
    assert.deepEqual(results.map((r) => r.tool_use_id), ["a", "b", "c"]);
    assert.equal("toolset_name" in results[0], toolset);
  }
});

test("old version batch failure has the same grouping and no toolset_name", async () => {
  const adapter = new AnthropicComputerAdapter(fakeDesktop({ failOnBatch: 2 }), { toolVersion: "computer_20250124" });
  const results = await adapter.handleTurn([
    { id: "a", name: "computer", input: { action: "key", text: "Down" } },
    { id: "b", name: "computer", input: { action: "cursor_position" } },
    { id: "c", name: "computer", input: { action: "type", text: "x" } },
  ]);
  assert.deepEqual(results.map((r) => r.tool_use_id), ["a", "b", "c"]);
  assert.ok(results.every((r) => !("toolset_name" in r)));
  assert.equal(results[0].is_error, undefined);
  assert.equal(results[1].is_error, true);
  assert.match(results[2].content[0].text, /^Not executed/);
});
