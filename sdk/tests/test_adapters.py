"""Tests for Anthropic & OpenAI drop-in adapters and examples."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cathedral_computer import AnthropicComputerAdapter, OpenAIComputerAdapter
from cathedral_computer.errors import DesktopAPIError, DesktopInputUncertainError
from cathedral_computer.models import ActionResult, Screenshot


class FakeDesktop:
    def __init__(self) -> None:
        self.id = "sb-fake"
        self.desktop_width = 1280
        self.desktop_height = 800
        self.last_screenshot_size = (1024, 640)
        self.calls: list[tuple[str, Any]] = []

    def _shot(self) -> Screenshot:
        return Screenshot(
            data=b"\x89PNG\r\n\x1a\nfake",
            media_type="image/jpeg",
            format="jpeg",
            width=1024,
            height=640,
            desktop_width=1280,
            desktop_height=800,
            scale=80,
            backend="native:x11",
            duration_ms=30,
            receipt_id="rcpt-shot",
        )

    def screenshot(self, **kwargs: Any) -> Screenshot:
        self.calls.append(("screenshot", kwargs))
        return self._shot()

    def batch(self, actions: list[dict[str, Any]], **kwargs: Any) -> ActionResult:
        self.calls.append(("batch", {"actions": actions, **kwargs}))
        return ActionResult(
            ok=True,
            backend="native:x11",
            actions_executed=len(actions),
            duration_ms=40,
            desktop_width=1280,
            desktop_height=800,
            cursor=(512, 320),
            screenshot=self._shot() if kwargs.get("include_screenshot") else None,
            receipt_id="rcpt-batch",
        )


def test_anthropic_computer_20250124_and_turn_fusion():
    desk = FakeDesktop()
    adapter = AnthropicComputerAdapter(desk, tool_version="computer_20250124")
    tdef = adapter.tool_definition()
    assert tdef["type"] == "computer_20250124"
    assert (tdef["display_width_px"], tdef["display_height_px"]) == (1024, 640)

    # Multi-action turn (click + type + wait + screenshot) fuses into 1 batch call!
    turn = [
        SimpleNamespace(id="tu1", name="computer", input={"action": "left_click", "coordinate": [500, 60]}),
        SimpleNamespace(id="tu2", name="computer", input={"action": "type", "text": "https://example.com"}),
        SimpleNamespace(id="tu3", name="computer", input={"action": "wait", "duration": 0.5}),
        SimpleNamespace(id="tu4", name="computer", input={"action": "screenshot"}),
    ]
    results = adapter.handle_turn(turn)
    assert len(results) == 4
    assert len(desk.calls) == 1
    assert desk.calls[0][0] == "batch"
    sent_actions = desk.calls[0][1]["actions"]
    assert [a["type"] for a in sent_actions] == ["click", "type", "wait"]
    assert desk.calls[0][1]["include_screenshot"] is True
    assert results[3]["content"][0]["type"] == "image"


def test_anthropic_20260801_toolset_names():
    desk = FakeDesktop()
    adapter = AnthropicComputerAdapter(desk, tool_version="computer_toolset_20260801")
    assert adapter.tool_definition()["type"] == "computer_toolset_20260801"
    tu = SimpleNamespace(id="tu1", name="scroll", input={"coordinate": [400, 300], "scroll_direction": "down", "scroll_amount": 5})
    res = adapter.handle(tu)
    assert res["tool_use_id"] == "tu1"
    assert desk.calls[-1][1]["actions"][0] == {"type": "scroll", "direction": "down", "amount": 5, "x": 400, "y": 300}


def test_openai_adapter_actions_and_safety_checks():
    desk = FakeDesktop()
    adapter = OpenAIComputerAdapter(desk)
    assert adapter.tool_definition()["type"] == "computer_use_preview"

    call_click = SimpleNamespace(
        call_id="c1",
        action=SimpleNamespace(type="click", x=200, y=150, button="wheel"),
        pending_safety_checks=[],
    )
    out = adapter.handle(call_click)
    assert out["type"] == "computer_call_output"
    assert out["output"]["image_url"].startswith("data:image/jpeg;base64,")
    assert desk.calls[-1][1]["actions"][0]["button"] == "middle"

    call_drag = SimpleNamespace(
        call_id="c2",
        action={"type": "drag", "path": [{"x": 10, "y": 20}, {"x": 80, "y": 90}]},
        pending_safety_checks=[{"id": "sc1", "code": "malicious_instructions"}],
    )
    with pytest.raises(PermissionError):
        adapter.handle(call_drag)

    out2 = adapter.handle(call_drag, on_safety_checks=lambda checks: checks)
    assert out2["acknowledged_safety_checks"] == [{"id": "sc1", "code": "malicious_instructions"}]
    assert desk.calls[-1][1]["actions"][0]["path"] == [[10, 20], [80, 90]]


def test_anthropic_handle_turn_returns_is_error_tool_results_on_batch_failure():
    class FailingDesktop(FakeDesktop):
        def batch(self, actions: list[dict[str, Any]], **kwargs: Any) -> ActionResult:
            raise DesktopInputUncertainError(502, "desktop_input_failed", "xdotool died", actions_executed=1)

    adapter = AnthropicComputerAdapter(FailingDesktop())
    turn = [
        SimpleNamespace(id="tu1", name="computer", input={"action": "left_click", "coordinate": [100, 100]}),
        SimpleNamespace(id="tu2", name="computer", input={"action": "type", "text": "hello"}),
    ]
    results = adapter.handle_turn(turn)
    assert len(results) == 2
    assert [r["tool_use_id"] for r in results] == ["tu1", "tu2"]
    assert all(r.get("is_error") is True for r in results)
    assert "uncertain" in results[0]["content"][0]["text"].lower()

    class FailingShotDesktop(FakeDesktop):
        def screenshot(self, **kwargs: Any) -> Screenshot:
            raise DesktopAPIError(503, "unavailable", "busy")

    adapter2 = AnthropicComputerAdapter(FailingShotDesktop())
    turn2 = [
        SimpleNamespace(id="s1", name="computer", input={"action": "screenshot"}),
        SimpleNamespace(id="s2", name="computer", input={"action": "screenshot"}),
    ]
    results2 = adapter2.handle_turn(turn2)
    assert len(results2) == 2
    assert all(r.get("is_error") is True for r in results2)



def test_anthropic_handle_turn_never_raises_on_bad_action_or_timeout():
    # A malformed or unsupported action in a batched turn, and a client timeout after the
    # POST, must come back as is_error tool_results, never as an exception.
    adapter = AnthropicComputerAdapter(FakeDesktop())
    bad_turn = [
        SimpleNamespace(id="b1", name="computer", input={"action": "mouse_move"}),
        SimpleNamespace(id="b2", name="computer", input={"action": "zoom", "region": [0, 0, 10, 10]}),
    ]
    results = adapter.handle_turn(bad_turn)
    assert [r["tool_use_id"] for r in results] == ["b1", "b2"]
    assert all(r.get("is_error") is True for r in results)

    class HangingDesktop(FakeDesktop):
        def batch(self, actions: list[dict[str, Any]], **kwargs: Any) -> ActionResult:
            raise TimeoutError("timed out")

    adapter2 = AnthropicComputerAdapter(HangingDesktop())
    turn = [
        SimpleNamespace(id="t1", name="computer", input={"action": "left_click", "coordinate": [10, 10]}),
        SimpleNamespace(id="t2", name="computer", input={"action": "type", "text": "hi"}),
    ]
    results2 = adapter2.handle_turn(turn)
    assert [r["tool_use_id"] for r in results2] == ["t1", "t2"]
    assert all(r.get("is_error") is True for r in results2)
    assert "uncertain" in results2[0]["content"][0]["text"].lower()

def test_examples_are_valid_python_and_concise():
    examples_dir = Path(__file__).resolve().parents[1] / "examples"
    claude_src = (examples_dir / "claude_10_lines.py").read_text(encoding="utf-8")
    ast.parse(claude_src)
    code_lines = [ln for ln in claude_src.splitlines() if ln.strip() and not ln.strip().startswith(("#", '"""'))]
    assert len(code_lines) <= 15

    openai_src = (examples_dir / "openai_computer_use.py").read_text(encoding="utf-8")
    ast.parse(openai_src)
