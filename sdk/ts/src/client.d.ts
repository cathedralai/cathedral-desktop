export declare const SDK_VERSION: string;
export declare const DEFAULT_API_BASE: string;
export declare const USER_AGENT: string;
export declare const CLIENT_HEADER: string;
export declare const DEFAULT_MAX_RESPONSE_BYTES: number;
export declare const DEFAULT_MAX_ERROR_BYTES: number;

export interface CredentialsOptions {
  apiKey?: string;
  apiBase?: string;
}

export interface ResolvedCredentials {
  apiKey: string;
  apiBase: string;
}

export function resolveCredentials(options?: CredentialsOptions): ResolvedCredentials;
export function validateApiBase(apiBase: string, allowInsecureHttp?: boolean): URL;
export function newIdempotencyKey(prefix?: string): string;
export function sleep(ms: number): Promise<void>;

export interface CathedralHTTPClientOptions extends CredentialsOptions {
  unsealedOptOut?: boolean;
  allowInsecureHttp?: boolean;
  timeoutMs?: number;
  maxResponseBytes?: number;
  maxErrorBytes?: number;
  userAgent?: string;
  fetchImpl?: typeof fetch;
}

export interface RequestOptions {
  query?: Record<string, string | number | boolean | null | undefined>;
  jsonBody?: unknown;
  headers?: Record<string, string>;
  idempotencyKey?: string;
  timeoutMs?: number;
  maxResponseBytes?: number;
  maxErrorBytes?: number;
  retryOnTransient?: boolean;
  maxRetries?: number;
  isInput?: boolean;
  signal?: AbortSignal;
}

export class CathedralHTTPClient {
  readonly apiBase: string;
  readonly unsealedOptOut: boolean;
  readonly allowInsecureHttp: boolean;
  readonly timeoutMs: number;
  readonly maxResponseBytes: number;
  readonly maxErrorBytes: number;
  readonly userAgent: string;

  constructor(options?: CathedralHTTPClientOptions);
  toString(): string;
  toJSON(): { apiBase: string; unsealedOptOut: boolean };

  requestRaw(
    method: string,
    path: string,
    options?: RequestOptions,
  ): Promise<{ status: number; body: Uint8Array; headers: Headers }>;

  requestJson(
    method: string,
    path: string,
    options?: RequestOptions,
  ): Promise<{ data: Record<string, unknown>; headers: Headers; status: number }>;
}
