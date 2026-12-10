import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { chmodSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  Desktop,
  DesktopHumanInControlError,
  DesktopInputUncertainError,
  TRUST_NOTICE_RECEIPTS,
  TRUST_NOTICE_VIEWER_PORT,
  TRUST_NOTICE_VIEWER_TUNNEL,
  X11_EXEC_FALLBACK_HELPER,
} from "../src/index.mjs";
import { startMockServer, TINY_PNG } from "./mock_server.mjs";

test("Desktop native mode covers full lifecycle, input helpers, receipts, viewerUrl, and delete", async () => {
  const mock = await startMockServer();
  const tmpDir = mkdtempSync(join(tmpdir(), "cathedral-ts-shot-"));
  try {
    const d = await Desktop.create({
      size: "sealed-4x8",
      maxSpendUsd: 0.25,
      apiKey: "cc_test_key",
      apiBase: mock.baseUrl,
      waitPollMs: 10,
    });
    assert.equal(d.id, "sb-test-001");

    const shot = await d.screenshot({ format: "png", scale: 50 });
    assert.equal(d.activeTransport, "native");
    assert.equal(shot.backend, "sway");
    assert.equal(shot.width, 640);
    assert.equal(shot.height, 400);
    assert.equal(shot.desktopWidth, 1280);
    assert.equal(shot.desktopHeight, 800);
    assert.ok(shot.dataUrl.startsWith("data:image/png;base64,"));
    assert.ok(shot.receiptId);

    const outPath = join(tmpDir, "nested", "shot.png");
    await shot.save(outPath);
    assert.deepEqual(readFileSync(outPath), TINY_PNG);

    const clickRes = await d.click(100, 200);
    assert.equal(clickRes.actionsExecuted, 1);
    assert.deepEqual(clickRes.cursor, [420, 210]);

    await d.doubleClick(110, 210);
    await d.type("hello cathedral", { delayMs: 0 });
    await d.key("Return");
    await d.scroll({ direction: "down", amount: 3 });
    await d.drag({ startX: 10, startY: 20, x: 300, y: 250 });
    await d.drag({ startX: 10, startY: 20, endX: 300, endY: 250 });
    await d.drag({ path: [[10, 20], [150, 140], [300, 250]] });

    const dragCalls = mock.state.requests
      .filter((r) => r.path.endsWith("/desktop/input") && r.body?.actions?.[0]?.type === "drag")
      .map((r) => r.body.actions[0]);
    assert.deepEqual(dragCalls[0], { type: "drag", button: "left", start_x: 10, start_y: 20, x: 300, y: 250 });
    assert.deepEqual(dragCalls[1], { type: "drag", button: "left", start_x: 10, start_y: 20, x: 300, y: 250 });
    assert.deepEqual(dragCalls[2], { type: "drag", button: "left", path: [[10, 20], [150, 140], [300, 250]] });

    const batchRes = await d.batch(
      [
        { type: "click", x: 50, y: 60 },
        { type: "type", text: "hi" },
      ],
      { includeScreenshot: true, screenshotFormat: "jpeg", coordinateSpace: [640, 400] },
    );
    assert.equal(batchRes.actionsExecuted, 2);
    assert.ok(batchRes.screenshot);
    assert.equal(batchRes.screenshot.format, "jpeg");

    const execRes = await d.run(["echo", "hi"]);
    assert.equal(execRes.exitCode, 0);
    assert.equal(execRes.stdout, "hello from exec\n");

    const portViewer = await d.viewerUrl();
    assert.equal(portViewer.mode, "port_6080");
    assert.equal(portViewer.trustWarning, TRUST_NOTICE_VIEWER_PORT);

    mock.state.port6080Enabled = false;
    const tunnelViewer = await d.viewerUrl();
    assert.equal(tunnelViewer.mode, "cloudflare_quick_tunnel");
    assert.equal(tunnelViewer.url, mock.state.tunnelUrl);
    assert.equal(tunnelViewer.trustWarning, TRUST_NOTICE_VIEWER_TUNNEL);

    const report = await d.receipts({ verify: true, includeEvidence: true });
    assert.equal(report.trustNotice, TRUST_NOTICE_RECEIPTS);
    assert.ok(report.stepReceiptIds.length >= 8);
    assert.equal(report.verification?.verified, true);
    assert.equal(report.evidence?.tee, "amd_sev_snp");

    // Verify receipts({ verify: true }) used GET (not POST, which 405s on the live API).
    const verifyReqs = mock.state.requests.filter((r) => r.path.endsWith("/receipts/verify"));
    assert.equal(verifyReqs.length, 1);
    assert.equal(verifyReqs[0].method, "GET");

    const del = await d.delete({ pollIntervalMs: 10 });
    assert.equal(del.deleted, true);
    assert.equal(del.cleanupConfirmed, true);
  } finally {
    rmSync(tmpDir, { recursive: true, force: true });
    await mock.close();
  }
});

test("Desktop automatically falls back from native to receipted exec on 503 and 404", async () => {
  for (const mode of ["disabled_503", "not_found_404"]) {
    const mock = await startMockServer();
    mock.state.nativeMode = mode;
    try {
      const d = Desktop.connect("sb-test-001", {
        apiKey: "cc_test_key",
        apiBase: mock.baseUrl,
        transport: "auto",
      });

      const shot = await d.screenshot({ format: "png", scale: 80 });
      assert.equal(d.activeTransport, "exec");
      assert.equal(shot.backend, "x11-exec");
      assert.ok(shot.receiptId);

      const res = await d.batch(
        [
          { type: "click", x: 120, y: 80 },
          { type: "type", text: "no $(shell) `injection`" },
        ],
        { includeScreenshot: true },
      );
      assert.equal(res.backend, "x11-exec");
      assert.equal(res.actionsExecuted, 2);
      assert.ok(res.screenshot);

      // Verify native endpoint was probed once, then cached as unavailable so batch went straight to /exec.
      const nativeCalls = mock.state.requests.filter((r) => r.path.includes("/desktop/"));
      const execCalls = mock.state.requests.filter((r) => r.path.endsWith("/exec"));
      assert.equal(nativeCalls.length, 1);
      assert.equal(execCalls.length, 2);
      // Payload must be in stdin JSON, never interpolated into argv.
      assert.equal(execCalls[1].body.command[0], "python3");
      assert.equal(execCalls[1].body.command[1], "-c");
      const stdinPayload = JSON.parse(execCalls[1].body.stdin);
      assert.equal(stdinPayload.actions[1].text, "no $(shell) `injection`");
    } finally {
      await mock.close();
    }
  }
});

test("Takeover #2595 payload shape and 409 desktop_human_in_control pause/resume", async () => {
  const mock = await startMockServer();
  try {
    const d = Desktop.connect("sb-test-001", {
      apiKey: "cc_test_key",
      apiBase: mock.baseUrl,
      takeoverPollMs: 20,
      takeoverTimeoutMs: 2000,
    });

    const taken = await d.takeover({ ttlSeconds: 300 });
    assert.equal(taken.sandboxId, "sb-test-001");
    assert.equal(taken.controller, "human");
    assert.equal(taken.owner, "human");
    assert.equal(taken.humanInControl, true);
    assert.equal(taken.holder, "user-uuid-42");
    assert.equal(taken.leaseId, "lease-human-1");
    assert.equal(taken.startedAt, "2026-12-09T11:00:00+00:00");
    assert.equal(taken.renewedAt, "2026-12-09T11:00:05+00:00");
    assert.equal(taken.expiresAt, "2026-12-09T11:05:00+00:00");
    assert.equal(taken.leaseExpiresAt, "2026-12-09T11:05:00+00:00");
    assert.equal(taken.remainingSeconds, 300);
    assert.equal(taken.expiredAutoHandback, false);
    assert.equal(taken.action, "started");

    // Renewal sends lease_id and returns action: "renewed".
    const renewed = await d.takeover({ ttlSeconds: 180, leaseId: taken.leaseId });
    assert.equal(renewed.action, "renewed");
    assert.equal(renewed.remainingSeconds, 180);

    const cur = await d.controlStatus();
    assert.equal(cur.controller, "human");
    assert.equal(cur.humanInControl, true);
    assert.equal(cur.holder, "user-uuid-42");
    assert.equal(cur.remainingSeconds, 180);

    // Without waitOnTakeover, click raises DesktopHumanInControlError with exact #2595 detail fields.
    await assert.rejects(
      () => d.click(10, 20),
      (err) => {
        assert.ok(err instanceof DesktopHumanInControlError);
        assert.equal(err.statusCode, 409);
        assert.equal(err.code, "desktop_human_in_control");
        assert.equal(err.inputSent, false);
        assert.equal(err.controller, "human");
        assert.equal(err.holder, "user-uuid-42");
        assert.equal(err.leaseId, "lease-human-1");
        assert.equal(err.leaseExpiresAt, "2026-12-09T11:05:00+00:00");
        assert.equal(err.retryAfterMs, 25);
        return true;
      },
    );

    // With waitOnTakeover, agent pauses on 409, invokes callback, and resumes after handback().
    let pauseNotified = 0;
    const handbackTimer = setTimeout(() => {
      void d.handback({ leaseId: taken.leaseId });
    }, 60);

    try {
      const resumed = await d.withTakeoverWait(() => d.click(40, 50), {
        pollIntervalMs: 200,
        timeoutMs: 2000,
        onHumanInControl: () => {
          pauseNotified += 1;
        },
      });
      assert.equal(pauseNotified, 1);
      assert.equal(resumed.ok, true);
      assert.equal(resumed.actionsExecuted, 1);
    } finally {
      clearTimeout(handbackTimer);
    }

    const after = await d.controlStatus();
    assert.equal(after.controller, "agent");
    assert.equal(after.owner, "agent");
    assert.equal(after.humanInControl, false);
    assert.equal(after.remainingSeconds, 0);

    // Verify expired_auto_handback=true maps cleanly to controller="agent".
    mock.state.expiredAutoHandback = true;
    mock.state.expiresAt = "2026-12-09T11:05:00+00:00";
    const expired = await d.controlStatus();
    assert.equal(expired.controller, "agent");
    assert.equal(expired.humanInControl, false);
    assert.equal(expired.expiredAutoHandback, true);
    assert.equal(expired.leaseExpiresAt, "2026-12-09T11:05:00+00:00");
  } finally {
    await mock.close();
  }
});

test("Takeover wait loop caps 5-minute retry_after_ms to <=2000ms poll interval", async () => {
  const mock = await startMockServer();
  try {
    const d = Desktop.connect("sb-test-001", {
      apiKey: "cc_test_key",
      apiBase: mock.baseUrl,
    });

    await d.takeover({ ttlSeconds: 300 });
    // Live server (#2595) returns full remaining lease duration (up to 300,000 ms) in retry_after_ms.
    mock.state.retryAfterMs = 300_000;

    // Human hands back after 80ms; wait loop must NOT sleep 5 minutes in one shot.
    const t0 = performance.now();
    const handbackTimer = setTimeout(() => {
      void d.handback({ leaseId: "lease-human-1" });
    }, 80);

    try {
      const res = await d.withTakeoverWait(() => d.click(25, 35), { timeoutMs: 5000 });
      const elapsedMs = performance.now() - t0;
      assert.equal(res.ok, true);
      assert.ok(
        elapsedMs <= 2500,
        `Expected handback detection within <=2500ms (2s poll cap), took ${Math.round(elapsedMs)}ms`,
      );
    } finally {
      clearTimeout(handbackTimer);
    }
  } finally {
    await mock.close();
  }
});

test("examples/claude_10_lines.mjs avoids await using for Node 20/22 compatibility", () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const examplePath = join(here, "..", "examples", "claude_10_lines.mjs");
  const source = readFileSync(examplePath, "utf8");
  assert.ok(!/\bawait\s+using\b/.test(source), "Must not use 'await using' (breaks Node 20 and 22)");
  assert.ok(source.includes("try {") && source.includes("finally {") && source.includes("desktop.delete()"));
  execFileSync(process.execPath, ["--check", examplePath], { stdio: "pipe" });
});

test("X11_EXEC_FALLBACK_HELPER sends +-joined key chords and converts pixel delta scroll on both axes", () => {
  const tmpDir = mkdtempSync(join(tmpdir(), "cathedral-xdo-stub-"));
  const logFile = join(tmpDir, "xdotool.log");
  const stubPath = join(tmpDir, "xdotool");
  try {
    writeFileSync(
      stubPath,
      [
        "#!/usr/bin/env python3",
        "import json, os, sys",
        "args = sys.argv[1:]",
        "with open(os.environ['XDO_LOG'], 'a') as f:",
        "    f.write(json.dumps(args) + '\\n')",
        "if args == ['getdisplaygeometry']:",
        "    print('1280 800')",
        "elif args[:1] == ['getmouselocation']:",
        "    print('X=10\\nY=20\\nSCREEN=0\\nWINDOW=1')",
      ].join("\n"),
      "utf8",
    );
    chmodSync(stubPath, 0o755);

    const payload = {
      op: "input",
      actions: [
        { type: "key", keys: ["CTRL", "L"] },
        { type: "key", key: "alt+tab" },
        { type: "scroll", delta_y: 300, delta_x: -150 },
        { type: "scroll", direction: "up", amount: 999 },
      ],
    };
    const stdout = execFileSync("python3", ["-c", X11_EXEC_FALLBACK_HELPER], {
      input: JSON.stringify(payload),
      encoding: "utf8",
      env: { ...process.env, PATH: `${tmpDir}:${process.env.PATH ?? ""}`, XDO_LOG: logFile },
    });
    const doc = JSON.parse(stdout);
    assert.equal(doc.ok, true);
    assert.equal(doc.actions_executed, 4);

    const calls = readFileSync(logFile, "utf8")
      .trim()
      .split("\n")
      .map((line) => JSON.parse(line))
      .filter((args) => args[0] !== "getdisplaygeometry" && args[0] !== "getmouselocation");

    assert.deepEqual(calls, [
      ["key", "--", "Control_L+L"],
      ["key", "--", "Alt_L+Tab"],
      ["click", "--repeat", "3", "5"],
      ["click", "--repeat", "2", "6"],
      ["click", "--repeat", "50", "4"],
    ]);
  } finally {
    rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("Takeover wait loop enforces >=200ms poll floor when retry_after_ms is 0", async () => {
  const mock = await startMockServer();
  try {
    const d = Desktop.connect("sb-test-001", {
      apiKey: "cc_test_key",
      apiBase: mock.baseUrl,
      takeoverPollMs: 0,
    });
    await d.takeover({ ttlSeconds: 60 });
    mock.state.retryAfterMs = 0;

    // Release control after 250ms; with a >=200ms floor we expect at most 2-3 control polls, never a tight spin.
    const handbackTimer = setTimeout(() => {
      void d.handback({ leaseId: "lease-human-1" });
    }, 250);
    const t0 = performance.now();
    try {
      const res = await d.withTakeoverWait(() => d.click(10, 10), { timeoutMs: 3000 });
      const elapsedMs = performance.now() - t0;
      assert.equal(res.ok, true);
      const controlPolls = mock.state.requests.filter((r) => r.path.endsWith("/desktop/control"));
      assert.ok(controlPolls.length >= 2 && controlPolls.length <= 4, `Expected 2..4 polls, got ${controlPolls.length}`);
      assert.ok(elapsedMs >= 200, `Expected elapsed >=200ms poll floor, got ${Math.round(elapsedMs)}ms`);
    } finally {
      clearTimeout(handbackTimer);
    }
  } finally {
    await mock.close();
  }
});

test("Native /desktop/input integer-rounds float coordinates before sending", async () => {
  const mock = await startMockServer();
  try {
    const d = Desktop.connect("sb-test-001", { apiKey: "cc_test_key", apiBase: mock.baseUrl });
    await d.click(100.6, 200.4);
    await d.move(50.5, 60.2);
    await d.drag({ startX: 10.4, startY: 20.6, x: 300.7, y: 250.2 });
    await d.batch([{ type: "click", x: 12.9, y: 34.1 }]);

    const sentActions = mock.state.requests
      .filter((r) => r.path.endsWith("/desktop/input"))
      .map((r) => r.body.actions[0]);
    assert.deepEqual(sentActions, [
      { type: "click", button: "left", x: 101, y: 200 },
      { type: "move", x: 51, y: 60 },
      { type: "drag", button: "left", start_x: 10, start_y: 21, x: 301, y: 250 },
      { type: "click", x: 13, y: 34 },
    ]);
  } finally {
    await mock.close();
  }
});

test("Safe failure semantics: DesktopInputUncertainError is NEVER auto-retried (native and exec fallback)", async () => {
  // 1. Native mode partial failure (502 with input_sent: true, actions_executed: 2)
  {
    const mock = await startMockServer();
    mock.state.inputFailure = {
      status: 502,
      body: {
        detail: {
          error: "desktop_input_failed",
          message: "RFB disconnect mid-batch",
          input_sent: true,
          actions_executed: 2,
        },
      },
    };
    try {
      const d = Desktop.connect("sb-test-001", {
        apiKey: "cc_test_key",
        apiBase: mock.baseUrl,
        waitOnTakeover: true,
      });
      await assert.rejects(
        () => d.batch([{ type: "click", x: 1, y: 1 }, { type: "click", x: 2, y: 2 }, { type: "type", text: "x" }]),
        (err) => {
          assert.ok(err instanceof DesktopInputUncertainError);
          assert.equal(err.inputSent, true);
          assert.equal(err.actionsExecuted, 2);
          return true;
        },
      );
      const inputCalls = mock.state.requests.filter((r) => r.path.endsWith("/desktop/input"));
      assert.equal(inputCalls.length, 1, "Uncertain native input failure must NEVER be auto-retried");
    } finally {
      await mock.close();
    }
  }

  // 2. Exec fallback partial failure
  {
    const mock = await startMockServer();
    mock.state.execInputFailure = {
      ok: false,
      error: "desktop_input_failed",
      message: "xdotool exited 1 after 1 action",
      input_sent: true,
      actions_executed: 1,
    };
    try {
      const d = Desktop.connect("sb-test-001", {
        apiKey: "cc_test_key",
        apiBase: mock.baseUrl,
        transport: "exec",
        waitOnTakeover: true,
      });
      await assert.rejects(
        () => d.batch([{ type: "click", x: 1, y: 1 }, { type: "type", text: "x" }]),
        (err) => {
          assert.ok(err instanceof DesktopInputUncertainError);
          assert.equal(err.inputSent, true);
          assert.equal(err.actionsExecuted, 1);
          return true;
        },
      );
      const execCalls = mock.state.requests.filter((r) => r.path.endsWith("/exec"));
      assert.equal(execCalls.length, 1, "Uncertain exec input failure must NEVER be auto-retried");
    } finally {
      await mock.close();
    }
  }
});

test("404 exec fallback skips DesktopInputUncertainError when input_sent is true", async () => {
  const mock = await startMockServer();
  mock.state.inputFailure = {
    status: 404,
    body: {
      detail: {
        error: "desktop_input_failed",
        message: "sandbox vanished after input dispatch",
        input_sent: true,
        actions_executed: 1,
      },
    },
  };
  try {
    const d = Desktop.connect("sb-test-001", {
      apiKey: "cc_test_key",
      apiBase: mock.baseUrl,
      transport: "auto",
    });

    await assert.rejects(
      () => d.batch([{ type: "click", x: 50, y: 60 }]),
      (err) => {
        assert.ok(err instanceof DesktopInputUncertainError);
        assert.equal(err.statusCode, 404);
        assert.equal(err.inputSent, true);
        assert.equal(err.actionsExecuted, 1);
        return true;
      },
    );

    const nativeCalls = mock.state.requests.filter((r) => r.path.endsWith("/desktop/input"));
    const execCalls = mock.state.requests.filter((r) => r.path.endsWith("/exec"));
    assert.equal(nativeCalls.length, 1);
    assert.equal(execCalls.length, 0, "404 DesktopInputUncertainError must never fall back to /exec and re-run input");
    assert.notEqual(d.activeTransport, "exec");
  } finally {
    await mock.close();
  }
});
