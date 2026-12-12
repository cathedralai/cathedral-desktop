/**
 * Drop-in Anthropic and OpenAI Computer Use adapters for @cathedral/computer.
 */

import { DesktopInputUncertainError } from "./errors.mjs";

const ANTHROPIC_CLICK_ACTIONS = {
  left_click: { type: "click", button: "left" },
  right_click: { type: "click", button: "right" },
  middle_click: { type: "click", button: "middle" },
  double_click: { type: "double_click", button: "left" },
  triple_click: { type: "triple_click", button: "left" },
};

// The desktop batch call takes 1 to 64 actions (see Desktop.batch in desktop.mjs).
const MAX_BATCH_ACTIONS = 64;
// Longest hold_key and wait one call may do. A longer ask is cut and the result text says so.
const MAX_HOLD_MS = 5000;
const MAX_WAIT_MS = 10000;
const MIN_DURATION_MS = 10;
const MAX_KEY_REPEAT = 100;
const SCROLL_DIRECTIONS = ["up", "down", "left", "right"];
const NOT_EXECUTED = "Not executed: an earlier computer action in this turn failed.";

/**
 * @param {import("./models.mjs").Screenshot} shot
 */
function anthropicImageBlock(shot) {
  return {
    type: "image",
    source: {
      type: "base64",
      media_type: shot.mediaType,
      data: shot.base64,
    },
  };
}

/**
 * @param {string} text
 */
function textBlock(text) {
  return { type: "text", text };
}

/**
 * Build one tool_result. It echoes toolset_name only when the tool_use block had one.
 * @param {string} id
 * @param {string | null} toolset
 * @param {any[]} content
 * @param {boolean} [isError]
 */
function makeResult(id, toolset, content, isError = false) {
  /** @type {Record<string, any>} */
  const out = { type: "tool_result", tool_use_id: id };
  if (toolset !== null) out.toolset_name = toolset;
  if (isError) out.is_error = true;
  out.content = content;
  return out;
}

/**
 * @param {string} id
 * @param {string | null} toolset
 * @param {string} text
 */
function errorResult(id, toolset, text) {
  return makeResult(id, toolset, [textBlock(text)], true);
}

/**
 * @param {any} coord
 * @returns {[number, number] | null}
 */
function parseCoordPair(coord) {
  if (Array.isArray(coord) && coord.length >= 2) {
    return [Number(coord[0]), Number(coord[1])];
  }
  return null;
}

/**
 * @param {any} value
 * @param {string} label
 * @param {boolean} required
 * @returns {[number, number] | null}
 */
function readPair(value, label, required) {
  if (value === undefined || value === null) {
    if (required) throw new Error(`${label} requires [x, y].`);
    return null;
  }
  const pt = parseCoordPair(value);
  if (!pt || !Number.isFinite(pt[0]) || !Number.isFinite(pt[1])) {
    throw new Error(`${label} must be [x, y], got ${JSON.stringify(value)}.`);
  }
  return pt;
}

/**
 * Modifier keys from the `text` field, such as "ctrl+shift".
 * @param {Record<string, any>} inp
 * @returns {string[]}
 */
function modifiersOf(inp) {
  if (typeof inp.text !== "string") return [];
  return inp.text.split("+").map((p) => p.trim()).filter(Boolean);
}

/**
 * @param {number} seconds
 */
function fmtSeconds(seconds) {
  return String(Number.isInteger(seconds) ? seconds : Number(seconds.toFixed(3)));
}

/**
 * Duration of a wait or hold_key: ms to run, seconds asked, and whether it was cut.
 * @param {Record<string, any>} inp
 * @param {number} defaultSeconds
 * @param {number} limitMs
 * @returns {{ ms: number, askedSeconds: number, cut: boolean }}
 */
function readDuration(inp, defaultSeconds, limitMs) {
  const raw = inp.duration ?? defaultSeconds;
  if (typeof raw !== "number" || !Number.isFinite(raw) || raw < 0) {
    throw new Error(`duration must be a number of seconds, got ${JSON.stringify(raw)}.`);
  }
  const askedMs = Math.round(raw * 1000);
  return {
    ms: Math.max(MIN_DURATION_MS, Math.min(askedMs, limitMs)),
    askedSeconds: raw,
    cut: askedMs > limitMs,
  };
}

/**
 * @param {unknown} err
 * @returns {string}
 */
function formatAdapterError(err) {
  if (err instanceof DesktopInputUncertainError) {
    return `Uncertain desktop input failure (${err.actionsExecuted} actions may have executed): ${err.apiMessage}. Take a screenshot to inspect state before retrying.`;
  }
  return err instanceof Error ? err.message : String(err);
}

/** A desktop batch failed. `sent` counts actions per call that went out in earlier batches. */
class SendFailed extends Error {
  /**
   * @param {unknown} cause
   * @param {Map<number, number>} sent
   * @param {number[]} failed
   */
  constructor(cause, sent, failed) {
    super(cause instanceof Error ? cause.message : String(cause));
    this.cause = cause;
    this.sent = new Map(sent);
    this.failed = failed;
  }
}

/**
 * Add how far a split key repeat got, when some of it was sent before the failure.
 * @param {string} text
 * @param {number} sent
 * @param {number} total
 */
function withSent(text, sent, total) {
  if (!sent) return text;
  return `${text}${text.endsWith(".") ? " " : ". "}${sent} of ${total} key presses were sent before the failure.`;
}

export class AnthropicComputerAdapter {
  /**
   * Drop-in adapter for Anthropic's computer tool.
   *
   * The default `toolVersion` is `computer_toolset_20260801`, the only shape current
   * Claude models accept. It needs no beta header. Claude then calls one member per
   * `tool_use` block (`left_click`, `type`, `key`, ...) and the block carries
   * `toolset_name: "computer"`. Every `tool_result` this adapter returns for such a
   * block echoes the same `toolset_name`, because Anthropic rejects a result without it.
   * The tool definition turns `zoom` off, because this adapter does not implement it.
   *
   * `computer_20250124` and `computer_20251124` stay selectable for older models. They
   * use a `name: "computer"` entry with the display size, the action in `input.action`,
   * and a beta header. Their results carry no `toolset_name`.
   *
   * `displayWidth` and `displayHeight` are the size of the screenshots Claude sees, and
   * the pixel space of every coordinate it sends and of `cursor_position`. With
   * `screenshotScale` below 100, set them to the scaled size (desktop size times scale).
   *
   * @param {import("./desktop.mjs").Desktop} desktop
   * @param {{
   *   toolVersion?: "computer_20250124" | "computer_20251124" | "computer_toolset_20260801" | string,
   *   displayWidth?: number,
   *   displayHeight?: number,
   *   screenshotFormat?: "png" | "jpeg",
   *   screenshotQuality?: number,
   *   screenshotScale?: number,
   *   settleMs?: number,
   * }} [options]
   */
  constructor(desktop, options = {}) {
    this.desktop = desktop;
    this.toolVersion = options.toolVersion ?? "computer_toolset_20260801";
    this.displayWidth = options.displayWidth ?? 1280;
    this.displayHeight = options.displayHeight ?? 800;
    this.screenshotFormat = options.screenshotFormat ?? "jpeg";
    this.screenshotQuality = options.screenshotQuality ?? 80;
    this.screenshotScale = options.screenshotScale ?? 100;
    this.settleMs = options.settleMs ?? 120;
    /** @type {[number, number]} */
    this._lastCursor = [0, 0];
  }

  /** @returns {[number, number]} */
  get displaySize() {
    return [this.displayWidth, this.displayHeight];
  }

  /**
   * The Anthropic `tools` entry for this desktop.
   *
   * For the toolset this is only `type` and `configs`. The entry rejects a name or
   * display fields. `zoom` is disabled because this adapter does not implement it.
   */
  toolDefinition() {
    if (this.toolVersion === "computer_toolset_20260801") {
      return { type: "computer_toolset_20260801", configs: { zoom: { enabled: false } } };
    }
    return {
      type: this.toolVersion,
      name: "computer",
      display_width_px: this.displayWidth,
      display_height_px: this.displayHeight,
      display_number: 1,
    };
  }

  /**
   * @param {string} actionName
   * @param {Record<string, any>} inp
   * @returns {import("./models.d.ts").DesktopAction | null}
   */
  _toDesktopAction(actionName, inp) {
    if (actionName === "screenshot" || actionName === "cursor_position") {
      return null;
    }
    if (actionName in ANTHROPIC_CLICK_ACTIONS) {
      const base = ANTHROPIC_CLICK_ACTIONS[/** @type {keyof typeof ANTHROPIC_CLICK_ACTIONS} */ (actionName)];
      const pt = readPair(inp.coordinate, "coordinate", false);
      /** @type {any} */
      const out = { type: base.type, button: base.button };
      if (pt) {
        out.x = pt[0];
        out.y = pt[1];
      }
      const mods = modifiersOf(inp);
      if (mods.length) out.modifiers = mods;
      return out;
    }
    if (actionName === "mouse_move") {
      const pt = readPair(inp.coordinate, "mouse_move coordinate", true);
      if (!pt) throw new Error("mouse_move requires coordinate [x, y].");
      return { type: "move", x: pt[0], y: pt[1] };
    }
    if (actionName === "left_mouse_down") {
      const pt = readPair(inp.coordinate, "coordinate", false);
      return pt ? { type: "mouse_down", button: "left", x: pt[0], y: pt[1] } : { type: "mouse_down", button: "left" };
    }
    if (actionName === "left_mouse_up") {
      const pt = readPair(inp.coordinate, "coordinate", false);
      return pt ? { type: "mouse_up", button: "left", x: pt[0], y: pt[1] } : { type: "mouse_up", button: "left" };
    }
    if (actionName === "left_click_drag") {
      const start = readPair(inp.start_coordinate, "left_click_drag start_coordinate", false) ?? this._lastCursor;
      const end = readPair(inp.coordinate, "left_click_drag coordinate", true);
      if (!end) throw new Error("left_click_drag requires coordinate [x, y].");
      return {
        type: "drag",
        start_x: start[0],
        start_y: start[1],
        x: end[0],
        y: end[1],
        button: "left",
      };
    }
    if (actionName === "scroll") {
      const pt = readPair(inp.coordinate, "coordinate", false);
      const direction = String(inp.scroll_direction ?? "down");
      if (!SCROLL_DIRECTIONS.includes(direction)) {
        throw new Error(`scroll_direction must be one of up, down, left, right, got ${JSON.stringify(direction)}.`);
      }
      /** @type {any} */
      const out = {
        type: "scroll",
        direction,
        amount: Number(inp.scroll_amount ?? 3),
      };
      if (pt) {
        out.x = pt[0];
        out.y = pt[1];
      }
      return out;
    }
    if (actionName === "type") {
      if (inp.text === undefined || inp.text === null) throw new Error("type requires text.");
      return { type: "type", text: String(inp.text), delay_ms: Number(inp.delay_ms ?? 12) };
    }
    if (actionName === "key") {
      const key = String(inp.text ?? inp.key ?? "");
      if (!key) throw new Error("key requires text.");
      return { type: "key", key };
    }
    if (actionName === "hold_key") {
      const key = String(inp.text ?? inp.key ?? "");
      if (!key) throw new Error("hold_key requires text.");
      return { type: "hold_key", key, duration_ms: readDuration(inp, 0.5, MAX_HOLD_MS).ms };
    }
    if (actionName === "wait") {
      return { type: "wait", duration_ms: readDuration(inp, 1, MAX_WAIT_MS).ms };
    }
    if (actionName === "zoom") {
      throw new Error("zoom is turned off for this tool. Take a screenshot instead.");
    }
    throw new Error(`Unsupported Anthropic computer action: ${actionName}`);
  }

  /**
   * Validate one call and turn it into desktop actions. Throws when it is invalid.
   * @param {string} name
   * @param {Record<string, any>} inp
   * @returns {{ kind: "screenshot" | "cursor" | "actions", actions: any[], note: string | null }}
   */
  _plan(name, inp) {
    if (name === "screenshot") return { kind: "screenshot", actions: [], note: null };
    if (name === "cursor_position") return { kind: "cursor", actions: [], note: null };
    if (name === "key") {
      const raw = inp.repeat ?? 1;
      if (typeof raw !== "number" || !Number.isInteger(raw)) {
        throw new Error(`key repeat must be a whole number from 1 to ${MAX_KEY_REPEAT}, got ${JSON.stringify(raw)}.`);
      }
      if (raw < 1 || raw > MAX_KEY_REPEAT) {
        throw new Error(`key repeat must be from 1 to ${MAX_KEY_REPEAT}, got ${raw}.`);
      }
      const act = this._toDesktopAction(name, inp);
      return { kind: "actions", actions: Array.from({ length: raw }, () => ({ ...act })), note: null };
    }
    const act = /** @type {any} */ (this._toDesktopAction(name, inp));
    if (!act) throw new Error(`Unsupported Anthropic computer action: ${name}`);
    let note = null;
    if (name === "hold_key" || name === "wait") {
      const d = name === "hold_key" ? readDuration(inp, 0.5, MAX_HOLD_MS) : readDuration(inp, 1, MAX_WAIT_MS);
      if (d.cut) {
        const done = fmtSeconds(act.duration_ms / 1000);
        const verb = name === "hold_key" ? `Held ${act.key} for` : "Waited";
        note = `${verb} ${done} s (the limit for one call); ${fmtSeconds(d.askedSeconds)} s was asked.`;
      }
    } else if ((name === "scroll" || name === "left_click_drag") && modifiersOf(inp).length) {
      note = `Modifier keys are not supported for ${name}. They were ignored.`;
    }
    return { kind: "actions", actions: [act], note };
  }

  /**
   * @param {{ id: string, name?: string, toolset_name?: string, input?: Record<string, any> }} toolUse
   * @returns {{ id: string, toolset: string | null, name: string, inp: Record<string, any> }}
   */
  _call(toolUse) {
    const inp = toolUse.input ?? {};
    const rawName = toolUse.name === undefined || toolUse.name === null ? "" : String(toolUse.name);
    const name = rawName && rawName !== "computer" ? rawName : String(inp.action ?? "");
    const toolset = typeof toolUse.toolset_name === "string" && toolUse.toolset_name ? toolUse.toolset_name : null;
    return { id: String(toolUse.id), toolset, name, inp };
  }

  /**
   * Pack whole calls into batches of at most 64 actions. A call is split only when it
   * alone has more than 64 actions. Each batch lists { idx, part }: the call index and
   * that call's actions in this batch.
   * @param {any[][]} actionLists
   * @returns {Array<Array<{ idx: number, part: any[] }>>}
   */
  _pack(actionLists) {
    /** @type {Array<Array<{ idx: number, part: any[] }>>} */
    const batches = [];
    /** @type {Array<{ idx: number, part: any[] }>} */
    let cur = [];
    let used = 0;
    actionLists.forEach((acts, idx) => {
      if (acts.length > MAX_BATCH_ACTIONS) {
        if (cur.length) batches.push(cur);
        cur = [];
        used = 0;
        for (let s = 0; s < acts.length; s += MAX_BATCH_ACTIONS) {
          batches.push([{ idx, part: acts.slice(s, s + MAX_BATCH_ACTIONS) }]);
        }
        return;
      }
      if (used + acts.length > MAX_BATCH_ACTIONS) {
        batches.push(cur);
        cur = [];
        used = 0;
      }
      cur.push({ idx, part: acts });
      used += acts.length;
    });
    if (cur.length) batches.push(cur);
    return batches;
  }

  /**
   * Send the calls' actions in batches. Only the last batch asks for a screenshot.
   * Throws SendFailed when a batch fails. It says which calls had actions in the failed
   * batch and how many actions of each call went out before it.
   * @param {any[][]} actionLists
   * @param {boolean} includeScreenshot
   */
  async _send(actionLists, includeScreenshot) {
    const batches = this._pack(actionLists);
    /** @type {Map<number, number>} */
    const sent = new Map();
    let res;
    for (let k = 0; k < batches.length; k++) {
      const batch = batches[k];
      try {
        res = await this.desktop.batch(batch.flatMap((b) => b.part), {
          coordinateSpace: this.displaySize,
          includeScreenshot: includeScreenshot && k === batches.length - 1,
          screenshotFormat: this.screenshotFormat,
          screenshotQuality: this.screenshotQuality,
          screenshotScale: this.screenshotScale,
          settleMs: this.settleMs,
        });
      } catch (err) {
        throw new SendFailed(err, sent, batch.map((b) => b.idx));
      }
      this._rememberCursor(res);
      for (const b of batch) sent.set(b.idx, (sent.get(b.idx) ?? 0) + b.part.length);
    }
    return res;
  }

  /**
   * The backend reports the cursor in desktop pixels. Claude works in screenshot pixels,
   * so keep the cursor in the adapter's display space.
   * @param {any} res
   */
  _rememberCursor(res) {
    if (!res?.cursor) return;
    const dw = res.desktopWidth || this.displayWidth;
    const dh = res.desktopHeight || this.displayHeight;
    this._lastCursor = [
      Math.round((res.cursor[0] * this.displayWidth) / dw),
      Math.round((res.cursor[1] * this.displayHeight) / dh),
    ];
  }

  async _cursorText() {
    const res = await this.desktop.batch([{ type: "wait", duration_ms: MIN_DURATION_MS }]);
    if (!res.cursor) return "cursor position not reported by backend";
    this._rememberCursor(res);
    return `X=${this._lastCursor[0]},Y=${this._lastCursor[1]}`;
  }

  /**
   * Handle a single Anthropic computer tool_use block.
   * @param {{ id: string, name?: string, toolset_name?: string, input?: Record<string, any> }} toolUse
   * @param {{ includeScreenshot?: boolean }} [options]
   */
  async handle(toolUse, options = {}) {
    const call = this._call(toolUse);
    const includeScreenshot = options.includeScreenshot !== false;

    try {
      const plan = this._plan(call.name, call.inp);
      if (plan.kind === "screenshot") {
        const shot = await this.desktop.screenshot({
          format: this.screenshotFormat,
          quality: this.screenshotQuality,
          scale: this.screenshotScale,
        });
        return makeResult(call.id, call.toolset, [anthropicImageBlock(shot)]);
      }

      if (plan.kind === "cursor") {
        return makeResult(call.id, call.toolset, [textBlock(await this._cursorText())]);
      }

      let res;
      try {
        res = await this._send([plan.actions], includeScreenshot);
      } catch (err) {
        if (err instanceof SendFailed) {
          const text = withSent(formatAdapterError(err.cause), err.sent.get(0) ?? 0, plan.actions.length);
          return errorResult(call.id, call.toolset, text);
        }
        throw err;
      }
      /** @type {any[]} */
      const content = [];
      if (res.screenshot) {
        content.push(anthropicImageBlock(res.screenshot));
        if (plan.note) content.push(textBlock(plan.note));
      } else {
        content.push(textBlock(plan.note ?? `ok (${res.actionsExecuted} action executed)`));
      }
      return makeResult(call.id, call.toolset, content);
    } catch (err) {
      return errorResult(call.id, call.toolset, formatAdapterError(err));
    }
  }

  /**
   * Handle a list of Anthropic tool_use blocks from one model turn.
   * Returns exactly one result per tool_use, in the same order.
   *
   * Every call is checked before anything is sent. If one is invalid, nothing runs.
   * Otherwise calls run in order, and after the first failure every later call is
   * answered with `is_error` and "Not executed: an earlier computer action in this turn
   * failed." Consecutive GUI actions (+ an optional trailing screenshot) are fused into
   * a single Desktop.batch(..., { includeScreenshot: true }) call.
   *
   * @param {Array<{ id: string, name?: string, toolset_name?: string, input?: Record<string, any> }>} toolUses
   */
  async handleTurn(toolUses) {
    if (!toolUses || toolUses.length === 0) {
      return [];
    }

    const calls = toolUses.map((tu) => this._call(tu));
    /** @type {Array<ReturnType<AnthropicComputerAdapter["_plan"]>>} */
    const plans = [];
    for (let idx = 0; idx < calls.length; idx++) {
      try {
        plans.push(this._plan(calls[idx].name, calls[idx].inp));
      } catch (err) {
        const msg = formatAdapterError(err);
        const skipped = `Not executed: nothing in this turn was run because call ${idx + 1} is invalid (${msg}).`;
        return calls.map((c, k) => errorResult(c.id, c.toolset, k < idx ? skipped : k === idx ? msg : NOT_EXECUTED));
      }
    }

    /** @type {any[]} */
    const results = [];
    let i = 0;
    while (i < calls.length) {
      if (plans[i].kind !== "actions") {
        const single = await this.handle(toolUses[i]);
        results.push(single);
        i += 1;
        if (single.is_error) break;
        continue;
      }

      /** @type {number[]} */
      const group = [];
      while (i < calls.length && plans[i].kind === "actions") {
        group.push(i);
        i += 1;
      }
      let trailing = -1;
      if (i < calls.length && plans[i].kind === "screenshot") {
        trailing = i;
        i += 1;
      }

      let res;
      try {
        // A drag with no start point begins at the cursor, which earlier calls may have moved.
        const lists = group.map((j) =>
          calls[j].name === "left_click_drag" ? this._plan(calls[j].name, calls[j].inp).actions : plans[j].actions,
        );
        res = await this._send(lists, true);
      } catch (err) {
        const failure = err instanceof SendFailed ? err : new SendFailed(err, new Map(), group.map((_, p) => p));
        const msg = formatAdapterError(failure.cause);
        // Calls whose actions all went out in earlier batches succeeded. Calls in the
        // failed batch get the error. Calls after it were never sent.
        const firstFailed = Math.min(...failure.failed);
        group.forEach((j, pos) => {
          const c = calls[j];
          if (pos < firstFailed) {
            results.push(makeResult(c.id, c.toolset, [textBlock(plans[j].note ?? `ok (batched ${pos + 1}/${group.length})`)]));
          } else if (failure.failed.includes(pos)) {
            results.push(errorResult(c.id, c.toolset, withSent(msg, failure.sent.get(pos) ?? 0, plans[j].actions.length)));
          } else {
            results.push(errorResult(c.id, c.toolset, NOT_EXECUTED));
          }
        });
        break;
      }

      for (let k = 0; k < group.length; k++) {
        const j = group[k];
        const isLast = k === group.length - 1 && trailing < 0;
        const note = plans[j].note;
        /** @type {any[]} */
        let content;
        if (isLast && res.screenshot) {
          content = [anthropicImageBlock(res.screenshot)];
          if (note) content.push(textBlock(note));
        } else {
          content = [textBlock(note ?? `ok (batched ${k + 1}/${group.length})`)];
        }
        results.push(makeResult(calls[j].id, calls[j].toolset, content));
      }

      if (trailing >= 0) {
        const tc = calls[trailing];
        try {
          const shot =
            res.screenshot ??
            (await this.desktop.screenshot({
              format: this.screenshotFormat,
              quality: this.screenshotQuality,
              scale: this.screenshotScale,
            }));
          results.push(makeResult(tc.id, tc.toolset, [anthropicImageBlock(shot)]));
        } catch (err) {
          results.push(errorResult(tc.id, tc.toolset, formatAdapterError(err)));
          break;
        }
      }
    }

    for (const c of calls.slice(results.length)) {
      results.push(errorResult(c.id, c.toolset, NOT_EXECUTED));
    }
    return results;
  }
}

export class OpenAIComputerAdapter {
  /**
   * @param {import("./desktop.mjs").Desktop} desktop
   * @param {{
   *   displayWidth?: number,
   *   displayHeight?: number,
   *   environment?: string,
   *   screenshotFormat?: "png" | "jpeg",
   *   screenshotQuality?: number,
   *   screenshotScale?: number,
   *   settleMs?: number,
   *   onSafetyCheck?: ((checks: Array<Record<string, any>>) => boolean | Promise<boolean>) | null,
   * }} [options]
   */
  constructor(desktop, options = {}) {
    this.desktop = desktop;
    this.displayWidth = options.displayWidth ?? 1280;
    this.displayHeight = options.displayHeight ?? 800;
    this.environment = options.environment ?? "linux";
    this.screenshotFormat = options.screenshotFormat ?? "png";
    this.screenshotQuality = options.screenshotQuality ?? 80;
    this.screenshotScale = options.screenshotScale ?? 100;
    this.settleMs = options.settleMs ?? 120;
    this.onSafetyCheck = options.onSafetyCheck ?? null;
  }

  /** @returns {[number, number]} */
  get displaySize() {
    return [this.displayWidth, this.displayHeight];
  }

  toolDefinition() {
    return {
      type: "computer_use_preview",
      display_width: this.displayWidth,
      display_height: this.displayHeight,
      environment: this.environment,
    };
  }

  /**
   * @param {Record<string, any>} action
   * @returns {import("./models.d.ts").DesktopAction | null}
   */
  _mapAction(action) {
    const kind = String(action?.type ?? "");
    if (kind === "screenshot") return null;
    if (kind === "click") {
      const btn = action.button === "wheel" ? "middle" : (action.button ?? "left");
      return { type: "click", x: Number(action.x), y: Number(action.y), button: btn };
    }
    if (kind === "double_click") {
      return { type: "double_click", x: Number(action.x), y: Number(action.y), button: "left" };
    }
    if (kind === "move") {
      return { type: "move", x: Number(action.x), y: Number(action.y) };
    }
    if (kind === "drag") {
      const path = Array.isArray(action.path)
        ? action.path.map((pt) =>
            Array.isArray(pt)
              ? /** @type {[number, number]} */ ([Number(pt[0]), Number(pt[1])])
              : /** @type {[number, number]} */ ([Number(pt.x), Number(pt.y)]),
          )
        : undefined;
      if (!path || path.length < 2) {
        throw new Error("OpenAI drag action requires path with at least 2 points.");
      }
      return { type: "drag", path, button: "left" };
    }
    if (kind === "scroll") {
      return {
        type: "scroll",
        x: Number(action.x),
        y: Number(action.y),
        delta_x: Number(action.scroll_x ?? 0),
        delta_y: Number(action.scroll_y ?? 0),
      };
    }
    if (kind === "type") {
      return { type: "type", text: String(action.text ?? ""), delay_ms: 12 };
    }
    if (kind === "keypress") {
      const keys = Array.isArray(action.keys) ? action.keys.map(String) : [String(action.key ?? "")];
      return { type: "key", keys };
    }
    if (kind === "wait") {
      return { type: "wait", duration_ms: Number(action.ms ?? 1000) };
    }
    throw new Error(`Unsupported OpenAI computer_call action: ${kind}`);
  }

  /**
   * Handle an OpenAI Responses API `computer_call` item.
   *
   * @param {{
   *   call_id: string,
   *   action: Record<string, any>,
   *   pending_safety_checks?: Array<Record<string, any>>,
   * }} computerCall
   * @param {{ onSafetyCheck?: ((checks: Array<Record<string, any>>) => boolean | Promise<boolean>) | null }} [options]
   */
  async handle(computerCall, options = {}) {
    const callId = String(computerCall.call_id);
    const pending = Array.isArray(computerCall.pending_safety_checks)
      ? computerCall.pending_safety_checks
      : [];
    const safetyHook = options.onSafetyCheck ?? this.onSafetyCheck;

    /** @type {Array<Record<string, any>>} */
    let acknowledged = [];
    if (pending.length > 0) {
      if (!safetyHook) {
        throw new Error(
          `Refused to execute OpenAI computer_call ${callId} with ${pending.length} pending_safety_checks and no onSafetyCheck approval hook.`,
        );
      }
      const approved = await safetyHook(pending);
      if (!approved) {
        throw new Error(`Safety check rejected for OpenAI computer_call ${callId}.`);
      }
      acknowledged = pending.map((c) => ({
        id: c.id,
        code: c.code,
        message: c.message,
      }));
    }

    const mapped = this._mapAction(computerCall.action);
    let shot;
    if (!mapped) {
      shot = await this.desktop.screenshot({
        format: this.screenshotFormat,
        quality: this.screenshotQuality,
        scale: this.screenshotScale,
      });
    } else {
      const res = await this.desktop.batch([mapped], {
        coordinateSpace: this.displaySize,
        includeScreenshot: true,
        screenshotFormat: this.screenshotFormat,
        screenshotQuality: this.screenshotQuality,
        screenshotScale: this.screenshotScale,
        settleMs: this.settleMs,
      });
      shot = res.screenshot ?? (await this.desktop.screenshot({
        format: this.screenshotFormat,
        quality: this.screenshotQuality,
        scale: this.screenshotScale,
      }));
    }

    return {
      type: "computer_call_output",
      call_id: callId,
      acknowledged_safety_checks: acknowledged,
      output: {
        type: "input_image",
        image_url: shot.dataUrl,
      },
    };
  }
}
