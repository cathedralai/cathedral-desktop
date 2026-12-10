/**
 * Error hierarchy for the Cathedral Computer Use TypeScript/ESM SDK.
 * Aligned with sdk/src/cathedral_computer/errors.py.
 */

export class CathedralError extends Error {
  /** @param {string} message */
  constructor(message) {
    super(message);
    this.name = new.target.name;
  }
}

export class DesktopAuthError extends CathedralError {}

export class DesktopAPIError extends CathedralError {
  /**
   * @param {number} statusCode
   * @param {string} code
   * @param {string} message
   * @param {{ detail?: Record<string, unknown>, idempotencyKey?: string | null }} [options]
   */
  constructor(statusCode, code, message, options = {}) {
    super(`HTTP ${statusCode} (${code}): ${message}`);
    this.statusCode = statusCode;
    this.code = code;
    this.apiMessage = message;
    this.detail = options.detail ?? {};
    this.idempotencyKey = options.idempotencyKey ?? null;
  }
}

export class DesktopSoldOutError extends DesktopAPIError {}

export class DesktopControlDisabledError extends DesktopAPIError {}

export class DesktopNotReadyError extends DesktopAPIError {}

/**
 * Raised when the desktop returns 409 desktop_human_in_control because a human
 * currently holds takeover control. No input was executed before this refusal.
 */
export class DesktopHumanInControlError extends DesktopAPIError {
  /**
   * @param {number} statusCode
   * @param {string} code
   * @param {string} message
   * @param {{
   *   detail?: Record<string, unknown>,
   *   retryAfterMs?: number | null,
   *   controller?: string,
   *   owner?: string,
   *   holder?: string | null,
   *   reason?: string | null,
   *   leaseId?: string | null,
   *   expiresAt?: string | null,
   *   leaseExpiresAt?: string | null,
   *   idempotencyKey?: string | null,
   * }} [options]
   */
  constructor(statusCode, code, message, options = {}) {
    super(statusCode, code, message, options);
    this.inputSent = false;
    this.controller = options.controller ?? options.owner ?? "human";
    this.owner = this.controller;
    this.holder = options.holder ?? null;
    this.reason = options.reason ?? null;
    this.leaseId = options.leaseId ?? null;
    this.expiresAt = options.leaseExpiresAt ?? options.expiresAt ?? null;
    this.leaseExpiresAt = this.expiresAt;
    this.retryAfterMs = options.retryAfterMs ?? null;
  }
}

/**
 * Raised when input execution failed after one or more actions may already have
 * been sent to the desktop. Never auto-retry this error: take a fresh screenshot
 * first so the caller or model can inspect desktop state.
 */
export class DesktopInputUncertainError extends DesktopAPIError {
  /**
   * @param {number} statusCode
   * @param {string} code
   * @param {string} message
   * @param {{
   *   actionsExecuted?: number,
   *   detail?: Record<string, unknown>,
   *   idempotencyKey?: string | null,
   * }} [options]
   */
  constructor(statusCode, code, message, options = {}) {
    super(statusCode, code, message, options);
    this.actionsExecuted = Number(options.actionsExecuted ?? 0);
    this.inputSent = true;
  }
}
