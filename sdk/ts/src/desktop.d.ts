import type { CathedralHTTPClient } from "./client.js";
import type { DesktopHumanInControlError } from "./errors.js";
import type {
  ActionResult,
  ControlStatus,
  DesktopAction,
  DisplayMode,
  ExecResult,
  ImageFormat,
  ReceiptReport,
  Screenshot,
  TransportMode,
  ViewerLink,
} from "./models.js";

export declare const X11_EXEC_FALLBACK_HELPER: string;

export interface DesktopBaseOptions {
  transport?: TransportMode;
  waitOnTakeover?: boolean;
  takeoverPollMs?: number;
  takeoverTimeoutMs?: number;
  onHumanInControl?: ((err: DesktopHumanInControlError) => void | Promise<void>) | null;
  apiKey?: string;
  apiBase?: string;
  unsealedOptOut?: boolean;
  client?: CathedralHTTPClient;
}

export interface DesktopCreateOptions extends DesktopBaseOptions {
  size?: string;
  keepAlive?: boolean;
  maxSpendUsd?: number | string;
  network?: "internet" | "deny_all" | "allowlist";
  egressAllowlist?: string[];
  lifetimeSeconds?: number;
  template?: string | null;
  image?: string | null;
  labels?: Record<string, string>;
  wait?: boolean;
  waitTimeoutMs?: number;
  waitPollMs?: number;
  idempotencyKey?: string;
}

export interface ScreenshotOptions {
  format?: ImageFormat;
  quality?: number;
  scale?: number;
  region?: { x: number; y: number; w: number; h: number } | null;
  display?: DisplayMode;
  timeoutSeconds?: number;
  waitOnTakeover?: boolean;
  takeoverTimeoutMs?: number;
  signal?: AbortSignal;
}

export interface BatchOptions {
  coordinateSpace?: [number, number] | { width: number; height: number } | null;
  includeScreenshot?: boolean;
  screenshotFormat?: ImageFormat;
  screenshotQuality?: number;
  screenshotScale?: number;
  settleMs?: number;
  display?: DisplayMode;
  timeoutSeconds?: number;
  waitOnTakeover?: boolean;
  takeoverTimeoutMs?: number;
  signal?: AbortSignal;
}

export interface ClickOptions extends BatchOptions {
  button?: "left" | "right" | "middle";
}

export interface DragOptions extends BatchOptions {
  startX?: number;
  startY?: number;
  x?: number;
  y?: number;
  endX?: number;
  endY?: number;
  path?: Array<[number, number] | { x: number; y: number }>;
  button?: "left" | "right" | "middle";
}

export interface ScrollOptions extends BatchOptions {
  x?: number;
  y?: number;
  direction?: "up" | "down" | "left" | "right";
  amount?: number;
  deltaX?: number;
  deltaY?: number;
}

export interface RunOptions {
  timeoutSeconds?: number;
  cwd?: string;
  env?: Record<string, string>;
  stdin?: string;
}

export interface TakeoverWaitOptions {
  timeoutMs?: number;
  pollIntervalMs?: number;
  maxTakeoverWaits?: number;
  onHumanInControl?: ((err: DesktopHumanInControlError) => void | Promise<void>) | null;
  signal?: AbortSignal;
}

export interface DeleteResult {
  sandboxId: string;
  deleted: true;
  cleanupConfirmed: boolean;
  latencyMs: number;
}

export class Desktop {
  readonly id: string;
  readonly transport: TransportMode;
  waitOnTakeover: boolean;
  takeoverPollMs: number;
  takeoverTimeoutMs: number;
  onHumanInControl: ((err: DesktopHumanInControlError) => void | Promise<void>) | null;

  get activeTransport(): TransportMode;

  static connect(sandboxId: string, options?: DesktopBaseOptions): Desktop;
  static create(options?: DesktopCreateOptions): Promise<Desktop>;

  withTakeoverWait<T>(fn: () => Promise<T>, options?: TakeoverWaitOptions): Promise<T>;
  waitForAgentControl(options?: {
    timeoutMs?: number;
    pollIntervalMs?: number;
    onPoll?: (status: ControlStatus) => void | Promise<void>;
    signal?: AbortSignal;
  }): Promise<ControlStatus>;

  takeover(options?: { ttlSeconds?: number; force?: boolean; leaseId?: string; viewerGrantId?: string }): Promise<ControlStatus>;
  handback(options?: { leaseId?: string }): Promise<ControlStatus>;
  controlStatus(): Promise<ControlStatus>;

  screenshot(options?: ScreenshotOptions): Promise<Screenshot>;
  batch(actions: DesktopAction[], options?: BatchOptions): Promise<ActionResult>;
  move(x: number, y: number, options?: BatchOptions): Promise<ActionResult>;
  click(x?: number, y?: number, options?: ClickOptions): Promise<ActionResult>;
  doubleClick(x?: number, y?: number, options?: ClickOptions): Promise<ActionResult>;
  tripleClick(x?: number, y?: number, options?: ClickOptions): Promise<ActionResult>;
  rightClick(x?: number, y?: number, options?: BatchOptions): Promise<ActionResult>;
  middleClick(x?: number, y?: number, options?: BatchOptions): Promise<ActionResult>;
  mouseDown(options?: { x?: number; y?: number; button?: "left" | "right" | "middle" } & BatchOptions): Promise<ActionResult>;
  mouseUp(options?: { x?: number; y?: number; button?: "left" | "right" | "middle" } & BatchOptions): Promise<ActionResult>;
  drag(options: DragOptions): Promise<ActionResult>;
  type(text: string, options?: BatchOptions & { delayMs?: number }): Promise<ActionResult>;
  key(keyOrKeys: string | string[], options?: BatchOptions): Promise<ActionResult>;
  holdKey(key: string, durationMs: number, options?: BatchOptions): Promise<ActionResult>;
  scroll(options?: ScrollOptions): Promise<ActionResult>;
  wait(durationMs?: number, options?: BatchOptions): Promise<ActionResult>;

  run(command: string | string[], options?: RunOptions): Promise<ExecResult>;
  receipts(options?: { includeRemote?: boolean; verify?: boolean; includeEvidence?: boolean }): Promise<ReceiptReport>;
  viewerUrl(options?: { ttlSeconds?: number; preferPrivatePort?: boolean }): Promise<ViewerLink>;
  delete(options?: { wait?: boolean; timeoutMs?: number; pollIntervalMs?: number; idempotencyKey?: string }): Promise<DeleteResult>;

  [Symbol.asyncDispose](): Promise<void>;
}
