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
