export class CathedralError extends Error {
  constructor(message: string);
}

export class DesktopAuthError extends CathedralError {}

export interface DesktopAPIErrorOptions {
  detail?: Record<string, unknown>;
  idempotencyKey?: string | null;
}

export class DesktopAPIError extends CathedralError {
  readonly statusCode: number;
  readonly code: string;
  readonly apiMessage: string;
  readonly detail: Record<string, unknown>;
  readonly idempotencyKey: string | null;

  constructor(
    statusCode: number,
    code: string,
    message: string,
    options?: DesktopAPIErrorOptions,
  );
}

export class DesktopSoldOutError extends DesktopAPIError {}

export class DesktopControlDisabledError extends DesktopAPIError {}

export class DesktopNotReadyError extends DesktopAPIError {}

export interface DesktopHumanInControlErrorOptions extends DesktopAPIErrorOptions {
  retryAfterMs?: number | null;
  owner?: string;
  reason?: string | null;
  leaseId?: string | null;
  expiresAt?: string | null;
}

export class DesktopHumanInControlError extends DesktopAPIError {
  readonly inputSent: false;
  readonly owner: string;
  readonly reason: string | null;
  readonly leaseId: string | null;
  readonly expiresAt: string | null;
  readonly retryAfterMs: number | null;

  constructor(
    statusCode: number,
    code: string,
    message: string,
    options?: DesktopHumanInControlErrorOptions,
  );
}

export interface DesktopInputUncertainErrorOptions extends DesktopAPIErrorOptions {
  actionsExecuted?: number;
}

export class DesktopInputUncertainError extends DesktopAPIError {
  readonly actionsExecuted: number;
  readonly inputSent: true;

  constructor(
    statusCode: number,
    code: string,
    message: string,
    options?: DesktopInputUncertainErrorOptions,
  );
}
