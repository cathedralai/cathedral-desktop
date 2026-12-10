import type { Desktop } from "./desktop.js";
import type { ImageFormat } from "./models.js";

export interface AnthropicAdapterOptions {
  toolVersion?: "computer_20250124" | "computer_20251124" | "computer_toolset_20260801" | string;
  displayWidth?: number;
  displayHeight?: number;
  screenshotFormat?: ImageFormat;
  screenshotQuality?: number;
  screenshotScale?: number;
  settleMs?: number;
}

export interface AnthropicToolUse {
  id: string;
  name?: string;
  input?: Record<string, unknown>;
}

export interface AnthropicToolResult {
  type: "tool_result";
  tool_use_id: string;
  is_error?: boolean;
  content: Array<
    | { type: "text"; text: string }
    | { type: "image"; source: { type: "base64"; media_type: string; data: string } }
  >;
}

export class AnthropicComputerAdapter {
  readonly desktop: Desktop;
  readonly toolVersion: string;
  readonly displayWidth: number;
  readonly displayHeight: number;

  constructor(desktop: Desktop, options?: AnthropicAdapterOptions);
  get displaySize(): [number, number];
  toolDefinition(): {
    type: string;
    name: "computer";
    display_width_px: number;
    display_height_px: number;
    display_number: number;
  };
  handle(toolUse: AnthropicToolUse, options?: { includeScreenshot?: boolean }): Promise<AnthropicToolResult>;
  handleTurn(toolUses: AnthropicToolUse[]): Promise<AnthropicToolResult[]>;
}

export interface OpenAISafetyCheck {
  id?: string;
  code?: string;
  message?: string;
  [key: string]: unknown;
}

export interface OpenAIAdapterOptions {
  displayWidth?: number;
  displayHeight?: number;
  environment?: string;
  screenshotFormat?: ImageFormat;
  screenshotQuality?: number;
  screenshotScale?: number;
  settleMs?: number;
  onSafetyCheck?: ((checks: OpenAISafetyCheck[]) => boolean | Promise<boolean>) | null;
}

export interface OpenAIComputerCall {
  call_id: string;
  action: Record<string, unknown>;
  pending_safety_checks?: OpenAISafetyCheck[];
}

export interface OpenAIComputerCallOutput {
  type: "computer_call_output";
  call_id: string;
  acknowledged_safety_checks: OpenAISafetyCheck[];
  output: {
    type: "input_image";
    image_url: string;
  };
}

export class OpenAIComputerAdapter {
  readonly desktop: Desktop;
  readonly displayWidth: number;
  readonly displayHeight: number;
  readonly environment: string;

  constructor(desktop: Desktop, options?: OpenAIAdapterOptions);
  get displaySize(): [number, number];
  toolDefinition(): {
    type: "computer_use_preview";
    display_width: number;
    display_height: number;
    environment: string;
  };
  handle(
    computerCall: OpenAIComputerCall,
    options?: { onSafetyCheck?: ((checks: OpenAISafetyCheck[]) => boolean | Promise<boolean>) | null },
  ): Promise<OpenAIComputerCallOutput>;
}
