/**
 * Zero-dependency HTTP client for Cathedral's sandbox and desktop APIs (Node 20+ native fetch).
 *
 * Security properties:
 * - Never follows HTTP redirects (redirect: "manual") so Authorization headers never leak cross-origin.
 * - Always sends an explicit User-Agent header.
 * - Never prints, logs, or includes API keys in inspect/toString/JSON/error strings.
 * - Enforces 0600 permissions on CATHEDRAL_KEY_FILE on POSIX hosts.
 * - Never auto-retries DesktopInputUncertainError or input mutations.
 */

import { randomUUID } from "node:crypto";
import { readFileSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { join, resolve } from "node:path";

import {
  DesktopAPIError,
  DesktopAuthError,
  DesktopControlDisabledError,
  DesktopHumanInControlError,
  DesktopInputUncertainError,
  DesktopNotReadyError,
  DesktopSoldOutError,
} from "./errors.mjs";

export const SDK_VERSION = "0.1.0";
export const DEFAULT_API_BASE = "https://cathedral.computer";
export const USER_AGENT = `cathedral-computer-ts/${SDK_VERSION}`;
export const CLIENT_HEADER = `cathedral-computer-ts/${SDK_VERSION}`;
export const DEFAULT_MAX_RESPONSE_BYTES = 20 * 1024 * 1024;
export const DEFAULT_MAX_ERROR_BYTES = 1 * 1024 * 1024;

const SOLD_OUT_CODES = new Set([
  "sold_out",
  "pool_sold_out",
  "capacity_exhausted",
  "no_capacity",
  "pool_empty",
]);

const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]", "::1"]);

/**
 * Validate API base URL so Bearer tokens are never sent over plaintext HTTP to non-loopback hosts.
 * @param {string} apiBase
 * @param {boolean} [allowInsecureHttp]
 * @returns {URL}
 */
export function validateApiBase(apiBase, allowInsecureHttp = false) {
  let parsed;
  try {
    parsed = new URL(apiBase);
  } catch {
    throw new DesktopAuthError(`Invalid apiBase URL: ${JSON.stringify(apiBase)}`);
  }
  if (parsed.protocol === "https:") {
    return parsed;
  }
  if (parsed.protocol === "http:") {
    if (allowInsecureHttp || LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase())) {
      return parsed;
    }
    throw new DesktopAuthError(
      `Refused insecure non-https apiBase (${parsed.origin}): pass https:// or allowInsecureHttp: true for testing.`,
    );
  }
  throw new DesktopAuthError(`Unsupported apiBase scheme ${parsed.protocol}; expected https:`);
}

/**
 * Validate a relative API path so requestRaw() can never transmit Bearer tokens to another host.
 * @param {string} path
 * @returns {string}
 */
function validateRelativePath(path) {
  if (
    typeof path !== "string" ||
    !path.startsWith("/") ||
    path.startsWith("//") ||
    path.includes("\\")
  ) {
    throw new DesktopAuthError(
      `Refused unsafe request path ${JSON.stringify(path)}: path must start with "/" and never target an external host.`,
    );
  }
  return path;
}

/**
 * @param {string} rawPath
 * @returns {string}
 */
function expandHome(rawPath) {
  if (rawPath === "~") return homedir();
  if (rawPath.startsWith("~/")) return join(homedir(), rawPath.slice(2));
  return rawPath;
}

/** @returns {Record<string, unknown>} */
function readCtcliConfig() {
  const rawPath = process.env.CTCLI_CONFIG || "~/.config/cathedral/ctcli.json";
  const path = resolve(expandHome(rawPath));
  try {
    const parsed = JSON.parse(readFileSync(path, "utf8"));
    if (parsed && typeof parsed === "object" && parsed.auth && typeof parsed.auth === "object") {
      return parsed.auth;
    }
  } catch {
    // Missing or malformed ctcli config is ignored when other credentials are available.
  }
  return {};
}

/**
 * Read an API key file while enforcing POSIX 0600 permissions.
 * @param {string} pathStr
 * @returns {string}
 */
function readKeyFile(pathStr) {
  const path = resolve(expandHome(pathStr));
  let st;
  try {
    st = statSync(path);
  } catch {
    throw new DesktopAuthError(`CATHEDRAL_KEY_FILE does not exist: ${path}`);
  }
  if (!st.isFile()) {
    throw new DesktopAuthError(`CATHEDRAL_KEY_FILE is not a regular file: ${path}`);
  }
  if (process.platform !== "win32" && (st.mode & 0o077) !== 0) {
    throw new DesktopAuthError(
      `CATHEDRAL_KEY_FILE ${path} is group/world-readable; run chmod 600 on it.`,
    );
  }
  const raw = readFileSync(path, "utf8").trim();
  const key = raw.split(/\r?\n/, 1)[0]?.trim() ?? "";
  if (!key) {
    throw new DesktopAuthError(`CATHEDRAL_KEY_FILE ${path} is empty.`);
  }
  return key;
}

/**
 * Resolve { apiKey, apiBase } from explicit args, environment variables, key file, or ctcli config.
 * @param {{ apiKey?: string, apiBase?: string }} [options]
 * @returns {{ apiKey: string, apiBase: string }}
 */
export function resolveCredentials(options = {}) {
  const authCfg = readCtcliConfig();
  const resolvedKey =
    options.apiKey ||
    process.env.CATHEDRAL_API_KEY ||
    process.env.CTCLI_API_KEY ||
    (process.env.CATHEDRAL_KEY_FILE ? readKeyFile(process.env.CATHEDRAL_KEY_FILE) : null) ||
    (typeof authCfg.api_key === "string" ? authCfg.api_key : null);

  if (!resolvedKey || !resolvedKey.trim()) {
    throw new DesktopAuthError(
      "No Cathedral API key found. Set CATHEDRAL_API_KEY, CATHEDRAL_KEY_FILE, " +
        "pass apiKey, or log in with ctcli.",
    );
  }

  let resolvedBase = (
    options.apiBase ||
    process.env.CATHEDRAL_API_BASE ||
    process.env.CTCLI_API_BASE ||
    (typeof authCfg.api_base === "string" ? authCfg.api_base : null) ||
    DEFAULT_API_BASE
  ).replace(/\/+$/, "");

  if (
    resolvedBase === "https://cathedral.computer/api/workers" ||
    resolvedBase === "https://www.cathedral.computer/api/workers"
  ) {
    resolvedBase = resolvedBase.slice(0, -"/api/workers".length);
  }

  return { apiKey: resolvedKey.trim(), apiBase: resolvedBase };
}

/**
 * @param {string} [prefix]
 * @returns {string}
 */
export function newIdempotencyKey(prefix = "cc") {
  return `${prefix}-${randomUUID().replace(/-/g, "")}`;
}

/**
 * @param {string} text
 * @param {string} secret
 * @returns {string}
 */
function redactSecret(text, secret) {
  if (!secret || !text) return text;
  return text.split(secret).join("[REDACTED]");
}

/**
 * @param {number} status
 * @param {Uint8Array} raw
 * @param {string} secret
 * @returns {{ code: string, message: string, detail: Record<string, unknown> }}
 */
function extractError(status, raw, secret) {
  const text = Buffer.from(raw).toString("utf8").trim();
  /** @type {Record<string, unknown>} */
  let parsed = {};
  if (text) {
    try {
      const val = JSON.parse(text);
      parsed = val && typeof val === "object" && !Array.isArray(val) ? val : { raw: text.slice(0, 400) };
    } catch {
      parsed = { raw: text.slice(0, 400) };
    }
  }
  const detail =
    parsed.detail && typeof parsed.detail === "object" && !Array.isArray(parsed.detail)
      ? /** @type {Record<string, unknown>} */ (parsed.detail)
      : parsed;
  const code = String(detail.error ?? parsed.error ?? `http_${status}`);
  const rawMessage = String(detail.message ?? parsed.message ?? (text.slice(0, 400) || `HTTP ${status}`));
  return { code, message: redactSecret(rawMessage, secret), detail };
}

/**
 * @param {Headers} headers
 * @param {Record<string, unknown>} detail
 * @returns {number | null}
 */
function parseRetryAfterMs(headers, detail) {
  if (typeof detail.retry_after_ms === "number" && Number.isFinite(detail.retry_after_ms)) {
    return Math.max(0, detail.retry_after_ms);
  }
  const hdr = headers.get("retry-after");
  if (hdr) {
    const secs = Number(hdr);
    if (Number.isFinite(secs) && secs >= 0) return Math.round(secs * 1000);
  }
  return null;
}

/**
 * @param {number} status
 * @param {Uint8Array} raw
 * @param {Headers} headers
 * @param {{ idempotencyKey?: string | null, isInput?: boolean, secret: string }} ctx
 * @returns {never}
 */
function throwApiError(status, raw, headers, ctx) {
  const { code, message, detail } = extractError(status, raw, ctx.secret);
  const baseOpts = { detail, idempotencyKey: ctx.idempotencyKey ?? null };

  if (status === 401) {
    throw new DesktopAuthError(`HTTP ${status} (${code}): ${message}`);
  }
  if (status === 403) {
    if (code.endsWith("_disabled") || code.endsWith("_not_enabled")) {
      throw new DesktopAPIError(status, code, message, baseOpts);
    }
    throw new DesktopAuthError(`HTTP ${status} (${code}): ${message}`);
  }
  if (status === 409 && code === "desktop_human_in_control") {
    const controller = typeof detail.controller === "string"
      ? detail.controller
      : typeof detail.owner === "string"
        ? detail.owner
        : "human";
    const leaseExpiresAt = typeof detail.lease_expires_at === "string"
      ? detail.lease_expires_at
      : typeof detail.expires_at === "string"
        ? detail.expires_at
        : null;
    throw new DesktopHumanInControlError(status, code, message, {
      ...baseOpts,
      controller,
      owner: controller,
      holder: typeof detail.holder === "string" ? detail.holder : null,
      reason: typeof detail.reason === "string" ? detail.reason : null,
      leaseId: typeof detail.lease_id === "string" ? detail.lease_id : null,
      expiresAt: leaseExpiresAt,
      leaseExpiresAt,
      retryAfterMs: parseRetryAfterMs(headers, detail),
    });
  }
  if (status === 503 && code === "desktop_control_not_enabled") {
    throw new DesktopControlDisabledError(status, code, message, baseOpts);
  }
  if (status === 503 && code === "desktop_not_ready") {
    throw new DesktopNotReadyError(status, code, message, baseOpts);
  }
  if (status === 503 && SOLD_OUT_CODES.has(code)) {
    throw new DesktopSoldOutError(status, code, message, baseOpts);
  }
  if (
    detail.input_sent === true ||
    (ctx.isInput && (status === 504 || code === "desktop_input_failed" || code === "desktop_timeout"))
  ) {
    throw new DesktopInputUncertainError(status, code, message, {
      ...baseOpts,
      actionsExecuted: Number(detail.actions_executed ?? 0),
    });
  }
  throw new DesktopAPIError(status, code, message, baseOpts);
}

/**
 * @param {number} ms
 * @returns {Promise<void>}
 */
export function sleep(ms) {
  return new Promise((resolvePromise) => setTimeout(resolvePromise, ms));
}

/**
 * Read a fetch Response body while enforcing a hard upper byte limit.
 * Checks Content-Length up front and streams chunks so oversized responses are aborted early.
 *
 * @param {Response} res
 * @param {number} maxBytes
 * @param {{ idempotencyKey?: string | null }} ctx
 * @returns {Promise<Uint8Array>}
 */
async function readBoundedBody(res, maxBytes, ctx) {
  const contentLengthHdr = res.headers.get("content-length");
  if (contentLengthHdr !== null) {
    const declared = Number(contentLengthHdr);
    if (Number.isFinite(declared) && declared > maxBytes) {
      await res.body?.cancel("response_too_large").catch(() => {});
      throw new DesktopAPIError(
        res.status,
        "response_too_large",
        `Response body exceeds ${maxBytes} byte limit (Content-Length: ${declared}).`,
        { detail: { max_bytes: maxBytes, content_length: declared }, idempotencyKey: ctx.idempotencyKey ?? null },
      );
    }
  }

  if (!res.body) {
    const buf = new Uint8Array(await res.arrayBuffer());
    if (buf.byteLength > maxBytes) {
      throw new DesktopAPIError(
        res.status,
        "response_too_large",
        `Response body exceeds ${maxBytes} byte limit (${buf.byteLength} bytes).`,
        { detail: { max_bytes: maxBytes, received_bytes: buf.byteLength }, idempotencyKey: ctx.idempotencyKey ?? null },
      );
    }
    return buf;
  }

  const reader = res.body.getReader();
  /** @type {Uint8Array[]} */
  const chunks = [];
  let total = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!value || value.byteLength === 0) continue;
      total += value.byteLength;
      if (total > maxBytes) {
        await reader.cancel("response_too_large").catch(() => {});
        throw new DesktopAPIError(
          res.status,
          "response_too_large",
          `Response body exceeds ${maxBytes} byte limit (stopped after ${total} bytes).`,
          { detail: { max_bytes: maxBytes, received_bytes: total }, idempotencyKey: ctx.idempotencyKey ?? null },
        );
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }

  if (chunks.length === 0) return new Uint8Array(0);
  if (chunks.length === 1) return chunks[0];
  const out = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return out;
}

const INSPECT_CUSTOM = Symbol.for("nodejs.util.inspect.custom");

export class CathedralHTTPClient {
  #apiKey;
  #baseOrigin;

  /**
   * @param {{
   *   apiKey?: string,
   *   apiBase?: string,
   *   unsealedOptOut?: boolean,
   *   allowInsecureHttp?: boolean,
   *   timeoutMs?: number,
   *   maxResponseBytes?: number,
   *   maxErrorBytes?: number,
   *   userAgent?: string,
   *   fetchImpl?: typeof fetch,
   * }} [options]
   */
  constructor(options = {}) {
    const creds = resolveCredentials({ apiKey: options.apiKey, apiBase: options.apiBase });
    const parsedBase = validateApiBase(creds.apiBase, Boolean(options.allowInsecureHttp));
    this.#apiKey = creds.apiKey;
    this.#baseOrigin = parsedBase.origin;
    this.apiBase = creds.apiBase;
    this.unsealedOptOut = Boolean(options.unsealedOptOut);
    this.allowInsecureHttp = Boolean(options.allowInsecureHttp);
    this.timeoutMs = options.timeoutMs ?? 60_000;
    this.maxResponseBytes =
      typeof options.maxResponseBytes === "number" && Number.isFinite(options.maxResponseBytes) && options.maxResponseBytes > 0
        ? Math.floor(options.maxResponseBytes)
        : DEFAULT_MAX_RESPONSE_BYTES;
    this.maxErrorBytes =
      typeof options.maxErrorBytes === "number" && Number.isFinite(options.maxErrorBytes) && options.maxErrorBytes > 0
        ? Math.floor(options.maxErrorBytes)
        : DEFAULT_MAX_ERROR_BYTES;
    this.userAgent = options.userAgent ?? USER_AGENT;
    this._fetch = options.fetchImpl ?? globalThis.fetch;
  }

  toString() {
    return `CathedralHTTPClient(apiBase=${JSON.stringify(this.apiBase)})`;
  }

  toJSON() {
    return { apiBase: this.apiBase, unsealedOptOut: this.unsealedOptOut };
  }

  [INSPECT_CUSTOM]() {
    return this.toString();
  }

  /**
   * Perform an HTTP request with redirect: "manual" so Authorization headers are never leaked.
   *
   * @param {string} method
   * @param {string} path
   * @param {{
   *   query?: Record<string, string | number | boolean | null | undefined>,
   *   jsonBody?: unknown,
   *   headers?: Record<string, string>,
   *   idempotencyKey?: string,
   *   timeoutMs?: number,
   *   maxResponseBytes?: number,
   *   maxErrorBytes?: number,
   *   retryOnTransient?: boolean,
   *   maxRetries?: number,
   *   isInput?: boolean,
   *   signal?: AbortSignal,
   * }} [options]
   * @returns {Promise<{ status: number, body: Uint8Array, headers: Headers }>}
   */
  async requestRaw(method, path, options = {}) {
    const safePath = validateRelativePath(path);
    const url = new URL(`${this.apiBase}${safePath}`);
    if (url.origin !== this.#baseOrigin) {
      throw new DesktopAuthError(
        `Refused cross-origin request to ${url.origin}; expected ${this.#baseOrigin}.`,
      );
    }
    if (options.query) {
      for (const [k, v] of Object.entries(options.query)) {
        if (v !== undefined && v !== null) {
          url.searchParams.set(k, String(v));
        }
      }
    }

    /** @type {Record<string, string>} */
    const headers = {
      Authorization: `Bearer ${this.#apiKey}`,
      "User-Agent": this.userAgent,
      "X-Cathedral-Client": CLIENT_HEADER,
      ...(options.headers ?? {}),
    };
    if (this.unsealedOptOut) {
      headers["X-Cathedral-Unsealed"] = "1";
    }
    if (options.idempotencyKey) {
      headers["Idempotency-Key"] = options.idempotencyKey;
    }

    let body;
    if (options.jsonBody !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(options.jsonBody);
    }

    const isInput = Boolean(options.isInput);
    // Input mutations must never be silently auto-retried on transient errors.
    const canRetry = Boolean(options.retryOnTransient) && !isInput;
    const maxAttempts = canRetry ? Math.max(1, (options.maxRetries ?? 2) + 1) : 1;
    const timeoutMs = options.timeoutMs ?? this.timeoutMs;

    let lastError;
    for (let attempt = 0; attempt < maxAttempts; attempt++) {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(new Error("request_timeout")), timeoutMs);
      const onExternalAbort = () => controller.abort(options.signal?.reason);
      if (options.signal) {
        if (options.signal.aborted) {
          clearTimeout(timer);
          throw new DesktopAPIError(0, "aborted", "Request aborted by caller signal.");
        }
        options.signal.addEventListener("abort", onExternalAbort, { once: true });
      }

      try {
        const res = await this._fetch(url, {
          method,
          headers,
          body,
          redirect: "manual",
          signal: controller.signal,
        });

        // Explicitly refuse redirects so Authorization is never forwarded to another origin.
        if (res.status >= 300 && res.status < 400) {
          await res.body?.cancel("unexpected_redirect").catch(() => {});
          const location = res.headers.get("location") ?? "(no Location header)";
          throw new DesktopAPIError(
            res.status,
            "unexpected_redirect",
            `Refused HTTP ${res.status} redirect to ${redactSecret(location, this.#apiKey)} to protect Authorization header.`,
            { detail: { location }, idempotencyKey: options.idempotencyKey ?? null },
          );
        }

        const isSuccess = res.status >= 200 && res.status < 300;
        const maxBytes = isSuccess
          ? (options.maxResponseBytes ?? this.maxResponseBytes)
          : (options.maxErrorBytes ?? this.maxErrorBytes);
        const raw = await readBoundedBody(res, maxBytes, {
          idempotencyKey: options.idempotencyKey ?? null,
        });
        if (isSuccess) {
          return { status: res.status, body: raw, headers: res.headers };
        }

        const transientStatus = res.status === 429 || res.status === 502 || res.status === 503 || res.status === 504;
        if (canRetry && transientStatus && attempt + 1 < maxAttempts) {
          const { code, detail } = extractError(res.status, raw, this.#apiKey);
          if (
            !SOLD_OUT_CODES.has(code) &&
            code !== "desktop_control_not_enabled" &&
            code !== "desktop_human_in_control" &&
            detail.input_sent !== true
          ) {
            const delayMs = parseRetryAfterMs(res.headers, detail) ?? 150 * (attempt + 1);
            await sleep(Math.min(delayMs, 2000));
            continue;
          }
        }

        throwApiError(res.status, raw, res.headers, {
          idempotencyKey: options.idempotencyKey ?? null,
          isInput,
          secret: this.#apiKey,
        });
      } catch (err) {
        if (err instanceof DesktopAPIError || err instanceof DesktopAuthError) {
          throw err;
        }
        const rawMsg = err instanceof Error ? err.message : String(err);
        const safeMsg = redactSecret(rawMsg, this.#apiKey);
        if (isInput) {
          throw new DesktopInputUncertainError(
            504,
            "desktop_input_transport_error",
            `Input request failed in flight (${safeMsg}); inspect a fresh screenshot before retrying.`,
            { actionsExecuted: 0, idempotencyKey: options.idempotencyKey ?? null },
          );
        }
        lastError = new DesktopAPIError(0, "network_error", safeMsg, {
          idempotencyKey: options.idempotencyKey ?? null,
        });
        if (canRetry && attempt + 1 < maxAttempts) {
          await sleep(150 * (attempt + 1));
          continue;
        }
        throw lastError;
      } finally {
        clearTimeout(timer);
        if (options.signal) {
          options.signal.removeEventListener("abort", onExternalAbort);
        }
      }
    }
    throw lastError ?? new DesktopAPIError(0, "network_error", "Request failed.");
  }

  /**
   * Perform an HTTP request and decode a JSON object response.
   *
   * @param {string} method
   * @param {string} path
   * @param {Parameters<CathedralHTTPClient["requestRaw"]>[2]} [options]
   * @returns {Promise<{ data: Record<string, any>, headers: Headers, status: number }>}
   */
  async requestJson(method, path, options = {}) {
    const res = await this.requestRaw(method, path, options);
    if (res.body.length === 0) {
      return { data: {}, headers: res.headers, status: res.status };
    }
    const text = Buffer.from(res.body).toString("utf8");
    let data;
    try {
      data = JSON.parse(text);
    } catch {
      throw new DesktopAPIError(
        res.status,
        "invalid_json",
        `Expected JSON response from ${method} ${path}, got: ${redactSecret(text.slice(0, 200), this.#apiKey)}`,
      );
    }
    return { data, headers: res.headers, status: res.status };
  }
}
