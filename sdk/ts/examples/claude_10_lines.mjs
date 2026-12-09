import Anthropic from "@anthropic-ai/sdk";
import { AnthropicComputerAdapter, Desktop } from "../src/index.mjs";

const desktop = await Desktop.create({ size: "sealed-4x8", maxSpendUsd: 0.25 });
try {
  const [adapter, claude] = [new AnthropicComputerAdapter(desktop), new Anthropic()];
  const messages = [{ role: "user", content: "Open https://example.com in the browser and take a screenshot." }];
  for (let step = 0; step < 8; step++) {
    const resp = await claude.beta.messages.create({ model: "claude-sonnet-4-5", max_tokens: 1024, tools: [adapter.toolDefinition()], messages, betas: ["computer-use-2025-01-24"] });
    messages.push({ role: "assistant", content: resp.content });
    const toolUses = resp.content.filter((b) => b.type === "tool_use");
    if (!toolUses.length) break;
    messages.push({ role: "user", content: await adapter.handleTurn(toolUses) });
  }
  await (await desktop.screenshot()).save("sealed-page.png");
  console.log("Guest receipts:", (await desktop.receipts({ includeRemote: false })).stepReceiptIds);
} finally {
  await desktop.delete();
}
