export declare const TRUST_NOTICE_RECEIPTS: string;
export declare const TRUST_NOTICE_VIEWER_TUNNEL: string;
export declare const TRUST_NOTICE_VIEWER_PORT: string;
export declare const TRUST_NOTICE_TAKEOVER: string;

export type ImageFormat = "png" | "jpeg";
export type TransportMode = "auto" | "native" | "exec";
export type DisplayMode = "auto" | "x11" | "sway";
export type ControlOwner = "agent" | "human";

export interface ScreenshotInit {
  data: Uint8Array;
  mediaType: string;
  format: ImageFormat;
  width: number;
  height: number;
  desktopWidth?: number | null;
  desktopHeight?: number | null;
  scale?: number;
  backend: string;
  durationMs: number;
  receiptId?: string | null;
  receiptUrl?: string | null;
}

export class Screenshot {
  readonly data: Uint8Array;
  readonly mediaType: string;
  readonly format: ImageFormat;
  readonly width: number;
  readonly height: number;
  readonly desktopWidth: number | null;
  readonly desktopHeight: number | null;
  readonly scale: number;
  readonly backend: string;
  readonly durationMs: number;
  readonly receiptId: string | null;
  readonly receiptUrl: string | null;

  constructor(init: ScreenshotInit);
  get base64(): string;
  get dataUrl(): string;
  save(filePath: string): Promise<string>;
}

export interface ActionResult {
  ok: boolean;
  backend: string;
  actionsExecuted: number;
  durationMs: number;
  desktopWidth: number | null;
  desktopHeight: number | null;
  cursor: [number, number] | null;
  screenshot: Screenshot | null;
  receiptId: string | null;
  receiptUrl: string | null;
}

export interface ExecResult {
  exitCode: number;
  stdout: string;
  stderr: string;
  durationMs: number;
  receiptId: string | null;
  receiptUrl: string | null;
  timedOut: boolean;
}

export interface StepReceipt {
  step: number;
  kind: "create" | "screenshot" | "input" | "exec" | "takeover" | "handback" | "delete";
  transport: string;
  receiptId: string | null;
  receiptUrl: string | null;
  latencyMs: number;
  summary: string;
}

export interface ReceiptReport {
  sandboxId: string;
  steps: StepReceipt[];
  stepReceiptIds: string[];
  remoteReceipts: Record<string, unknown> | null;
  verification: Record<string, unknown> | null;
  evidence: Record<string, unknown> | null;
  trustNotice: string;
}

export interface ViewerLink {
  url: string;
  mode: "port_6080" | "cloudflare_quick_tunnel";
  portToken?: string | null;
  linkId?: string | null;
  expiresAt?: string | null;
  trustWarning: string;
}

export interface ControlStatus {
  sandboxId: string;
  controller: ControlOwner;
  owner: ControlOwner;
  humanInControl: boolean;
  holder: string | null;
  leaseId: string | null;
  startedAt: string | null;
  renewedAt: string | null;
  expiresAt: string | null;
  leaseExpiresAt: string | null;
  remainingSeconds: number;
  expiredAutoHandback: boolean;
  action: "started" | "renewed" | null;
  reason: string | null;
  viewerUrl: string | null;
  trustNotice: string;
  raw: Record<string, unknown>;
}

export type DesktopAction =
  | { type: "move"; x: number; y: number }
  | { type: "click"; x?: number; y?: number; button?: "left" | "right" | "middle" }
  | { type: "double_click"; x?: number; y?: number; button?: "left" | "right" | "middle" }
  | { type: "triple_click"; x?: number; y?: number; button?: "left" | "right" | "middle" }
  | { type: "mouse_down"; x?: number; y?: number; button?: "left" | "right" | "middle" }
  | { type: "mouse_up"; x?: number; y?: number; button?: "left" | "right" | "middle" }
  | {
      type: "drag";
      start_x?: number;
      start_y?: number;
      end_x?: number;
      end_y?: number;
      path?: Array<{ x: number; y: number }>;
      button?: "left" | "right" | "middle";
      steps?: number;
    }
  | {
      type: "scroll";
      x?: number;
      y?: number;
      direction?: "up" | "down" | "left" | "right";
      amount?: number;
      delta_x?: number;
      delta_y?: number;
    }
  | { type: "type"; text: string; delay_ms?: number }
  | { type: "key"; key?: string; keys?: string[] }
  | { type: "hold_key"; key: string; duration_ms: number }
  | { type: "wait"; duration_ms: number };
