import Anthropic from "@anthropic-ai/sdk";
import { AnthropicComputerAdapter, Desktop } from "../src/index.mjs";

const desktop = await Desktop.create({ size: "sealed-4x8", maxSpendUsd: 0.25 });
try {
  const [adapter, claude] = [new AnthropicComputerAdapter(desktop), new Anthropic()];
  const messages = [{ role: "user", content: "Open https://example.com in the browser and take a screenshot." }];
  let reply;
  for (let step = 0; step < 8; step++) {
    reply = await claude.messages.create({ model: "claude-opus-5-5", max_tokens: 4096, tools: [adapter.toolDefinition()], messages });
    messages.push({ role: "assistant", content: reply.content });
    const toolUses = reply.content.filter((b) => b.type === "tool_use");
    if (!toolUses.length) break;
    messages.push({ role: "user", content: await adapter.handleTurn(toolUses) });
  }
  console.log(reply.content.filter((b) => b.type === "text").map((b) => b.text).join("\n"));
} finally {
  await desktop.delete();
}
