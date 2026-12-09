/**
 * Data models and honest trust notices for the Cathedral Computer Use SDK.
 */

import { mkdir, writeFile } from "node:fs/promises";
import { dirname } from "node:path";

export const TRUST_NOTICE_RECEIPTS =
  "Guest-signed receipts cover exec, file, and native desktop screenshot/input API calls only. " +
  "Manual actions in the VNC viewer are not receipted, and the viewer screen stream is not signed.";

export const TRUST_NOTICE_VIEWER_TUNNEL =
  "This viewer URL goes through a Cloudflare quick tunnel: Cloudflare sees the screen in plaintext, " +
  "anyone with the link has full control of the desktop, and manual VNC actions are not receipted.";

export const TRUST_NOTICE_VIEWER_PORT =
  "This private port-6080 viewer stream is relayed in plaintext by Cathedral's edge and broker " +
  "using your port token. Manual VNC actions are not receipted, and the stream is not signed.";

export const TRUST_NOTICE_TAKEOVER =
  "While a human holds takeover control, agent desktop input is refused with 409 desktop_human_in_control. " +
  "Manual actions performed by the human in the VNC viewer are not receipted.";

export class Screenshot {
  /**
   * @param {{
   *   data: Uint8Array,
   *   mediaType: string,
   *   format: "png" | "jpeg",
   *   width: number,
   *   height: number,
   *   desktopWidth?: number | null,
   *   desktopHeight?: number | null,
   *   scale?: number,
   *   backend: string,
   *   durationMs: number,
   *   receiptId?: string | null,
   *   receiptUrl?: string | null,
   * }} init
   */
  constructor(init) {
    this.data = init.data instanceof Uint8Array ? init.data : new Uint8Array(init.data);
    this.mediaType = init.mediaType;
    this.format = init.format;
    this.width = init.width;
    this.height = init.height;
    this.desktopWidth = init.desktopWidth ?? null;
    this.desktopHeight = init.desktopHeight ?? null;
    this.scale = init.scale ?? 100;
    this.backend = init.backend;
    this.durationMs = init.durationMs;
    this.receiptId = init.receiptId ?? null;
    this.receiptUrl = init.receiptUrl ?? null;
    Object.freeze(this);
  }

  /** @returns {string} */
  get base64() {
    return Buffer.from(this.data).toString("base64");
  }

  /** @returns {string} */
  get dataUrl() {
    return `data:${this.mediaType};base64,${this.base64}`;
  }

  /**
   * Save screenshot bytes to disk, creating parent directories if needed.
   * @param {string} filePath
   * @returns {Promise<string>}
   */
  async save(filePath) {
    await mkdir(dirname(filePath), { recursive: true });
    await writeFile(filePath, this.data);
    return filePath;
  }
}
