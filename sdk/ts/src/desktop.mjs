/**
 * High-level Desktop client for Cathedral sealed desktops (Node 20+, zero dependencies).
 *
 * Features:
 * - Automatic native (/desktop/screenshot + /desktop/input) -> receipted /exec fallback on 503/404.
 * - Human takeover & handback helpers (takeover, handback, controlStatus, waitForAgentControl,
 *   withTakeoverWait) handling 409 desktop_human_in_control cleanly.
 * - Safe failure semantics: never auto-retries DesktopInputUncertainError.
 */

import { CathedralHTTPClient, newIdempotencyKey, sleep } from "./client.mjs";
import {
  DesktopAPIError,
  DesktopControlDisabledError,
  DesktopHumanInControlError,
  DesktopInputUncertainError,
  DesktopNotReadyError,
} from "./errors.mjs";
import {
  Screenshot,
  TRUST_NOTICE_RECEIPTS,
  TRUST_NOTICE_TAKEOVER,
  TRUST_NOTICE_VIEWER_PORT,
  TRUST_NOTICE_VIEWER_TUNNEL,
} from "./models.mjs";

const SANDBOX_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;
const SIZE_RE = /^sealed-(\d+)x(\d+)$/;
const MIN_TAKEOVER_POLL_MS = 200;
const MAX_TAKEOVER_POLL_MS = 2000;
const INSPECT_CUSTOM = Symbol.for("nodejs.util.inspect.custom");

/**
 * Self-contained Python 3 stdlib helper executed via POST /v1/sandboxes/{id}/exec
 * when native /desktop/* endpoints return 503 desktop_control_not_enabled or 404.
 * Payload is passed over stdin as JSON (zero shell interpolation).
 */
export const X11_EXEC_FALLBACK_HELPER = [
  "import base64, json, os, shutil, subprocess, sys, tempfile, time",
  "BUTTONS = {'left': '1', 'middle': '2', 'right': '3'}",
  "KEY_MAP = {'return': 'Return', 'enter': 'Return', 'esc': 'Escape', 'escape': 'Escape',",
  "  'tab': 'Tab', 'backspace': 'BackSpace', 'delete': 'Delete', 'space': 'space',",
  "  'up': 'Up', 'down': 'Down', 'left': 'Left', 'right': 'Right', 'home': 'Home',",
  "  'end': 'End', 'page_up': 'Prior', 'page_down': 'Next', 'pageup': 'Prior',",
  "  'pagedown': 'Next', 'ctrl': 'Control_L', 'control': 'Control_L', 'alt': 'Alt_L',",
  "  'shift': 'Shift_L', 'super': 'Super_L', 'meta': 'Super_L', 'cmd': 'Super_L'}",
  "def map_key(k):",
  "    parts = [KEY_MAP.get(p.strip().lower(), p.strip()) for p in str(k).split('+') if p.strip()]",
  "    return '+'.join(parts) if parts else str(k)",
  "def run_xdo(args, env):",
  "    p = subprocess.run(['xdotool'] + args, env=env, capture_output=True, text=True, timeout=15)",
  "    if p.returncode != 0:",
  "        raise RuntimeError(p.stderr.strip() or f'xdotool exit {p.returncode}')",
  "    return p.stdout",
  "def get_geom(env):",
  "    out = run_xdo(['getdisplaygeometry'], env).strip().split()",
  "    return (int(out[0]), int(out[1])) if len(out) >= 2 else (1280, 800)",
  "def get_cursor(env):",
  "    try:",
  "        out = run_xdo(['getmouselocation', '--shell'], env)",
  "        kv = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)",
  "        return [int(kv['X']), int(kv['Y'])]",
  "    except Exception:",
  "        return None",
  "def png_dims(data):",
  "    if len(data) >= 24 and data[:8] == b'\\x89PNG\\r\\n\\x1a\\n':",
  "        return int.from_bytes(data[16:20], 'big'), int.from_bytes(data[20:24], 'big')",
  "    return 0, 0",
  "def capture(env, fmt, quality, scale, region, dw, dh):",
  "    ext = 'jpg' if fmt == 'jpeg' else 'png'",
  "    fd, path = tempfile.mkstemp(prefix='cc-shot-', suffix='.' + ext, dir='/tmp')",
  "    os.close(fd)",
  "    try:",
  "        cmd = ['scrot', '-o']",
  "        if fmt == 'jpeg': cmd += ['-q', str(quality)]",
  "        cmd.append(path)",
  "        p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=15)",
  "        if p.returncode != 0: raise RuntimeError(p.stderr.strip() or 'scrot failed')",
  "        if (scale and scale != 100) or region:",
  "            mag = shutil.which('magick') or shutil.which('convert')",
  "            if mag:",
  "                mcmd = [mag, path]",
  "                if region: mcmd += ['-crop', f\"{region['w']}x{region['h']}+{region['x']}+{region['y']}\", '+repage']",
  "                if scale and scale != 100: mcmd += ['-resize', f'{scale}%']",
  "                if fmt == 'jpeg': mcmd += ['-quality', str(quality)]",
  "                mcmd.append(path)",
  "                subprocess.run(mcmd, env=env, capture_output=True, text=True, timeout=15, check=True)",
  "        raw = open(path, 'rb').read()",
  "        w, h = png_dims(raw)",
  "        return {'format': fmt, 'width': w or dw, 'height': h or dh, 'desktop_width': dw, 'desktop_height': dh, 'scale': scale or 100, 'data_base64': base64.b64encode(raw).decode('ascii')}",
  "    finally:",
  "        try: os.unlink(path)",
  "        except OSError: pass",
  "def main():",
  "    t0 = time.monotonic()",
  "    req = json.loads(sys.stdin.read())",
  "    env = dict(os.environ, DISPLAY=req.get('display_env') or ':1')",
  "    dw, dh = get_geom(env)",
  "    op = req['op']",
  "    if op == 'screenshot':",
  "        shot = capture(env, req.get('format', 'png'), int(req.get('quality', 80)), int(req.get('scale', 100)), req.get('region'), dw, dh)",
  "        print(json.dumps({'ok': True, 'backend': 'x11-exec', 'duration_ms': int((time.monotonic()-t0)*1000), **shot}))",
  "        return",
  "    cs = req.get('coordinate_space') or {}",
  "    sx = (lambda v: int(round(v * dw / cs['width']))) if cs.get('width') else (lambda v: int(v))",
  "    sy = (lambda v: int(round(v * dh / cs['height']))) if cs.get('height') else (lambda v: int(v))",
  "    done = 0",
  "    try:",
  "        for act in req.get('actions', []):",
  "            t = act['type']",
  "            if t == 'move': run_xdo(['mousemove', '--sync', str(sx(act['x'])), str(sy(act['y']))], env)",
  "            elif t in ('click', 'double_click', 'triple_click'):",
  "                if act.get('x') is not None and act.get('y') is not None:",
  "                    run_xdo(['mousemove', '--sync', str(sx(act['x'])), str(sy(act['y']))], env)",
  "                rep = {'click': '1', 'double_click': '2', 'triple_click': '3'}[t]",
  "                btn = BUTTONS.get(act.get('button', 'left'), '1')",
  "                run_xdo(['click', '--repeat', rep, btn], env)",
  "            elif t == 'mouse_down':",
  "                if act.get('x') is not None and act.get('y') is not None:",
  "                    run_xdo(['mousemove', '--sync', str(sx(act['x'])), str(sy(act['y']))], env)",
  "                run_xdo(['mousedown', BUTTONS.get(act.get('button', 'left'), '1')], env)",
  "            elif t == 'mouse_up':",
  "                if act.get('x') is not None and act.get('y') is not None:",
  "                    run_xdo(['mousemove', '--sync', str(sx(act['x'])), str(sy(act['y']))], env)",
  "                run_xdo(['mouseup', BUTTONS.get(act.get('button', 'left'), '1')], env)",
  "            elif t == 'drag':",
  "                btn = BUTTONS.get(act.get('button', 'left'), '1')",
  "                raw_pts = act.get('path')",
  "                if raw_pts:",
  "                    pts = [(p[0], p[1]) if isinstance(p, (list, tuple)) else (p['x'], p['y']) for p in raw_pts]",
  "                else:",
  "                    end_x = act['x'] if act.get('x') is not None else act['end_x']",
  "                    end_y = act['y'] if act.get('y') is not None else act['end_y']",
  "                    if act.get('start_x') is not None and act.get('start_y') is not None:",
  "                        pts = [(act['start_x'], act['start_y']), (end_x, end_y)]",
  "                    else:",
  "                        pts = [(end_x, end_y)]",
  "                if len(pts) >= 2:",
  "                    run_xdo(['mousemove', '--sync', str(sx(pts[0][0])), str(sy(pts[0][1]))], env)",
  "                    run_xdo(['mousedown', btn], env)",
  "                    for px, py in pts[1:]: run_xdo(['mousemove', '--sync', str(sx(px)), str(sy(py))], env)",
  "                    run_xdo(['mouseup', btn], env)",
  "                else:",
  "                    run_xdo(['mousedown', btn], env)",
  "                    run_xdo(['mousemove', '--sync', str(sx(pts[0][0])), str(sy(pts[0][1]))], env)",
  "                    run_xdo(['mouseup', btn], env)",
  "            elif t == 'scroll':",
  "                if act.get('x') is not None and act.get('y') is not None:",
  "                    run_xdo(['mousemove', '--sync', str(sx(act['x'])), str(sy(act['y']))], env)",
  "                d = act.get('direction')",
  "                if d:",
  "                    amt = max(1, min(50, abs(int(act.get('amount') or 3))))",
  "                    btn = {'up': '4', 'down': '5', 'left': '6', 'right': '7'}[d]",
  "                    run_xdo(['click', '--repeat', str(amt), btn], env)",
  "                else:",
  "                    dy, dx = int(act.get('delta_y') or 0), int(act.get('delta_x') or 0)",
  "                    if dy != 0:",
  "                        amt_y = max(1, min(50, (abs(dy) + 99) // 100))",
  "                        run_xdo(['click', '--repeat', str(amt_y), '5' if dy > 0 else '4'], env)",
  "                    if dx != 0:",
  "                        amt_x = max(1, min(50, (abs(dx) + 99) // 100))",
  "                        run_xdo(['click', '--repeat', str(amt_x), '7' if dx > 0 else '6'], env)",
  "                    if dy == 0 and dx == 0:",
  "                        run_xdo(['click', '--repeat', '3', '5'], env)",
  "            elif t == 'type':",
  "                run_xdo(['type', '--delay', str(int(act.get('delay_ms', 12))), '--', str(act['text'])], env)",
  "            elif t == 'key':",
  "                if act.get('keys'):",
  "                    chord = map_key('+'.join(str(k) for k in act['keys']))",
  "                else:",
  "                    chord = map_key(act['key'])",
  "                run_xdo(['key', '--', chord], env)",
  "            elif t == 'hold_key':",
  "                k = map_key(act['key'])",
  "                run_xdo(['keydown', '--', k], env)",
  "                time.sleep(max(0.0, float(act.get('duration_ms', 100)) / 1000.0))",
  "                run_xdo(['keyup', '--', k], env)",
  "            elif t == 'wait':",
  "                time.sleep(max(0.0, float(act.get('duration_ms', 100)) / 1000.0))",
  "            else:",
  "                raise ValueError(f'unsupported action type: {t}')",
  "            done += 1",
  "        shot = None",
  "        if req.get('include_screenshot'):",
  "            settle = float(req.get('settle_ms') or 0) / 1000.0",
  "            if settle > 0: time.sleep(settle)",
  "            shot = capture(env, req.get('screenshot_format', 'png'), int(req.get('screenshot_quality', 80)), int(req.get('screenshot_scale', 100)), None, dw, dh)",
  "        print(json.dumps({'ok': True, 'backend': 'x11-exec', 'actions_executed': done, 'desktop_width': dw, 'desktop_height': dh, 'cursor': get_cursor(env), 'screenshot': shot, 'duration_ms': int((time.monotonic()-t0)*1000)}))",
  "    except Exception as exc:",
  "        print(json.dumps({'ok': False, 'error': 'desktop_input_failed', 'message': str(exc), 'actions_executed': done, 'input_sent': True, 'backend': 'x11-exec'}))",
  "main()",
].join("\n");

const INT_ACTION_FIELDS = [
  "x",
  "y",
  "start_x",
  "start_y",
  "delta_x",
  "delta_y",
  "amount",
  "delay_ms",
  "duration_ms",
];

/**
 * Ensure coordinate and integer fields sent to native /desktop/input are rounded integers
 * so Pydantic strict int fields on #2584 never reject float coordinates with 422.
 * @param {import("./models.d.ts").DesktopAction} action
 * @returns {import("./models.d.ts").DesktopAction}
 */
function normalizeAction(action) {
  /** @type {Record<string, any>} */
  const out = { ...action };
  for (const field of INT_ACTION_FIELDS) {
    if (typeof out[field] === "number" && Number.isFinite(out[field])) {
      out[field] = Math.round(out[field]);
    }
  }
  if (Array.isArray(out.path)) {
    out.path = out.path.map((pt) =>
      Array.isArray(pt)
        ? [Math.round(Number(pt[0])), Math.round(Number(pt[1]))]
        : [Math.round(Number(pt.x)), Math.round(Number(pt.y))],
    );
  }
  return /** @type {import("./models.d.ts").DesktopAction} */ (out);
}

/**
 * @param {string} sandboxId
 * @returns {string}
 */
function validateSandboxId(sandboxId) {
  const s = String(sandboxId ?? "").trim();
  if (!SANDBOX_ID_RE.test(s)) {
    throw new Error(`Invalid sandboxId: ${JSON.stringify(sandboxId)}`);
  }
  return s;
}

/**
 * @param {Record<string, any>} view
 * @returns {string}
 */
function templateStartState(view) {
  const ts = view?.template_start;
  if (ts && typeof ts === "object" && typeof ts.state === "string") {
    return ts.state;
  }
  return "";
}

/**
 * Parse desktop takeover/control status aligned with polariscomputer#2595
 * (DesktopControlStatusResponse / DesktopTakeoverResponse).
 * @param {string} sandboxId
 * @param {Record<string, any>} data
 */
function parseControlStatus(sandboxId, data) {
  const controller =
    data?.controller === "human" ||
    data?.owner === "human" ||
    data?.human_in_control === true
      ? "human"
      : "agent";
  const expiresAt =
    typeof data?.expires_at === "string"
      ? data.expires_at
      : typeof data?.lease_expires_at === "string"
        ? data.lease_expires_at
        : null;
  const remainingSeconds =
    typeof data?.remaining_seconds === "number" && Number.isFinite(data.remaining_seconds)
      ? Math.max(0, Math.trunc(data.remaining_seconds))
      : 0;
  return {
    sandboxId: typeof data?.sandbox_id === "string" ? data.sandbox_id : sandboxId,
    controller,
    owner: controller,
    humanInControl: controller === "human",
    holder: typeof data?.holder === "string" && data.holder.length > 0 ? data.holder : null,
    leaseId: typeof data?.lease_id === "string" && data.lease_id.length > 0 ? data.lease_id : null,
    startedAt: typeof data?.started_at === "string" ? data.started_at : null,
    renewedAt: typeof data?.renewed_at === "string" ? data.renewed_at : null,
    expiresAt,
    leaseExpiresAt: expiresAt,
    remainingSeconds,
    expiredAutoHandback: Boolean(data?.expired_auto_handback),
    action: data?.action === "started" || data?.action === "renewed" ? data.action : null,
    reason: typeof data?.reason === "string" ? data.reason : null,
    viewerUrl: typeof data?.viewer_url === "string" ? data.viewer_url : null,
    trustNotice: TRUST_NOTICE_TAKEOVER,
    raw: data ?? {},
  };
}

/**
 * @param {Record<string, any>} raw
 * @param {string | null} receiptId
 * @param {string | null} receiptUrl
 * @param {string} defaultBackend
 * @returns {Screenshot}
 */
function screenshotFromJson(raw, receiptId, receiptUrl, defaultBackend = "unknown") {
  const fmt = raw.format === "jpeg" ? "jpeg" : "png";
  const mediaType = fmt === "jpeg" ? "image/jpeg" : "image/png";
  const b64 = String(raw.data_base64 ?? "");
  const bytes = new Uint8Array(Buffer.from(b64, "base64"));
  return new Screenshot({
    data: bytes,
    mediaType,
    format: fmt,
    width: Number(raw.width ?? 0),
    height: Number(raw.height ?? 0),
    desktopWidth: raw.desktop_width != null ? Number(raw.desktop_width) : null,
    desktopHeight: raw.desktop_height != null ? Number(raw.desktop_height) : null,
    scale: Number(raw.scale ?? 100),
    backend: String(raw.backend ?? defaultBackend),
    durationMs: Number(raw.duration_ms ?? 0),
    receiptId: typeof raw.room_receipt_id === "string" ? raw.room_receipt_id : receiptId,
    receiptUrl: typeof raw.room_receipt_url === "string" ? raw.room_receipt_url : receiptUrl,
  });
}

export class Desktop {
  /**
   * @param {{
   *   sandboxId: string,
   *   client: CathedralHTTPClient,
   *   transport?: "auto" | "native" | "exec",
   *   waitOnTakeover?: boolean,
   *   takeoverPollMs?: number,
   *   takeoverTimeoutMs?: number,
   *   onHumanInControl?: ((err: DesktopHumanInControlError) => void | Promise<void>) | null,
   * }} init
   */
  constructor(init) {
    this.id = validateSandboxId(init.sandboxId);
    this._client = init.client;
    this.transport = init.transport ?? "auto";
    this._nativeAvailable = this.transport === "exec" ? false : null;
    this.waitOnTakeover = Boolean(init.waitOnTakeover);
    this.takeoverPollMs = init.takeoverPollMs ?? 500;
    this.takeoverTimeoutMs = init.takeoverTimeoutMs ?? 300_000;
    this.onHumanInControl = init.onHumanInControl ?? null;
    /** @type {import("./models.d.ts").StepReceipt[]} */
    this._steps = [];
    this._deleted = false;
  }

  /** @returns {"native" | "exec" | "auto"} */
  get activeTransport() {
    if (this.transport === "exec" || this._nativeAvailable === false) return "exec";
    if (this.transport === "native" || this._nativeAvailable === true) return "native";
    return "auto";
  }

  toString() {
    return `Desktop(id=${JSON.stringify(this.id)}, transport=${JSON.stringify(this.activeTransport)})`;
  }

  [INSPECT_CUSTOM]() {
    return this.toString();
  }

  /**
   * Connect to an existing sealed desktop sandbox.
   * @param {string} sandboxId
   * @param {{
   *   transport?: "auto" | "native" | "exec",
   *   waitOnTakeover?: boolean,
   *   takeoverPollMs?: number,
   *   takeoverTimeoutMs?: number,
   *   onHumanInControl?: ((err: DesktopHumanInControlError) => void | Promise<void>) | null,
   *   apiKey?: string,
   *   apiBase?: string,
   *   unsealedOptOut?: boolean,
   *   client?: CathedralHTTPClient,
   * }} [options]
   * @returns {Desktop}
   */
  static connect(sandboxId, options = {}) {
    const client =
      options.client ??
      new CathedralHTTPClient({
        apiKey: options.apiKey,
        apiBase: options.apiBase,
        unsealedOptOut: options.unsealedOptOut,
      });
    return new Desktop({
      sandboxId,
      client,
      transport: options.transport,
      waitOnTakeover: options.waitOnTakeover,
      takeoverPollMs: options.takeoverPollMs,
      takeoverTimeoutMs: options.takeoverTimeoutMs,
      onHumanInControl: options.onHumanInControl,
    });
  }

  /**
   * Create a sealed desktop sandbox and optionally wait until it is running and ready.
   * @param {{
   *   size?: string,
   *   keepAlive?: boolean,
   *   maxSpendUsd?: number | string,
   *   network?: "internet" | "deny_all" | "allowlist",
   *   egressAllowlist?: string[],
   *   lifetimeSeconds?: number,
   *   template?: string | null,
   *   image?: string | null,
   *   labels?: Record<string, string>,
   *   transport?: "auto" | "native" | "exec",
   *   wait?: boolean,
   *   waitTimeoutMs?: number,
   *   waitPollMs?: number,
   *   waitOnTakeover?: boolean,
   *   takeoverPollMs?: number,
   *   takeoverTimeoutMs?: number,
   *   onHumanInControl?: ((err: DesktopHumanInControlError) => void | Promise<void>) | null,
   *   apiKey?: string,
   *   apiBase?: string,
   *   unsealedOptOut?: boolean,
   *   client?: CathedralHTTPClient,
   *   idempotencyKey?: string,
   * }} [options]
   * @returns {Promise<Desktop>}
   */
  static async create(options = {}) {
    const client =
      options.client ??
      new CathedralHTTPClient({
        apiKey: options.apiKey,
        apiBase: options.apiBase,
        unsealedOptOut: options.unsealedOptOut,
      });

    const size = options.size ?? "sealed-4x8";
    const template = options.template === undefined ? "desktop" : options.template;
    /** @type {Record<string, any>} */
    const body = {
      required_hardware: "amd_sev_snp",
      network: options.network ?? "internet",
    };

    if (options.image) {
      body.template = size;
      body.image = options.image;
    } else if (template !== null) {
      body.template = template;
      if (template === "desktop" && size !== "sealed-4x8") {
        const m = SIZE_RE.exec(size);
        if (m) {
          body.resources = { cpu: Number(m[1]), memory_gib: Number(m[2]) };
        }
      }
    } else {
      body.template = size;
    }

    if (options.egressAllowlist) {
      body.egress_allowlist = options.egressAllowlist;
    }
    if (options.keepAlive === true) {
      body.keep_alive = true;
      if (options.lifetimeSeconds !== undefined) body.lifetime_seconds = Math.trunc(options.lifetimeSeconds);
    } else if (options.keepAlive === false) {
      body.keep_alive = false;
      body.lifetime_seconds = Math.trunc(options.lifetimeSeconds ?? 3600);
    } else if (options.lifetimeSeconds !== undefined) {
      body.lifetime_seconds = Math.trunc(options.lifetimeSeconds);
    }

    if (options.maxSpendUsd !== undefined) {
      body.max_spend_usd = String(options.maxSpendUsd);
    }

    body.labels = { sdk: "cathedral-computer-ts", ...(options.labels ?? {}) };

    const idem = options.idempotencyKey ?? newIdempotencyKey("cc-create");
    const t0 = performance.now();
    const { data: created } = await client.requestJson("POST", "/v1/sandboxes", {
      jsonBody: body,
      idempotencyKey: idem,
      retryOnTransient: true,
    });

    let view = created;
    const sandboxId = validateSandboxId(String(view.id ?? view.sandbox_id ?? ""));

    if (options.wait !== false) {
      const waitTimeoutMs = options.waitTimeoutMs ?? 180_000;
      const waitPollMs = options.waitPollMs ?? 500;
      const deadline = Date.now() + waitTimeoutMs;
      while (true) {
        const state = String(view.state ?? "");
        const tstart = templateStartState(view);
        if (state === "failed" || state === "deleting" || state === "deleted") {
          throw new DesktopNotReadyError(
            503,
            `sandbox_${state}`,
            `Desktop ${sandboxId} entered state ${state}: ${String(view.error_code ?? state)}`,
            { detail: view },
          );
        }
        if (tstart === "failed") {
          throw new DesktopNotReadyError(
            503,
            "desktop_start_failed",
            `Desktop template start failed for ${sandboxId}.`,
            { detail: view },
          );
        }
        if (state === "running" && tstart !== "waiting" && tstart !== "starting") {
          break;
        }
        if (Date.now() >= deadline) {
          throw new DesktopNotReadyError(
            504,
            "create_timeout",
            `Desktop ${sandboxId} did not become ready within ${Math.round(waitTimeoutMs / 1000)}s (state=${state}, template_start=${tstart}).`,
            { detail: view },
          );
        }
        await sleep(waitPollMs);
        const polled = await client.requestJson("GET", `/v1/sandboxes/${sandboxId}`, {
          retryOnTransient: true,
        });
        view = polled.data;
      }
    }

    const desktop = new Desktop({
      sandboxId,
      client,
      transport: options.transport,
      waitOnTakeover: options.waitOnTakeover,
      takeoverPollMs: options.takeoverPollMs,
      takeoverTimeoutMs: options.takeoverTimeoutMs,
      onHumanInControl: options.onHumanInControl,
    });

    const elapsedMs = performance.now() - t0;
    const rid = typeof view.create_receipt_id === "string"
      ? view.create_receipt_id
      : typeof view.room_receipt_id === "string"
        ? view.room_receipt_id
        : null;
    desktop._recordStep(
      "create",
      "api",
      rid,
      rid ? `/v1/receipts/${rid}` : null,
      elapsedMs,
      `create size=${size}`,
    );
    return desktop;
  }

  /**
   * @param {import("./models.d.ts").StepReceipt["kind"]} kind
   * @param {string} transport
   * @param {string | null} receiptId
   * @param {string | null} receiptUrl
   * @param {number} latencyMs
   * @param {string} summary
   */
  _recordStep(kind, transport, receiptId, receiptUrl, latencyMs, summary) {
    this._steps.push({
      step: this._steps.length + 1,
      kind,
      transport,
      receiptId,
      receiptUrl,
      latencyMs: Math.round(latencyMs * 100) / 100,
      summary,
    });
  }

  _shouldTryNative() {
    if (this.transport === "exec") return false;
    if (this.transport === "native") return true;
    return this._nativeAvailable !== false;
  }

  /**
   * @param {unknown} err
   * @returns {boolean}
   */
  _shouldFallbackError(err) {
    if (this.transport !== "auto") return false;
    if (err instanceof DesktopInputUncertainError) return false;
    if (err instanceof DesktopControlDisabledError) return true;
    if (err instanceof DesktopAPIError && err.statusCode === 404) return true;
    return false;
  }

  /**
   * Execute an async operation and automatically pause/resume on 409 desktop_human_in_control.
   * Never retries DesktopInputUncertainError or any error where inputSent is true.
   *
   * @template T
   * @param {() => Promise<T>} fn
   * @param {{
   *   timeoutMs?: number,
   *   pollIntervalMs?: number,
   *   maxTakeoverWaits?: number,
   *   onHumanInControl?: ((err: DesktopHumanInControlError) => void | Promise<void>) | null,
   *   signal?: AbortSignal,
   * }} [options]
   * @returns {Promise<T>}
   */
  async withTakeoverWait(fn, options = {}) {
    const maxWaits = options.maxTakeoverWaits ?? 3;
    const onHuman = options.onHumanInControl ?? this.onHumanInControl;
    let waits = 0;

    while (true) {
      try {
        return await fn();
      } catch (err) {
        // Never retry partial/uncertain input failures!
        if (err instanceof DesktopInputUncertainError) {
          throw err;
        }
        if (err instanceof DesktopHumanInControlError && err.inputSent === false && waits < maxWaits) {
          waits += 1;
          if (onHuman) {
            await onHuman(err);
          }
          await this.waitForAgentControl({
            timeoutMs: options.timeoutMs ?? this.takeoverTimeoutMs,
            pollIntervalMs:
              options.pollIntervalMs ??
              (err.retryAfterMs != null
                ? Math.min(MAX_TAKEOVER_POLL_MS, Math.max(MIN_TAKEOVER_POLL_MS, err.retryAfterMs))
                : this.takeoverPollMs),
            signal: options.signal,
          });
          continue;
        }
        throw err;
      }
    }
  }

  /**
   * Poll GET /v1/sandboxes/{id}/desktop/control until control returns to the agent.
   * @param {{
   *   timeoutMs?: number,
   *   pollIntervalMs?: number,
   *   onPoll?: ((status: import("./models.d.ts").ControlStatus) => void | Promise<void>),
   *   signal?: AbortSignal,
   * }} [options]
   */
  async waitForAgentControl(options = {}) {
    const timeoutMs = options.timeoutMs ?? this.takeoverTimeoutMs;
    const pollIntervalMs = Math.min(
      MAX_TAKEOVER_POLL_MS,
      Math.max(MIN_TAKEOVER_POLL_MS, options.pollIntervalMs ?? this.takeoverPollMs),
    );
    const deadline = Date.now() + timeoutMs;

    while (true) {
      if (options.signal?.aborted) {
        throw new DesktopHumanInControlError(
          409,
          "desktop_human_in_control",
          "Stopped waiting for human handback because caller aborted.",
        );
      }
      const status = await this.controlStatus();
      if (options.onPoll) {
        await options.onPoll(status);
      }
      if (!status.humanInControl) {
        return status;
      }
      if (Date.now() >= deadline) {
        throw new DesktopHumanInControlError(
          409,
          "desktop_human_in_control",
          `Human still holds desktop control after waiting ${timeoutMs}ms.`,
          {
            controller: status.controller,
            owner: status.owner,
            holder: status.holder,
            reason: status.reason,
            leaseId: status.leaseId,
            expiresAt: status.expiresAt,
            leaseExpiresAt: status.leaseExpiresAt,
            detail: status.raw,
          },
        );
      }
      await sleep(Math.min(pollIntervalMs, Math.max(10, deadline - Date.now())));
    }
  }

  /**
   * Acquire or renew a human takeover lease (polariscomputer#2595 DesktopTakeoverRequest).
   * Agent desktop input calls receive 409 desktop_human_in_control while the lease is live.
   * @param {{ ttlSeconds?: number, force?: boolean, leaseId?: string, viewerGrantId?: string }} [options]
   */
  async takeover(options = {}) {
    const t0 = performance.now();
    /** @type {Record<string, unknown>} */
    const body = {};
    if (options.ttlSeconds !== undefined) body.ttl_seconds = Math.trunc(options.ttlSeconds);
    if (options.force !== undefined) body.force = Boolean(options.force);
    if (options.leaseId !== undefined) body.lease_id = options.leaseId;
    if (options.viewerGrantId !== undefined) body.viewer_grant_id = options.viewerGrantId;

    const { data } = await this._client.requestJson("POST", `/v1/sandboxes/${this.id}/desktop/takeover`, {
      jsonBody: body,
    });
    const status = parseControlStatus(this.id, {
      ...data,
      controller: data.controller ?? data.owner ?? "human",
    });
    this._recordStep(
      "takeover",
      "api",
      typeof data.room_receipt_id === "string" ? data.room_receipt_id : null,
      typeof data.room_receipt_url === "string" ? data.room_receipt_url : null,
      performance.now() - t0,
      `takeover controller=${status.controller}`,
    );
    return status;
  }

  /**
   * Hand desktop control back from human to agent (polariscomputer#2595 DesktopHandbackRequest).
   * @param {{ leaseId?: string }} [options]
   */
  async handback(options = {}) {
    const t0 = performance.now();
    /** @type {Record<string, unknown>} */
    const body = {};
    if (options.leaseId !== undefined) body.lease_id = options.leaseId;

    const { data } = await this._client.requestJson("POST", `/v1/sandboxes/${this.id}/desktop/handback`, {
      jsonBody: body,
    });
    const status = parseControlStatus(this.id, {
      ...data,
      controller: data.controller ?? data.owner ?? "agent",
    });
    this._recordStep(
      "handback",
      "api",
      typeof data.room_receipt_id === "string" ? data.room_receipt_id : null,
      typeof data.room_receipt_url === "string" ? data.room_receipt_url : null,
      performance.now() - t0,
      `handback controller=${status.controller}`,
    );
    return status;
  }

  /**
   * Query current desktop control ownership (agent vs human).
   */
  async controlStatus() {
    const { data } = await this._client.requestJson("GET", `/v1/sandboxes/${this.id}/desktop/control`, {
      retryOnTransient: true,
    });
    return parseControlStatus(this.id, data);
  }

  /**
   * Run the self-contained X11 helper over receipted POST /v1/sandboxes/{id}/exec (stdin JSON).
   * @param {Record<string, unknown>} payload
   * @param {{ timeoutSeconds?: number, isInput?: boolean }} [options]
   */
  async _execHelper(payload, options = {}) {
    const isInput = Boolean(options.isInput);
    const { data } = await this._client.requestJson("POST", `/v1/sandboxes/${this.id}/exec`, {
      jsonBody: {
        command: ["python3", "-c", X11_EXEC_FALLBACK_HELPER],
        stdin: JSON.stringify(payload),
        timeout_seconds: options.timeoutSeconds ?? 35,
      },
      isInput,
      retryOnTransient: false,
    });

    const receiptId = typeof data.room_receipt_id === "string" ? data.room_receipt_id : null;
    const receiptUrl = typeof data.room_receipt_url === "string" ? data.room_receipt_url : null;

    if (data.timed_out) {
      if (isInput) {
        throw new DesktopInputUncertainError(504, "desktop_timeout", "Desktop exec helper timed out.", {
          actionsExecuted: 0,
          detail: data,
        });
      }
      throw new DesktopAPIError(504, "desktop_timeout", "Desktop exec helper timed out.", { detail: data });
    }

    const stdout = String(data.stdout ?? "").trim();
    /** @type {Record<string, any>} */
    let doc;
    try {
      doc = JSON.parse(stdout);
    } catch {
      const msg = String(data.stderr ?? "").trim().slice(0, 240) || `Desktop exec helper exited ${data.exit_code}.`;
      if (isInput) {
        throw new DesktopInputUncertainError(502, "desktop_input_failed", msg, {
          actionsExecuted: 0,
          detail: data,
        });
      }
      throw new DesktopAPIError(502, "desktop_control_failed", msg, { detail: data });
    }

    if (doc.ok !== true) {
      const code = String(doc.error ?? (isInput ? "desktop_input_failed" : "desktop_control_failed"));
      const msg = String(doc.message ?? code);
      if (doc.input_sent === true || isInput) {
        throw new DesktopInputUncertainError(502, code, msg, {
          actionsExecuted: Number(doc.actions_executed ?? 0),
          detail: doc,
        });
      }
      throw new DesktopAPIError(502, code, msg, { detail: doc });
    }

    return { doc, receiptId, receiptUrl };
  }

  /**
   * Capture a screenshot using native /desktop/screenshot or automatic receipted /exec fallback.
   * @param {{
   *   format?: "png" | "jpeg",
   *   quality?: number,
   *   scale?: number,
   *   region?: { x: number, y: number, w: number, h: number } | null,
   *   display?: "auto" | "x11" | "sway",
   *   timeoutSeconds?: number,
   *   waitOnTakeover?: boolean,
   *   takeoverTimeoutMs?: number,
   *   signal?: AbortSignal,
   * }} [options]
   * @returns {Promise<Screenshot>}
   */
  async screenshot(options = {}) {
    const execOnce = async () => {
      const fmt = options.format ?? "png";
      const quality = options.quality ?? 80;
      const scale = options.scale ?? 100;
      const display = options.display ?? "auto";
      const timeoutSeconds = options.timeoutSeconds ?? 15;
      const t0 = performance.now();

      if (this._shouldTryNative()) {
        try {
          /** @type {Record<string, string | number>} */
          const query = {
            format: fmt,
            quality,
            scale,
            encoding: "binary",
            display,
            timeout_seconds: timeoutSeconds,
          };
          if (options.region) {
            const r = options.region;
            query.region = `${r.x},${r.y},${r.w},${r.h}`;
          }
          const res = await this._client.requestRaw("GET", `/v1/sandboxes/${this.id}/desktop/screenshot`, {
            query,
            retryOnTransient: true,
            signal: options.signal,
          });
          this._nativeAvailable = true;
          const elapsedMs = performance.now() - t0;
          const mediaType = res.headers.get("content-type")?.split(";")[0]?.trim() || (fmt === "jpeg" ? "image/jpeg" : "image/png");
          const receiptId = res.headers.get("x-room-receipt-id");
          const receiptUrl = res.headers.get("x-room-receipt-url") ?? (receiptId ? `/v1/sandboxes/${this.id}/receipts/${receiptId}` : null);
          const shot = new Screenshot({
            data: res.body,
            mediaType,
            format: mediaType === "image/jpeg" ? "jpeg" : "png",
            width: Number(res.headers.get("x-desktop-width") ?? 0),
            height: Number(res.headers.get("x-desktop-height") ?? 0),
            desktopWidth: res.headers.get("x-desktop-native-width") ? Number(res.headers.get("x-desktop-native-width")) : null,
            desktopHeight: res.headers.get("x-desktop-native-height") ? Number(res.headers.get("x-desktop-native-height")) : null,
            scale,
            backend: res.headers.get("x-desktop-backend") ?? "native",
            durationMs: Math.round(elapsedMs),
            receiptId,
            receiptUrl,
          });
          this._recordStep(
            "screenshot",
            "native",
            shot.receiptId,
            shot.receiptUrl,
            elapsedMs,
            `screenshot ${shot.width}x${shot.height} (${shot.backend})`,
          );
          return shot;
        } catch (err) {
          if (!this._shouldFallbackError(err)) throw err;
          this._nativeAvailable = false;
        }
      }

      const { doc, receiptId, receiptUrl } = await this._execHelper(
        {
          op: "screenshot",
          format: fmt,
          quality,
          scale,
          region: options.region ?? null,
        },
        { timeoutSeconds: Math.max(timeoutSeconds + 10, 25), isInput: false },
      );
      const elapsedMs = performance.now() - t0;
      const shot = screenshotFromJson(doc, receiptId, receiptUrl, "x11-exec");
      this._recordStep(
        "screenshot",
        "exec",
        shot.receiptId,
        shot.receiptUrl,
        elapsedMs,
        `screenshot ${shot.width}x${shot.height} (${shot.backend})`,
      );
      return shot;
    };

    const shouldWait = options.waitOnTakeover ?? this.waitOnTakeover;
    return shouldWait
      ? this.withTakeoverWait(execOnce, { timeoutMs: options.takeoverTimeoutMs, signal: options.signal })
      : execOnce();
  }

  /**
   * Execute 1..64 GUI actions in a single call, optionally returning a post-action screenshot.
   * Uses native /desktop/input with automatic fallback to receipted /exec on 503/404.
   * Never auto-retries DesktopInputUncertainError.
   *
   * @param {import("./models.d.ts").DesktopAction[]} actions
   * @param {{
   *   coordinateSpace?: [number, number] | { width: number, height: number } | null,
   *   includeScreenshot?: boolean,
   *   screenshotFormat?: "png" | "jpeg",
   *   screenshotQuality?: number,
   *   screenshotScale?: number,
   *   settleMs?: number,
   *   display?: "auto" | "x11" | "sway",
   *   timeoutSeconds?: number,
   *   waitOnTakeover?: boolean,
   *   takeoverTimeoutMs?: number,
   *   signal?: AbortSignal,
   * }} [options]
   * @returns {Promise<import("./models.d.ts").ActionResult>}
   */
  async batch(actions, options = {}) {
    if (!Array.isArray(actions) || actions.length === 0) {
      throw new Error("batch(actions) requires a non-empty array of actions.");
    }
    const normalizedActions = actions.map(normalizeAction);
    const coordSpace = options.coordinateSpace
      ? Array.isArray(options.coordinateSpace)
        ? { width: Math.round(options.coordinateSpace[0]), height: Math.round(options.coordinateSpace[1]) }
        : { width: Math.round(options.coordinateSpace.width), height: Math.round(options.coordinateSpace.height) }
      : undefined;

    const execOnce = async () => {
      const t0 = performance.now();
      /** @type {Record<string, any>} */
      const payload = {
        actions: normalizedActions,
        include_screenshot: Boolean(options.includeScreenshot),
        screenshot_format: options.screenshotFormat ?? "png",
        screenshot_quality: options.screenshotQuality ?? 80,
        screenshot_scale: options.screenshotScale ?? 100,
        settle_ms: options.settleMs ?? 120,
        display: options.display ?? "auto",
        timeout_seconds: options.timeoutSeconds ?? 20,
      };
      if (coordSpace) payload.coordinate_space = coordSpace;

      if (this._shouldTryNative()) {
        try {
          const { data } = await this._client.requestJson("POST", `/v1/sandboxes/${this.id}/desktop/input`, {
            jsonBody: payload,
            isInput: true,
            retryOnTransient: false,
            signal: options.signal,
          });
          this._nativeAvailable = true;
          const elapsedMs = performance.now() - t0;
          const receiptId = typeof data.room_receipt_id === "string" ? data.room_receipt_id : null;
          const receiptUrl = typeof data.room_receipt_url === "string"
            ? data.room_receipt_url
            : receiptId
              ? `/v1/sandboxes/${this.id}/receipts/${receiptId}`
              : null;
          const shot = data.screenshot ? screenshotFromJson(data.screenshot, receiptId, receiptUrl, String(data.backend ?? "native")) : null;
          const cursor =
            data.cursor && typeof data.cursor === "object"
              ? /** @type {[number, number]} */ ([Number(data.cursor.x ?? data.cursor[0] ?? 0), Number(data.cursor.y ?? data.cursor[1] ?? 0)])
              : null;
          const result = {
            ok: Boolean(data.ok ?? true),
            backend: String(data.backend ?? "native"),
            actionsExecuted: Number(data.actions_executed ?? actions.length),
            durationMs: Number(data.duration_ms ?? Math.round(elapsedMs)),
            desktopWidth: data.desktop_width != null ? Number(data.desktop_width) : null,
            desktopHeight: data.desktop_height != null ? Number(data.desktop_height) : null,
            cursor,
            screenshot: shot,
            receiptId,
            receiptUrl,
          };
          this._recordStep(
            "input",
            "native",
            receiptId,
            receiptUrl,
            elapsedMs,
            `batch(${actions.map((a) => a.type).join(",")})`,
          );
          return result;
        } catch (err) {
          if (!this._shouldFallbackError(err)) throw err;
          this._nativeAvailable = false;
        }
      }

      const { doc, receiptId, receiptUrl } = await this._execHelper(
        { op: "input", ...payload },
        { timeoutSeconds: Math.max((options.timeoutSeconds ?? 20) + 15, 35), isInput: true },
      );
      const elapsedMs = performance.now() - t0;
      const shot = doc.screenshot ? screenshotFromJson(doc.screenshot, receiptId, receiptUrl, "x11-exec") : null;
      const cursor = Array.isArray(doc.cursor) && doc.cursor.length >= 2
        ? /** @type {[number, number]} */ ([Number(doc.cursor[0]), Number(doc.cursor[1])])
        : null;
      const result = {
        ok: true,
        backend: String(doc.backend ?? "x11-exec"),
        actionsExecuted: Number(doc.actions_executed ?? actions.length),
        durationMs: Number(doc.duration_ms ?? Math.round(elapsedMs)),
        desktopWidth: doc.desktop_width != null ? Number(doc.desktop_width) : null,
        desktopHeight: doc.desktop_height != null ? Number(doc.desktop_height) : null,
        cursor,
        screenshot: shot,
        receiptId,
        receiptUrl,
      };
      this._recordStep(
        "input",
        "exec",
        receiptId,
        receiptUrl,
        elapsedMs,
        `batch(${actions.map((a) => a.type).join(",")})`,
      );
      return result;
    };

    const shouldWait = options.waitOnTakeover ?? this.waitOnTakeover;
    return shouldWait
      ? this.withTakeoverWait(execOnce, { timeoutMs: options.takeoverTimeoutMs, signal: options.signal })
      : execOnce();
  }

  /** @param {number} x @param {number} y @param {Parameters<Desktop["batch"]>[1]} [options] */
  move(x, y, options) {
    return this.batch([{ type: "move", x, y }], options);
  }

  /**
   * @param {number} [x]
   * @param {number} [y]
   * @param {Parameters<Desktop["batch"]>[1] & { button?: "left" | "right" | "middle" }} [options]
   */
  click(x, y, options = {}) {
    const { button = "left", ...rest } = options;
    /** @type {import("./models.d.ts").DesktopAction} */
    const action = { type: "click", button };
    if (x !== undefined) action.x = x;
    if (y !== undefined) action.y = y;
    return this.batch([action], rest);
  }

  /**
   * @param {number} [x]
   * @param {number} [y]
   * @param {Parameters<Desktop["batch"]>[1] & { button?: "left" | "right" | "middle" }} [options]
   */
  doubleClick(x, y, options = {}) {
    const { button = "left", ...rest } = options;
    /** @type {import("./models.d.ts").DesktopAction} */
    const action = { type: "double_click", button };
    if (x !== undefined) action.x = x;
    if (y !== undefined) action.y = y;
    return this.batch([action], rest);
  }

  /**
   * @param {number} [x]
   * @param {number} [y]
   * @param {Parameters<Desktop["batch"]>[1] & { button?: "left" | "right" | "middle" }} [options]
   */
  tripleClick(x, y, options = {}) {
    const { button = "left", ...rest } = options;
    /** @type {import("./models.d.ts").DesktopAction} */
    const action = { type: "triple_click", button };
    if (x !== undefined) action.x = x;
    if (y !== undefined) action.y = y;
    return this.batch([action], rest);
  }

  /** @param {number} [x] @param {number} [y] @param {Parameters<Desktop["batch"]>[1]} [options] */
  rightClick(x, y, options = {}) {
    return this.click(x, y, { ...options, button: "right" });
  }

  /** @param {number} [x] @param {number} [y] @param {Parameters<Desktop["batch"]>[1]} [options] */
  middleClick(x, y, options = {}) {
    return this.click(x, y, { ...options, button: "middle" });
  }

  /** @param {{ x?: number, y?: number, button?: "left" | "right" | "middle" } & Parameters<Desktop["batch"]>[1]} [options] */
  mouseDown(options = {}) {
    const { x, y, button = "left", ...rest } = options;
    /** @type {import("./models.d.ts").DesktopAction} */
    const action = { type: "mouse_down", button };
    if (x !== undefined) action.x = x;
    if (y !== undefined) action.y = y;
    return this.batch([action], rest);
  }

  /** @param {{ x?: number, y?: number, button?: "left" | "right" | "middle" } & Parameters<Desktop["batch"]>[1]} [options] */
  mouseUp(options = {}) {
    const { x, y, button = "left", ...rest } = options;
    /** @type {import("./models.d.ts").DesktopAction} */
    const action = { type: "mouse_up", button };
    if (x !== undefined) action.x = x;
    if (y !== undefined) action.y = y;
    return this.batch([action], rest);
  }

  /**
   * Drag from (startX, startY) to (x, y) (or along a multi-point path).
   * Wire schema matches polariscomputer#2584 DesktopAction:
   * - point-to-point: { type: "drag", start_x, start_y, x, y, button }
   * - multi-point: { type: "drag", path: [[x0, y0], [x1, y1], ...], button }
   *
   * Accepts x/y (preferred) or endX/endY aliases, and path as [x, y][] or { x, y }[].
   *
   * @param {{
   *   startX?: number,
   *   startY?: number,
   *   x?: number,
   *   y?: number,
   *   endX?: number,
   *   endY?: number,
   *   path?: Array<[number, number] | { x: number, y: number }>,
   *   button?: "left" | "right" | "middle",
   * } & Parameters<Desktop["batch"]>[1]} options
   */
  drag(options) {
    const { startX, startY, x, y, endX, endY, path, button = "left", ...rest } = options;
    /** @type {any} */
    const action = { type: "drag", button };
    if (path !== undefined) {
      if (!Array.isArray(path) || path.length < 2) {
        throw new Error("drag path requires at least 2 points.");
      }
      action.path = path.map((pt) =>
        Array.isArray(pt) ? [Math.round(pt[0]), Math.round(pt[1])] : [Math.round(pt.x), Math.round(pt.y)],
      );
    } else {
      const targetX = x ?? endX;
      const targetY = y ?? endY;
      if (targetX === undefined || targetY === undefined) {
        throw new Error("drag requires x and y (or endX/endY, or path).");
      }
      if (startX !== undefined && startY !== undefined) {
        action.start_x = Math.round(startX);
        action.start_y = Math.round(startY);
      } else if (startX !== undefined || startY !== undefined) {
        throw new Error("drag requires startX and startY together.");
      }
      action.x = Math.round(targetX);
      action.y = Math.round(targetY);
    }
    return this.batch([action], rest);
  }

  /**
   * @param {string} text
   * @param {Parameters<Desktop["batch"]>[1] & { delayMs?: number }} [options]
   */
  type(text, options = {}) {
    const { delayMs = 12, ...rest } = options;
    return this.batch([{ type: "type", text, delay_ms: delayMs }], rest);
  }

  /**
   * @param {string | string[]} keyOrKeys
   * @param {Parameters<Desktop["batch"]>[1]} [options]
   */
  key(keyOrKeys, options = {}) {
    /** @type {import("./models.d.ts").DesktopAction} */
    const action = Array.isArray(keyOrKeys)
      ? { type: "key", keys: keyOrKeys }
      : { type: "key", key: keyOrKeys };
    return this.batch([action], options);
  }

  /** @param {string} key @param {number} durationMs @param {Parameters<Desktop["batch"]>[1]} [options] */
  holdKey(key, durationMs, options = {}) {
    return this.batch([{ type: "hold_key", key, duration_ms: durationMs }], options);
  }

  /**
   * @param {{
   *   x?: number,
   *   y?: number,
   *   direction?: "up" | "down" | "left" | "right",
   *   amount?: number,
   *   deltaX?: number,
   *   deltaY?: number,
   * } & Parameters<Desktop["batch"]>[1]} [options]
   */
  scroll(options = {}) {
    const { x, y, direction, amount, deltaX, deltaY, ...rest } = options;
    /** @type {any} */
    const action = { type: "scroll" };
    if (x !== undefined) action.x = x;
    if (y !== undefined) action.y = y;
    if (direction !== undefined) action.direction = direction;
    if (amount !== undefined) action.amount = amount;
    if (deltaX !== undefined) action.delta_x = deltaX;
    if (deltaY !== undefined) action.delta_y = deltaY;
    return this.batch([action], rest);
  }

  /** @param {number} [durationMs] @param {Parameters<Desktop["batch"]>[1]} [options] */
  wait(durationMs = 1000, options = {}) {
    return this.batch([{ type: "wait", duration_ms: durationMs }], options);
  }

  /**
   * Run a receipted command inside the desktop sandbox via POST /v1/sandboxes/{id}/exec.
   * @param {string | string[]} command
   * @param {{ timeoutSeconds?: number, cwd?: string, env?: Record<string, string>, stdin?: string }} [options]
   * @returns {Promise<import("./models.d.ts").ExecResult>}
   */
  async run(command, options = {}) {
    const argv = Array.isArray(command) ? command : ["sh", "-lc", command];
    /** @type {Record<string, unknown>} */
    const body = {
      command: argv,
      timeout_seconds: options.timeoutSeconds ?? 30,
    };
    if (options.cwd !== undefined) body.cwd = options.cwd;
    if (options.env !== undefined) body.env = options.env;
    if (options.stdin !== undefined) body.stdin = options.stdin;

    const t0 = performance.now();
    const { data } = await this._client.requestJson("POST", `/v1/sandboxes/${this.id}/exec`, {
      jsonBody: body,
    });
    const elapsedMs = performance.now() - t0;
    const receiptId = typeof data.room_receipt_id === "string" ? data.room_receipt_id : null;
    const receiptUrl = typeof data.room_receipt_url === "string"
      ? data.room_receipt_url
      : receiptId
        ? `/v1/sandboxes/${this.id}/receipts/${receiptId}`
        : null;
    this._recordStep("exec", "api", receiptId, receiptUrl, elapsedMs, `exec ${argv[0] ?? ""}`);
    return {
      exitCode: Number(data.exit_code ?? 0),
      stdout: String(data.stdout ?? ""),
      stderr: String(data.stderr ?? ""),
      durationMs: Number(data.duration_ms ?? Math.round(elapsedMs)),
      receiptId,
      receiptUrl,
      timedOut: Boolean(data.timed_out),
    };
  }

  /**
   * Return local step receipts and optionally fetch/verify remote receipts and evidence.
   * @param {{ includeRemote?: boolean, verify?: boolean, includeEvidence?: boolean }} [options]
   * @returns {Promise<import("./models.d.ts").ReceiptReport>}
   */
  async receipts(options = {}) {
    const includeRemote = options.includeRemote !== false;
    let remoteReceipts = null;
    let verification = null;
    let evidence = null;

    if (includeRemote) {
      const r = await this._client.requestJson("GET", `/v1/sandboxes/${this.id}/receipts`, {
        retryOnTransient: true,
      });
      remoteReceipts = r.data;
    }
    if (options.verify) {
      const v = await this._client.requestJson("GET", `/v1/sandboxes/${this.id}/receipts/verify`, {
        retryOnTransient: true,
      });
      verification = v.data;
    }
    if (options.includeEvidence) {
      const e = await this._client.requestJson("GET", `/v1/sandboxes/${this.id}/evidence`, {
        retryOnTransient: true,
      });
      evidence = e.data;
    }

    const stepReceiptIds = this._steps
      .map((s) => s.receiptId)
      .filter((id) => typeof id === "string" && id.length > 0);

    return {
      sandboxId: this.id,
      steps: [...this._steps],
      stepReceiptIds: /** @type {string[]} */ (stepReceiptIds),
      remoteReceipts,
      verification,
      evidence,
      trustNotice: TRUST_NOTICE_RECEIPTS,
    };
  }

  /**
   * Return a live viewer URL with an explicit honest trust warning.
   * Prefers private port 6080 grant when enabled; falls back to /work/desktop-url.txt.
   * @param {{ ttlSeconds?: number, preferPrivatePort?: boolean }} [options]
   * @returns {Promise<import("./models.d.ts").ViewerLink>}
   */
  async viewerUrl(options = {}) {
    const ttlSeconds = options.ttlSeconds ?? 900;
    const preferPrivatePort = options.preferPrivatePort !== false;

    if (preferPrivatePort) {
      try {
        const { data } = await this._client.requestJson("POST", `/v1/sandboxes/${this.id}/ports`, {
          jsonBody: { port: 6080, ttl_seconds: Math.trunc(ttlSeconds), public: false },
        });
        const url = String(data.url_hint ?? "");
        if (url) {
          return {
            url,
            mode: "port_6080",
            portToken: typeof data.port_token === "string" ? data.port_token : null,
            linkId: typeof data.link_id === "string" ? data.link_id : null,
            expiresAt: typeof data.expires_at === "string" ? data.expires_at : null,
            trustWarning: TRUST_NOTICE_VIEWER_PORT,
          };
        }
      } catch (err) {
        if (!(err instanceof DesktopAPIError) || ![403, 404, 409, 503].includes(err.statusCode)) {
          throw err;
        }
      }
    }

    const res = await this.run(["cat", "/work/desktop-url.txt"], { timeoutSeconds: 15 });
    const tunnelUrl = res.stdout.trim();
    if (res.exitCode !== 0 || !tunnelUrl) {
      throw new DesktopNotReadyError(
        503,
        "viewer_not_available",
        "No private port-6080 viewer or /work/desktop-url.txt quick tunnel found for this room.",
      );
    }
    return {
      url: tunnelUrl,
      mode: "cloudflare_quick_tunnel",
      trustWarning: TRUST_NOTICE_VIEWER_TUNNEL,
    };
  }

  /**
   * Delete the desktop sandbox idempotently and optionally wait for cleanup confirmation.
   * @param {{ wait?: boolean, timeoutMs?: number, pollIntervalMs?: number, idempotencyKey?: string }} [options]
   */
  async delete(options = {}) {
    const idem = options.idempotencyKey ?? newIdempotencyKey("cc-delete");
    const t0 = performance.now();
    let { data: body } = await this._client.requestJson("DELETE", `/v1/sandboxes/${this.id}`, {
      idempotencyKey: idem,
      retryOnTransient: true,
    });
    this._deleted = true;

    let cleanupConfirmed = body.state === "deleted" && body.cleanup_state === "confirmed";
    if (options.wait !== false && !cleanupConfirmed) {
      const deadline = Date.now() + (options.timeoutMs ?? 120_000);
      const pollMs = options.pollIntervalMs ?? 500;
      while (Date.now() < deadline) {
        try {
          const polled = await this._client.requestJson("GET", `/v1/sandboxes/${this.id}`);
          body = polled.data;
        } catch (err) {
          if (err instanceof DesktopAPIError && err.statusCode === 404) {
            cleanupConfirmed = true;
            break;
          }
          throw err;
        }
        if (body.state === "deleted" && (body.cleanup_state == null || body.cleanup_state === "confirmed")) {
          cleanupConfirmed = true;
          break;
        }
        await sleep(pollMs);
      }
    }

    const elapsedMs = performance.now() - t0;
    const rid = typeof body.delete_receipt_id === "string"
      ? body.delete_receipt_id
      : typeof body.room_receipt_id === "string"
        ? body.room_receipt_id
        : null;
    this._recordStep(
      "delete",
      "api",
      rid,
      rid ? `/v1/receipts/${rid}` : null,
      elapsedMs,
      `delete cleanup_confirmed=${cleanupConfirmed}`,
    );
    return {
      sandboxId: this.id,
      deleted: true,
      cleanupConfirmed,
      latencyMs: Math.round(elapsedMs * 100) / 100,
    };
  }

  async [Symbol.asyncDispose]() {
    if (!this._deleted) {
      await this.delete({ wait: false });
    }
  }
}
