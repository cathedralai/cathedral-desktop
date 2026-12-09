"""10-line example: Claude drives a Cathedral sealed desktop to open a page and screenshot it."""

import anthropic
from cathedral_computer import AnthropicComputerAdapter, Desktop

with Desktop.create(size="sealed-4x8", keep_alive=True, max_spend_usd=0.25) as desktop:
    adapter, claude = AnthropicComputerAdapter(desktop), anthropic.Anthropic()
    messages = [{"role": "user", "content": "Open https://example.com in the browser and take a screenshot."}]
    for _ in range(8):
        resp = claude.beta.messages.create(model="claude-sonnet-4-5", max_tokens=1024, tools=[adapter.tool_definition()], messages=messages, betas=["computer-use-2025-01-24"])
        messages.append({"role": "assistant", "content": resp.content})
        tool_uses = [b for b in resp.content if b.type == "tool_use"]
        if not tool_uses:
            break
        messages.append({"role": "user", "content": adapter.handle_turn(tool_uses)})
    desktop.screenshot().save("sealed-page.jpg")
    print("Guest receipts:", desktop.receipts(include_remote=False).step_receipt_ids)
