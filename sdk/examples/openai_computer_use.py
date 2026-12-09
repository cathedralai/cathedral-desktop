"""Short example: OpenAI computer-use drives a Cathedral sealed desktop."""

from openai import OpenAI
from cathedral_computer import Desktop, OpenAIComputerAdapter

with Desktop.create(size="sealed-4x8", keep_alive=True, max_spend_usd=0.25) as desktop:
    adapter, client = OpenAIComputerAdapter(desktop), OpenAI()
    resp = client.responses.create(model="computer-use-preview", tools=[adapter.tool_definition()], input="Open https://example.com and take a screenshot.", truncation="auto")
    for _ in range(8):
        calls = [item for item in resp.output if getattr(item, "type", None) == "computer_call"]
        if not calls:
            break
        outputs = [adapter.handle(c) for c in calls]
        resp = client.responses.create(model="computer-use-preview", previous_response_id=resp.id, tools=[adapter.tool_definition()], input=outputs, truncation="auto")
    desktop.screenshot().save("sealed-page-openai.jpg")
    print("Guest receipts:", desktop.receipts(include_remote=False).step_receipt_ids)
