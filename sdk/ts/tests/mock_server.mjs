/**
 * Local mock HTTP server for @cathedral/computer tests (zero external dependencies).
 */

import http from "node:http";

// Valid 1x1 PNG bytes.
export const TINY_PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
  "base64",
);

export const TINY_JPEG = Buffer.from([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x10, 0x4a, 0x46, 0x49, 0x46, 0x00, 0xff, 0xd9]);

/**
 * Start a configurable local mock Cathedral API server.
 */
export async function startMockServer() {
  const state = {
    requests: [],
    nativeMode: "ok", // "ok" | "disabled_503" | "not_found_404"
    inputFailure: null, // null | { status: number, body: object }
    screenshotFailure: null, // null | { status: number, body: object }
    omitBatchScreenshot: false,
    humanInControl: false,
    holder: null,
    leaseId: null,
    startedAt: null,
    renewedAt: null,
    expiresAt: null,
    remainingSeconds: 0,
    expiredAutoHandback: false,
    retryAfterMs: 25,
    createPollsRemaining: 1,
    deletePollsRemaining: 1,
    port6080Enabled: true,
    tunnelUrl: "https://mock-room.trycloudflare.com/vnc.html",
    redirectTarget: null,
    execInputFailure: null,
    receiptCounter: 0,
  };

  const nextReceipt = () => {
    state.receiptCounter += 1;
    return `rcpt-${String(state.receiptCounter).padStart(4, "0")}`;
  };

  const server = http.createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const rawBody = Buffer.concat(chunks).toString("utf8");
    let jsonBody = null;
    if (rawBody) {
      try {
        jsonBody = JSON.parse(rawBody);
      } catch {
        jsonBody = rawBody;
      }
    }

    const url = new URL(req.url ?? "/", "http://127.0.0.1");
    state.requests.push({
      method: req.method,
      path: url.pathname,
      query: Object.fromEntries(url.searchParams.entries()),
      headers: { ...req.headers },
      body: jsonBody,
    });

    const sendJson = (status, obj, extraHeaders = {}) => {
      res.writeHead(status, { "Content-Type": "application/json", ...extraHeaders });
      res.end(JSON.stringify(obj));
    };

    if (url.pathname === "/v1/redirect-test") {
      res.writeHead(302, { Location: state.redirectTarget ?? "http://127.0.0.1:1/leak" });
      res.end();
      return;
    }

    if (url.pathname === "/v1/auth-fail") {
      sendJson(401, { detail: { error: "unauthorized", message: "bad token" } });
      return;
    }

    if (url.pathname === "/v1/sold-out") {
      sendJson(503, { detail: { error: "pool_sold_out", message: "sealed pool is sold out" } });
      return;
    }

    if (url.pathname === "/v1/echo-secret-error") {
      const auth = String(req.headers.authorization ?? "");
      const token = auth.replace(/^Bearer\s+/i, "");
      sendJson(500, { detail: { error: "boom", message: `failed for key ${token}` } });
      return;
    }

    // Create sandbox
    if (req.method === "POST" && url.pathname === "/v1/sandboxes") {
      const rid = nextReceipt();
      const readyNow = state.createPollsRemaining <= 0;
      sendJson(202, {
        id: "sb-test-001",
        state: readyNow ? "running" : "creating",
        template_start: { state: readyNow ? "ready" : "starting" },
        create_receipt_id: rid,
      });
      return;
    }

    // Get sandbox
    if (req.method === "GET" && url.pathname === "/v1/sandboxes/sb-test-001") {
      if (state.createPollsRemaining > 0) {
        state.createPollsRemaining -= 1;
        sendJson(200, { id: "sb-test-001", state: "running", template_start: { state: "ready" } });
        return;
      }
      if (state.deletePollsRemaining > 0) {
        state.deletePollsRemaining -= 1;
        sendJson(200, { id: "sb-test-001", state: "deleted", cleanup_state: "confirmed" });
        return;
      }
      sendJson(200, { id: "sb-test-001", state: "running", template_start: { state: "ready" } });
      return;
    }

    // Delete sandbox
    if (req.method === "DELETE" && url.pathname === "/v1/sandboxes/sb-test-001") {
      const rid = nextReceipt();
      sendJson(200, {
        id: "sb-test-001",
        state: state.deletePollsRemaining > 0 ? "deleting" : "deleted",
        cleanup_state: state.deletePollsRemaining > 0 ? "pending" : "confirmed",
        delete_receipt_id: rid,
      });
      return;
    }

    // Control status / takeover / handback (aligned with polariscomputer#2595)
    if (req.method === "GET" && url.pathname === "/v1/sandboxes/sb-test-001/desktop/control") {
      sendJson(200, {
        sandbox_id: "sb-test-001",
        controller: state.humanInControl ? "human" : "agent",
        holder: state.humanInControl ? state.holder : null,
        lease_id: state.humanInControl ? state.leaseId : null,
        started_at: state.humanInControl ? state.startedAt : null,
        renewed_at: state.humanInControl ? state.renewedAt : null,
        expires_at: state.expiresAt,
        remaining_seconds: state.humanInControl ? state.remainingSeconds : 0,
        expired_auto_handback: state.expiredAutoHandback,
      });
      return;
    }

    if (req.method === "POST" && url.pathname === "/v1/sandboxes/sb-test-001/desktop/takeover") {
      const action = state.humanInControl ? "renewed" : "started";
      state.humanInControl = true;
      state.holder = "user-uuid-42";
      state.leaseId = jsonBody?.lease_id ?? "lease-human-1";
      state.startedAt = state.startedAt ?? "2026-12-09T11:00:00+00:00";
      state.renewedAt = "2026-12-09T11:00:05+00:00";
      state.expiresAt = "2026-12-09T11:05:00+00:00";
      state.remainingSeconds = Math.min(300, Math.max(15, Number(jsonBody?.ttl_seconds ?? 120)));
      state.expiredAutoHandback = false;
      sendJson(200, {
        sandbox_id: "sb-test-001",
        controller: "human",
        holder: state.holder,
        lease_id: state.leaseId,
        started_at: state.startedAt,
        renewed_at: state.renewedAt,
        expires_at: state.expiresAt,
        remaining_seconds: state.remainingSeconds,
        expired_auto_handback: false,
        action,
      });
      return;
    }

    if (req.method === "POST" && url.pathname === "/v1/sandboxes/sb-test-001/desktop/handback") {
      state.humanInControl = false;
      state.holder = null;
      state.leaseId = null;
      state.startedAt = null;
      state.renewedAt = null;
      state.expiresAt = null;
      state.remainingSeconds = 0;
      state.expiredAutoHandback = false;
      sendJson(200, {
        sandbox_id: "sb-test-001",
        controller: "agent",
        holder: null,
        lease_id: null,
        started_at: null,
        renewed_at: null,
        expires_at: null,
        remaining_seconds: 0,
        expired_auto_handback: false,
      });
      return;
    }

    // Native screenshot
    if (req.method === "GET" && url.pathname === "/v1/sandboxes/sb-test-001/desktop/screenshot") {
      if (state.nativeMode === "disabled_503") {
        sendJson(503, { detail: { error: "desktop_control_not_enabled", message: "switched off" } });
        return;
      }
      if (state.nativeMode === "not_found_404") {
        sendJson(404, { detail: { error: "not_found", message: "route missing" } });
        return;
      }
      if (state.humanInControl) {
        sendJson(409, {
          detail: {
            error: "desktop_human_in_control",
            retry_after_ms: state.retryAfterMs,
            lease_expires_at: state.expiresAt,
            holder: state.holder,
            lease_id: state.leaseId,
            billed: false,
          },
        });
        return;
      }
      if (state.screenshotFailure) {
        sendJson(state.screenshotFailure.status, state.screenshotFailure.body);
        return;
      }
      const fmt = url.searchParams.get("format") === "jpeg" ? "jpeg" : "png";
      const rid = nextReceipt();
      const bytes = fmt === "jpeg" ? TINY_JPEG : TINY_PNG;
      res.writeHead(200, {
        "Content-Type": fmt === "jpeg" ? "image/jpeg" : "image/png",
        "X-Desktop-Backend": "sway",
        "X-Desktop-Width": "640",
        "X-Desktop-Height": "400",
        "X-Desktop-Native-Width": "1280",
        "X-Desktop-Native-Height": "800",
        "X-Room-Receipt-Id": rid,
      });
      res.end(bytes);
      return;
    }

    // Native input
    if (req.method === "POST" && url.pathname === "/v1/sandboxes/sb-test-001/desktop/input") {
      if (state.nativeMode === "disabled_503") {
        sendJson(503, { detail: { error: "desktop_control_not_enabled", message: "switched off" } });
        return;
      }
      if (state.nativeMode === "not_found_404") {
        sendJson(404, { detail: { error: "not_found", message: "route missing" } });
        return;
      }
      if (state.humanInControl) {
        sendJson(409, {
          detail: {
            error: "desktop_human_in_control",
            retry_after_ms: state.retryAfterMs,
            lease_expires_at: state.expiresAt,
            holder: state.holder,
            lease_id: state.leaseId,
            billed: false,
          },
        });
        return;
      }
      if (state.inputFailure) {
        sendJson(state.inputFailure.status, state.inputFailure.body);
        return;
      }
      const rid = nextReceipt();
      const actions = Array.isArray(jsonBody?.actions) ? jsonBody.actions : [];
      // Enforce polariscomputer#2584 DesktopAction schema (extra="forbid") on drag actions.
      const allowedActionKeys = new Set([
        "type", "x", "y", "start_x", "start_y", "path", "button", "count",
        "modifiers", "direction", "amount", "delta_x", "delta_y", "text",
        "delay_ms", "key", "keys", "duration_ms",
      ]);
      for (const act of actions) {
        for (const k of Object.keys(act)) {
          if (!allowedActionKeys.has(k)) {
            sendJson(422, { detail: { error: "validation_error", message: `Extra inputs are not permitted: ${k}` } });
            return;
          }
        }
        for (const coordKey of ["x", "y", "start_x", "start_y"]) {
          if (act[coordKey] !== undefined && !Number.isInteger(act[coordKey])) {
            sendJson(422, { detail: { error: "validation_error", message: `${coordKey} must be an integer` } });
            return;
          }
        }
        if (act.type === "drag") {
          if (act.path !== undefined) {
            if (
              !Array.isArray(act.path) ||
              act.path.length < 2 ||
              !act.path.every((pt) => Array.isArray(pt) && pt.length === 2 && Number.isInteger(pt[0]) && Number.isInteger(pt[1]))
            ) {
              sendJson(422, { detail: { error: "validation_error", message: "drag path must be list of integer [x, y] tuples" } });
              return;
            }
          } else if (act.x === undefined || act.y === undefined) {
            sendJson(422, { detail: { error: "validation_error", message: "drag requires x and y (or path)" } });
            return;
          }
        }
      }
      const includeShot = Boolean(jsonBody?.include_screenshot) && !state.omitBatchScreenshot;
      const fmt = jsonBody?.screenshot_format === "jpeg" ? "jpeg" : "png";
      const bytes = fmt === "jpeg" ? TINY_JPEG : TINY_PNG;
      sendJson(200, {
        ok: true,
        backend: "sway",
        actions_executed: actions.length,
        duration_ms: 14,
        desktop_width: 1280,
        desktop_height: 800,
        cursor: { x: 420, y: 210 },
        room_receipt_id: rid,
        screenshot: includeShot
          ? {
              format: fmt,
              width: 1280,
              height: 800,
              desktop_width: 1280,
              desktop_height: 800,
              scale: jsonBody?.screenshot_scale ?? 100,
              backend: "sway",
              duration_ms: 8,
              data_base64: bytes.toString("base64"),
            }
          : null,
      });
      return;
    }

    // Exec (both direct run() and X11 fallback helper)
    if (req.method === "POST" && url.pathname === "/v1/sandboxes/sb-test-001/exec") {
      const rid = nextReceipt();
      const cmd = jsonBody?.command ?? [];
      if (cmd[0] === "cat" && cmd[1] === "/work/desktop-url.txt") {
        sendJson(200, {
          exit_code: 0,
          stdout: `${state.tunnelUrl}\n`,
          stderr: "",
          duration_ms: 5,
          room_receipt_id: rid,
        });
        return;
      }
      if (cmd[0] === "python3" && cmd[1] === "-c" && typeof jsonBody?.stdin === "string") {
        const helperReq = JSON.parse(jsonBody.stdin);
        if (helperReq.op === "screenshot") {
          const fmt = helperReq.format === "jpeg" ? "jpeg" : "png";
          const bytes = fmt === "jpeg" ? TINY_JPEG : TINY_PNG;
          sendJson(200, {
            exit_code: 0,
            stdout: JSON.stringify({
              ok: true,
              backend: "x11-exec",
              format: fmt,
              width: 1280,
              height: 800,
              desktop_width: 1280,
              desktop_height: 800,
              scale: helperReq.scale ?? 100,
              duration_ms: 22,
              data_base64: bytes.toString("base64"),
            }),
            stderr: "",
            duration_ms: 24,
            room_receipt_id: rid,
          });
          return;
        }
        if (helperReq.op === "input") {
          if (state.execInputFailure) {
            sendJson(200, {
              exit_code: 0,
              stdout: JSON.stringify(state.execInputFailure),
              stderr: "",
              duration_ms: 19,
              room_receipt_id: rid,
            });
            return;
          }
          const fmt = helperReq.screenshot_format === "jpeg" ? "jpeg" : "png";
          const bytes = fmt === "jpeg" ? TINY_JPEG : TINY_PNG;
          sendJson(200, {
            exit_code: 0,
            stdout: JSON.stringify({
              ok: true,
              backend: "x11-exec",
              actions_executed: (helperReq.actions ?? []).length,
              desktop_width: 1280,
              desktop_height: 800,
              cursor: [300, 150],
              duration_ms: 18,
              screenshot: helperReq.include_screenshot
                ? {
                    format: fmt,
                    width: 1280,
                    height: 800,
                    desktop_width: 1280,
                    desktop_height: 800,
                    scale: helperReq.screenshot_scale ?? 100,
                    data_base64: bytes.toString("base64"),
                  }
                : null,
            }),
            stderr: "",
            duration_ms: 21,
            room_receipt_id: rid,
          });
          return;
        }
      }
      sendJson(200, {
        exit_code: 0,
        stdout: "hello from exec\n",
        stderr: "",
        duration_ms: 7,
        room_receipt_id: rid,
      });
      return;
    }

    // Ports (private port 6080)
    if (req.method === "POST" && url.pathname === "/v1/sandboxes/sb-test-001/ports") {
      if (!state.port6080Enabled) {
        sendJson(403, { detail: { error: "ports_disabled", message: "private ports disabled" } });
        return;
      }
      sendJson(200, {
        url_hint: "https://cathedral.computer/ports/sb-test-001/6080",
        port_token: "ptok-123",
        link_id: "lnk-1",
        expires_at: "2026-12-09T12:15:00Z",
      });
      return;
    }

    // Receipts & evidence
    if (req.method === "GET" && url.pathname === "/v1/sandboxes/sb-test-001/receipts") {
      sendJson(200, { receipts: [{ id: "rcpt-0001", action: "create" }] });
      return;
    }
    if (url.pathname === "/v1/sandboxes/sb-test-001/receipts/verify") {
      if (req.method !== "GET") {
        sendJson(405, { detail: { error: "method_not_allowed", message: "Method Not Allowed" } });
        return;
      }
      sendJson(200, { verified: true, checked: 1 });
      return;
    }
    if (req.method === "GET" && url.pathname === "/v1/sandboxes/sb-test-001/evidence") {
      sendJson(200, { hotel: "c46-sealed", tee: "amd_sev_snp" });
      return;
    }

    sendJson(404, { detail: { error: "not_found", message: `Unhandled ${req.method} ${url.pathname}` } });
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const addr = server.address();
  const baseUrl = `http://127.0.0.1:${addr.port}`;

  return {
    baseUrl,
    state,
    async close() {
      await new Promise((resolve) => server.close(resolve));
    },
  };
}
