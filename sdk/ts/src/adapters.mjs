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
 * @param {unknown} err
 * @returns {string}
 */
function formatAdapterError(err) {
  if (err instanceof DesktopInputUncertainError) {
    return `Uncertain desktop input failure (${err.actionsExecuted} actions may have executed): ${err.apiMessage}. Take a screenshot to inspect state before retrying.`;
  }
  return err instanceof Error ? err.message : String(err);
}

export class AnthropicComputerAdapter {
  /**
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
    this.toolVersion = options.toolVersion ?? "computer_20250124";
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

  toolDefinition() {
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
      const pt = parseCoordPair(inp.coordinate);
      /** @type {any} */
      const out = { type: base.type, button: base.button };
      if (pt) {
        out.x = pt[0];
        out.y = pt[1];
      }
      return out;
    }
    if (actionName === "mouse_move") {
      const pt = parseCoordPair(inp.coordinate);
      if (!pt) throw new Error("mouse_move requires coordinate [x, y].");
      return { type: "move", x: pt[0], y: pt[1] };
    }
    if (actionName === "left_mouse_down") {
      const pt = parseCoordPair(inp.coordinate);
      return pt ? { type: "mouse_down", button: "left", x: pt[0], y: pt[1] } : { type: "mouse_down", button: "left" };
    }
    if (actionName === "left_mouse_up") {
      const pt = parseCoordPair(inp.coordinate);
      return pt ? { type: "mouse_up", button: "left", x: pt[0], y: pt[1] } : { type: "mouse_up", button: "left" };
    }
    if (actionName === "left_click_drag") {
      const start = parseCoordPair(inp.start_coordinate) ?? this._lastCursor;
      const end = parseCoordPair(inp.coordinate);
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
      const pt = parseCoordPair(inp.coordinate);
      /** @type {any} */
      const out = {
        type: "scroll",
        direction: inp.scroll_direction ?? "down",
        amount: Number(inp.scroll_amount ?? 3),
      };
      if (pt) {
        out.x = pt[0];
        out.y = pt[1];
      }
      return out;
    }
    if (actionName === "type") {
      return { type: "type", text: String(inp.text ?? ""), delay_ms: Number(inp.delay_ms ?? 12) };
    }
    if (actionName === "key") {
      return { type: "key", key: String(inp.text ?? inp.key ?? "") };
    }
    if (actionName === "hold_key") {
      return {
        type: "hold_key",
        key: String(inp.text ?? inp.key ?? ""),
        duration_ms: Math.round(Number(inp.duration ?? 0.5) * 1000),
      };
    }
    if (actionName === "wait") {
      return {
        type: "wait",
        duration_ms: Math.round(Number(inp.duration ?? 1) * 1000),
      };
    }
    throw new Error(`Unsupported Anthropic computer action: ${actionName}`);
  }

  /**
   * Handle a single Anthropic computer tool_use block.
   * @param {{ id: string, input?: Record<string, any> }} toolUse
   * @param {{ includeScreenshot?: boolean }} [options]
   */
  async handle(toolUse, options = {}) {
    const toolUseId = String(toolUse.id);
    const inp = toolUse.input ?? {};
    const actionName = String(inp.action ?? "");
    const includeScreenshot = options.includeScreenshot !== false;

    try {
      if (actionName === "screenshot") {
        const shot = await this.desktop.screenshot({
          format: this.screenshotFormat,
          quality: this.screenshotQuality,
          scale: this.screenshotScale,
        });
        return {
          type: "tool_result",
          tool_use_id: toolUseId,
          content: [anthropicImageBlock(shot)],
        };
      }

      if (actionName === "cursor_position") {
        return {
          type: "tool_result",
          tool_use_id: toolUseId,
          content: [{ type: "text", text: `X=${this._lastCursor[0]},Y=${this._lastCursor[1]}` }],
        };
      }

      const act = this._toDesktopAction(actionName, inp);
      if (!act) {
        throw new Error(`Unsupported Anthropic computer action: ${actionName}`);
      }
      const res = await this.desktop.batch([act], {
        coordinateSpace: this.displaySize,
        includeScreenshot,
        screenshotFormat: this.screenshotFormat,
        screenshotQuality: this.screenshotQuality,
        screenshotScale: this.screenshotScale,
        settleMs: this.settleMs,
      });
      if (res.cursor) this._lastCursor = res.cursor;
      const content = res.screenshot
        ? [anthropicImageBlock(res.screenshot)]
        : [{ type: "text", text: `ok (${res.actionsExecuted} action executed)` }];
      return {
        type: "tool_result",
        tool_use_id: toolUseId,
        content,
      };
    } catch (err) {
      return {
        type: "tool_result",
        tool_use_id: toolUseId,
        is_error: true,
        content: [{ type: "text", text: formatAdapterError(err) }],
      };
    }
  }

  /**
   * Handle a list of Anthropic tool_use blocks from one model turn.
   * All actions are validated/mapped up front (all-or-nothing preflight) before any
   * request is sent. Consecutive GUI actions (+ an optional trailing screenshot) are
   * fused into a single Desktop.batch(..., { includeScreenshot: true }) call.
   *
   * @param {Array<{ id: string, name?: string, input?: Record<string, any> }>} toolUses
   */
  async handleTurn(toolUses) {
    if (!toolUses || toolUses.length === 0) {
      return [];
    }

    // All-or-nothing preflight: map and validate every action before sending any call.
    /** @type {Array<{ toolUse: any, id: string, actionName: string, action: import("./models.d.ts").DesktopAction | null }>} */
    const planned = [];
    try {
      for (const tu of toolUses) {
        const inp = tu.input ?? {};
        const actionName = String(inp.action ?? "");
        const mapped = this._toDesktopAction(actionName, inp);
        planned.push({
          toolUse: tu,
          id: String(tu.id),
          actionName,
          action: mapped,
        });
      }
    } catch (err) {
      const msg = formatAdapterError(err);
      return toolUses.map((tu) => ({
        type: "tool_result",
        tool_use_id: String(tu.id),
        is_error: true,
        content: [{ type: "text", text: msg }],
      }));
    }

    /** @type {any[]} */
    const results = [];
    /**
     * @param {number} startIndex
     * @param {string} msg
     */
    const failRemaining = (startIndex, msg) => {
      for (let r = startIndex; r < planned.length; r++) {
        results.push({
          type: "tool_result",
          tool_use_id: planned[r].id,
          is_error: true,
          content: [{ type: "text", text: msg }],
        });
      }
    };

    let i = 0;
    while (i < planned.length) {
      const item = planned[i];

      if (item.actionName === "screenshot" || item.actionName === "cursor_position") {
        const singleRes = await this.handle(item.toolUse);
        results.push(singleRes);
        i += 1;
        if (singleRes.is_error) {
          const first = singleRes.content?.[0];
          const msg = first && "text" in first ? first.text : "Desktop action failed.";
          failRemaining(i, msg);
          break;
        }
        continue;
      }

      // Collect consecutive batchable GUI actions + optional trailing screenshot.
      /** @type {Array<{ toolUse: any, id: string, action: import("./models.d.ts").DesktopAction }>} */
      const group = [];
      let trailingShotToolUse = null;

      while (i < planned.length) {
        const cur = planned[i];
        if (cur.actionName === "screenshot") {
          trailingShotToolUse = cur.toolUse;
          i += 1;
          break;
        }
        if (cur.actionName === "cursor_position") {
          break;
        }
        const action = cur.actionName === "left_click_drag"
          ? this._toDesktopAction(cur.actionName, cur.toolUse.input ?? {})
          : cur.action;
        if (!action) break;
        group.push({ toolUse: cur.toolUse, id: cur.id, action });
        i += 1;
      }

      if (group.length === 0) continue;

      let res;
      try {
        res = await this.desktop.batch(
          group.map((g) => g.action),
          {
            coordinateSpace: this.displaySize,
            includeScreenshot: true,
            screenshotFormat: this.screenshotFormat,
            screenshotQuality: this.screenshotQuality,
            screenshotScale: this.screenshotScale,
            settleMs: this.settleMs,
          },
        );
      } catch (err) {
        const msg = formatAdapterError(err);
        for (const g of group) {
          results.push({
            type: "tool_result",
            tool_use_id: g.id,
            is_error: true,
            content: [{ type: "text", text: msg }],
          });
        }
        if (trailingShotToolUse) {
          results.push({
            type: "tool_result",
            tool_use_id: String(trailingShotToolUse.id),
            is_error: true,
            content: [{ type: "text", text: msg }],
          });
        }
        failRemaining(i, msg);
        break;
      }

      if (res.cursor) this._lastCursor = res.cursor;

      for (let k = 0; k < group.length; k++) {
        const isLast = k === group.length - 1 && !trailingShotToolUse;
        results.push({
          type: "tool_result",
          tool_use_id: group[k].id,
          content:
            isLast && res.screenshot
              ? [anthropicImageBlock(res.screenshot)]
              : [{ type: "text", text: `ok (batched ${k + 1}/${group.length})` }],
        });
      }

      if (trailingShotToolUse) {
        if (res.screenshot) {
          results.push({
            type: "tool_result",
            tool_use_id: String(trailingShotToolUse.id),
            content: [anthropicImageBlock(res.screenshot)],
          });
        } else {
          try {
            const shot = await this.desktop.screenshot({
              format: this.screenshotFormat,
              quality: this.screenshotQuality,
              scale: this.screenshotScale,
            });
            results.push({
              type: "tool_result",
              tool_use_id: String(trailingShotToolUse.id),
              content: [anthropicImageBlock(shot)],
            });
          } catch (err) {
            const msg = formatAdapterError(err);
            results.push({
              type: "tool_result",
              tool_use_id: String(trailingShotToolUse.id),
              is_error: true,
              content: [{ type: "text", text: msg }],
            });
            failRemaining(i, msg);
            break;
          }
        }
      }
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
