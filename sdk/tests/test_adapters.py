"""Tests for Anthropic & OpenAI drop-in adapters and examples."""

from __future__ import annotations

import ast
import dataclasses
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

def _member(tu_id: str, name: str, **inp: Any) -> dict[str, Any]:
    return {"type": "tool_use", "id": tu_id, "name": name, "toolset_name": "computer", "input": inp}


def test_toolset_is_the_default_and_its_definition_has_only_type_and_configs():
    adapter = AnthropicComputerAdapter(FakeDesktop())
    assert adapter.tool_version == "computer_toolset_20260801"
    assert adapter.tool_definition() == {
        "type": "computer_toolset_20260801",
        "configs": {"zoom": {"enabled": False}},
    }
    assert set(adapter.tool_definition()) == {"type", "configs"}


def test_member_block_runs_and_result_echoes_toolset_name():
    desk = FakeDesktop()
    adapter = AnthropicComputerAdapter(desk)
    res = adapter.handle(_member("tu1", "left_click", coordinate=[512, 742]))
    assert res["tool_use_id"] == "tu1"
    assert res["toolset_name"] == "computer"
    assert "is_error" not in res
    assert desk.calls[-1][1]["actions"] == [{"type": "click", "button": "left", "count": 1, "x": 512, "y": 742}]

    # SDK objects work too.
    obj = SimpleNamespace(id="tu2", name="screenshot", toolset_name="computer", input={})
    out = adapter.handle(obj)
    assert out["toolset_name"] == "computer"
    assert out["content"][0]["type"] == "image"


def test_click_modifiers_split_on_plus():
    desk = FakeDesktop()
    AnthropicComputerAdapter(desk).handle(_member("m1", "left_click", coordinate=[1, 2], text="ctrl+shift"))
    assert desk.calls[-1][1]["actions"][0]["modifiers"] == ["ctrl", "shift"]


def test_three_call_turn_returns_three_results_in_order_with_toolset_name():
    desk = FakeDesktop()
    adapter = AnthropicComputerAdapter(desk)
    results = adapter.handle_turn(
        [
            _member("a", "left_click", coordinate=[10, 10]),
            _member("b", "type", text="hi"),
            _member("c", "screenshot"),
        ]
    )
    assert [r["tool_use_id"] for r in results] == ["a", "b", "c"]
    assert all(r["toolset_name"] == "computer" for r in results)
    assert not any(r.get("is_error") for r in results)
    assert results[2]["content"][0]["type"] == "image"
    assert len([c for c in desk.calls if c[0] == "batch"]) == 1


def test_failure_marks_every_later_call_not_executed():
    class FailsSecondBatch(FakeDesktop):
        def batch(self, actions: list[dict[str, Any]], **kwargs: Any) -> ActionResult:
            if len([c for c in self.calls if c[0] == "batch"]) >= 1:
                self.calls.append(("batch", {"actions": actions, **kwargs}))
                raise DesktopAPIError(500, "boom", "desktop exploded")
            return super().batch(actions, **kwargs)

    adapter = AnthropicComputerAdapter(FailsSecondBatch())
    results = adapter.handle_turn(
        [
            _member("a", "left_click", coordinate=[10, 10]),
            _member("b", "cursor_position"),
            _member("c", "type", text="hi"),
        ]
    )
    assert [r["tool_use_id"] for r in results] == ["a", "b", "c"]
    assert all(r["toolset_name"] == "computer" for r in results)
    assert "is_error" not in results[0]
    assert results[1]["is_error"] is True
    assert results[2]["is_error"] is True
    assert results[2]["content"][0]["text"] == "Not executed: an earlier computer action in this turn failed."


def test_invalid_call_sends_nothing_and_still_answers_every_call():
    desk = FakeDesktop()
    results = AnthropicComputerAdapter(desk).handle_turn(
        [_member("a", "left_click", coordinate=[1, 1]), _member("b", "zoom", region=[0, 0, 5, 5]), _member("c", "type", text="x")]
    )
    assert desk.calls == []
    assert [r["tool_use_id"] for r in results] == ["a", "b", "c"]
    assert all(r["is_error"] and r["toolset_name"] == "computer" for r in results)
    assert "zoom is turned off" in results[1]["content"][0]["text"]
    assert results[2]["content"][0]["text"].startswith("Not executed")


def test_zoom_and_unknown_member_give_error_results_not_exceptions():
    adapter = AnthropicComputerAdapter(FakeDesktop())
    zoom = adapter.handle(_member("z", "zoom", region=[0, 0, 10, 10]))
    assert zoom["is_error"] is True and zoom["toolset_name"] == "computer"
    assert "zoom" in zoom["content"][0]["text"]
    odd = adapter.handle(_member("u", "teleport"))
    assert odd["is_error"] is True
    assert "teleport" in odd["content"][0]["text"]


def test_key_repeat_sends_the_key_that_many_times_and_rejects_bad_values():
    desk = FakeDesktop()
    adapter = AnthropicComputerAdapter(desk)
    res = adapter.handle(_member("k", "key", text="Down", repeat=3))
    assert "is_error" not in res
    assert desk.calls[-1][1]["actions"] == [{"type": "key", "key": "Down"}] * 3

    desk.calls.clear()
    for bad in (0, 101, "three", 2.5):
        out = adapter.handle(_member("k2", "key", text="Down", repeat=bad))
        assert out["is_error"] is True and out["toolset_name"] == "computer"
        assert "repeat" in out["content"][0]["text"]
    assert desk.calls == []

    # 100 repeats exceed one desktop batch (64), so they go in two calls.
    adapter.handle(_member("k3", "key", text="Tab", repeat=100))
    batches = [c[1] for c in desk.calls if c[0] == "batch"]
    assert [len(b["actions"]) for b in batches] == [64, 36]
    assert [b["include_screenshot"] for b in batches] == [False, True]


def test_cursor_position_answers_in_screenshot_pixels_at_scale_80():
    class CursorDesktop(FakeDesktop):
        def batch(self, actions: list[dict[str, Any]], **kwargs: Any) -> ActionResult:
            res = super().batch(actions, **kwargs)
            # The backend reports desktop pixels (1280 x 800 here), not screenshot pixels.
            return dataclasses.replace(res, cursor=(500, 300))

    desk = CursorDesktop()
    adapter = AnthropicComputerAdapter(desk, scale=80)
    assert adapter.display_size == (1024, 640)
    res = adapter.handle(_member("p", "cursor_position"))
    assert res["content"][0]["text"] == "X=400, Y=240"
    assert res["toolset_name"] == "computer"


def test_cut_wait_and_hold_say_what_was_really_done():
    desk = FakeDesktop()
    adapter = AnthropicComputerAdapter(desk)
    res = adapter.handle(_member("w", "wait", duration=60), include_screenshot=False)
    assert desk.calls[-1][1]["actions"] == [{"type": "wait", "duration_ms": 10000}]
    assert res["content"][0]["text"] == "Waited 10 s (the limit for one call); 60 s was asked."

    held = adapter.handle(_member("h", "hold_key", text="shift", duration=20), include_screenshot=False)
    assert desk.calls[-1][1]["actions"][0]["duration_ms"] == 5000
    assert held["content"][0]["text"] == "Held shift for 5 s (the limit for one call); 20 s was asked."

    full = adapter.handle(_member("w2", "wait", duration=2), include_screenshot=False)
    assert full["content"][0]["text"] == "OK"


def test_old_versions_keep_their_shape_and_results_have_no_toolset_name():
    desk = FakeDesktop()
    for version in ("computer_20250124", "computer_20251124"):
        adapter = AnthropicComputerAdapter(desk, tool_version=version)
        assert adapter.tool_definition()["name"] == "computer"
        tu = {"type": "tool_use", "id": "old1", "name": "computer", "input": {"action": "left_click", "coordinate": [5, 6]}}
        res = adapter.handle(tu)
        assert "toolset_name" not in res and "is_error" not in res
        turn = adapter.handle_turn([tu, {**tu, "id": "old2", "input": {"action": "screenshot"}}])
        assert [r["tool_use_id"] for r in turn] == ["old1", "old2"]
        assert all("toolset_name" not in r for r in turn)
        bad = adapter.handle({**tu, "input": {"action": "bogus"}})
        assert bad["is_error"] is True and "toolset_name" not in bad


class FailsOnBatchN(FakeDesktop):
    """A desktop whose Nth batch call raises. Earlier batches succeed."""

    def __init__(self, n: int) -> None:
        super().__init__()
        self.n = n
        self.batches = 0

    def batch(self, actions: list[dict[str, Any]], **kwargs: Any) -> ActionResult:
        self.batches += 1
        if self.batches == self.n:
            self.calls.append(("batch", {"actions": actions, **kwargs}))
            raise DesktopAPIError(500, "boom", "desktop exploded")
        return super().batch(actions, **kwargs)


def test_later_batch_failure_keeps_calls_that_already_ran():
    desk = FailsOnBatchN(2)
    results = AnthropicComputerAdapter(desk).handle_turn(
        [_member("a", "key", text="Down", repeat=64), _member("b", "type", text="hi")]
    )
    assert [r["tool_use_id"] for r in results] == ["a", "b"]
    assert all(r["toolset_name"] == "computer" for r in results)
    assert "is_error" not in results[0]
    assert results[0]["content"][0]["text"] == "OK"
    assert results[1]["is_error"] is True
    assert "sent before the failure" not in results[1]["content"][0]["text"]
    assert [len(c[1]["actions"]) for c in desk.calls] == [64, 1]


def test_later_batch_failure_marks_shared_batch_error_and_screenshot_not_executed():
    desk = FailsOnBatchN(2)
    results = AnthropicComputerAdapter(desk).handle_turn(
        [
            _member("a", "key", text="Down", repeat=64),
            _member("b", "type", text="hi"),
            _member("c", "left_click", coordinate=[5, 5]),
            _member("d", "screenshot"),
        ]
    )
    assert [r["tool_use_id"] for r in results] == ["a", "b", "c", "d"]
    assert all(r["toolset_name"] == "computer" for r in results)
    assert "is_error" not in results[0]
    assert results[1]["is_error"] and results[2]["is_error"]
    assert "Not executed" not in results[1]["content"][0]["text"]
    assert "Not executed" not in results[2]["content"][0]["text"]
    assert results[3]["is_error"] is True
    assert results[3]["content"][0]["text"] == "Not executed: an earlier computer action in this turn failed."
    assert [len(c[1]["actions"]) for c in desk.calls if c[0] == "batch"] == [64, 2]
    assert not any(c[0] == "screenshot" for c in desk.calls)


def test_split_key_repeat_failing_in_second_batch_says_how_far_it_got():
    desk = FailsOnBatchN(2)
    adapter = AnthropicComputerAdapter(desk)
    turn = adapter.handle_turn([_member("a", "key", text="Down", repeat=100), _member("b", "screenshot")])
    assert turn[0]["is_error"] is True
    assert "64 of 100 key presses were sent before the failure." in turn[0]["content"][0]["text"]
    assert turn[1]["content"][0]["text"].startswith("Not executed")

    single = AnthropicComputerAdapter(FailsOnBatchN(2)).handle(_member("a", "key", text="Down", repeat=100))
    assert single["is_error"] is True and single["toolset_name"] == "computer"
    assert single["content"][0]["text"].endswith("64 of 100 key presses were sent before the failure.")

    uncertain = AnthropicComputerAdapter(FailsOnBatchN(2))
    uncertain.desktop.batch = lambda actions, **kw: (_ for _ in ()).throw(TimeoutError("late"))  # type: ignore[method-assign]
    only_first = uncertain.handle_turn([_member("a", "key", text="Down", repeat=100), _member("b", "type", text="x")])
    assert "outcome uncertain" in only_first[0]["content"][0]["text"]
    assert "sent before the failure" not in only_first[0]["content"][0]["text"]


def test_first_batch_failure_marks_later_call_not_executed():
    desk = FailsOnBatchN(1)
    results = AnthropicComputerAdapter(desk).handle_turn(
        [_member("a", "key", text="Down", repeat=100), _member("b", "type", text="hi")]
    )
    assert results[0]["is_error"] is True
    assert "sent before the failure" not in results[0]["content"][0]["text"]
    assert results[1]["is_error"] is True
    assert results[1]["content"][0]["text"] == "Not executed: an earlier computer action in this turn failed."
    assert len(desk.calls) == 1


def test_normal_turns_still_go_out_as_one_batch_in_every_version():
    for version in ("computer_toolset_20260801", "computer_20250124", "computer_20251124"):
        desk = FakeDesktop()
        adapter = AnthropicComputerAdapter(desk, tool_version=version)
        if version == "computer_toolset_20260801":
            turn = [_member("a", "left_click", coordinate=[1, 1]), _member("b", "key", text="Tab", repeat=3), _member("c", "type", text="x")]
        else:
            turn = [
                {"id": "a", "name": "computer", "input": {"action": "left_click", "coordinate": [1, 1]}},
                {"id": "b", "name": "computer", "input": {"action": "key", "text": "Tab"}},
                {"id": "c", "name": "computer", "input": {"action": "type", "text": "x"}},
            ]
        results = adapter.handle_turn(turn)
        assert len(desk.calls) == 1
        assert desk.calls[0][1]["include_screenshot"] is True
        assert [r["tool_use_id"] for r in results] == ["a", "b", "c"]
        assert ("toolset_name" in results[0]) == (version == "computer_toolset_20260801")


def test_old_version_batch_failure_has_same_grouping_and_no_toolset_name():
    desk = FailsOnBatchN(2)
    adapter = AnthropicComputerAdapter(desk, tool_version="computer_20250124")
    results = adapter.handle_turn(
        [
            {"id": "a", "name": "computer", "input": {"action": "key", "text": "Down"}},
            {"id": "b", "name": "computer", "input": {"action": "cursor_position"}},
            {"id": "c", "name": "computer", "input": {"action": "type", "text": "x"}},
        ]
    )
    assert [r["tool_use_id"] for r in results] == ["a", "b", "c"]
    assert all("toolset_name" not in r for r in results)
    assert "is_error" not in results[0]
    assert results[1]["is_error"] is True
    assert results[2]["content"][0]["text"].startswith("Not executed")


def test_examples_are_valid_python_and_concise():
    examples_dir = Path(__file__).resolve().parents[1] / "examples"
    claude_src = (examples_dir / "claude_10_lines.py").read_text(encoding="utf-8")
    ast.parse(claude_src)
    code_lines = [ln for ln in claude_src.splitlines() if ln.strip() and not ln.strip().startswith(("#", '"""'))]
    assert len(code_lines) <= 15

    openai_src = (examples_dir / "openai_computer_use.py").read_text(encoding="utf-8")
    ast.parse(openai_src)
