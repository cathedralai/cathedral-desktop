"""10-line example: Claude drives a Cathedral confidential desktop to open a page and screenshot it."""

import anthropic
from cathedral_computer import AnthropicComputerAdapter, Desktop

with Desktop.create(size="sealed-4x8", max_spend_usd=0.25) as desktop:
    adapter, claude = AnthropicComputerAdapter(desktop), anthropic.Anthropic()
    messages = [{"role": "user", "content": "Open https://example.com in the browser and take a screenshot."}]
    for _ in range(8):
        reply = claude.messages.create(model="claude-opus-5-5", max_tokens=4096, tools=[adapter.tool_definition()], messages=messages)
        messages.append({"role": "assistant", "content": reply.content})
        tool_uses = [b for b in reply.content if b.type == "tool_use"]
        if not tool_uses:
            break
        messages.append({"role": "user", "content": adapter.handle_turn(tool_uses)})
    print("\n".join(b.text for b in reply.content if b.type == "text"))
