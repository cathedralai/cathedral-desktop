"""Run the Python examples in README.md against the local mock server.

Every fenced ``python`` block in the README is executed, so the documented
calls stay correct. No API key is needed and no real desktop is started.

- A block that calls ``Desktop.create`` runs as written.
- Any other block is a fragment: it runs with a ready ``desktop`` variable.
- The Claude loop runs with a scripted stand-in for the ``anthropic`` package.
"""

from __future__ import annotations

import re
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from cathedral_computer import Desktop
from test_desktop import MockCathedralState, start_mock_server

README = Path(__file__).resolve().parents[1] / "README.md"
_BLOCK_RE = re.compile(r"^```python\n(.*?)^```", re.DOTALL | re.MULTILINE)
_CREDENTIAL_VARS = ("CTCLI_API_KEY", "CTCLI_API_BASE", "CTCLI_CONFIG", "CATHEDRAL_KEY_FILE")


def readme_blocks() -> list[str]:
    return _BLOCK_RE.findall(README.read_text(encoding="utf-8"))


def _title(block: str) -> str:
    first = next((line.strip() for line in block.splitlines() if line.strip()), "")
    return re.sub(r"[^A-Za-z0-9]+", "-", first)[:48].strip("-")


BLOCKS = readme_blocks()


class _Block:
    def __init__(self, **fields: Any) -> None:
        self.__dict__.update(fields)


class _Reply:
    def __init__(self, content: list[_Block]) -> None:
        self.content = content
        self.stop_reason = "tool_use" if any(b.type == "tool_use" for b in content) else "end_turn"


class _ScriptedMessages:
    """Answers like Claude would: a screenshot, then two actions in one reply, then text."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    def create(self, **request: Any) -> _Reply:
        self.requests.append({**request, "messages": list(request["messages"])})
        turn = len(self.requests)
        if turn == 1:
            return _Reply([_Block(type="tool_use", id="toolu_1", name="screenshot", toolset_name="computer", input={})])
        if turn == 2:
            return _Reply(
                [
                    _Block(type="thinking", thinking="", signature="sig"),
                    _Block(
                        type="tool_use",
                        id="toolu_2",
                        name="left_click",
                        toolset_name="computer",
                        input={"coordinate": [320, 200]},
                    ),
                    _Block(type="tool_use", id="toolu_3", name="type", toolset_name="computer", input={"text": "hi"}),
                ]
            )
        return _Reply([_Block(type="text", text="The title is Example Domain.")])


@pytest.fixture()
def mock_api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    state = MockCathedralState(native_enabled=True, ports_enabled=True)
    server, base = start_mock_server(state)
    for name in _CREDENTIAL_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CATHEDRAL_API_KEY", "readme-test-key")
    monkeypatch.setenv("CATHEDRAL_API_BASE", base)
    monkeypatch.chdir(tmp_path)
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


def test_readme_has_python_examples():
    assert len(BLOCKS) >= 8


@pytest.mark.parametrize("block", BLOCKS, ids=[_title(b) for b in BLOCKS])
def test_readme_example_runs(block: str, mock_api, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    namespace: dict[str, Any] = {"__name__": "readme_example"}
    scripted: _ScriptedMessages | None = None

    if "import anthropic" in block:
        scripted = _ScriptedMessages()
        fake = types.ModuleType("anthropic")
        fake.Anthropic = lambda *args, **kwargs: types.SimpleNamespace(messages=scripted)  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "anthropic", fake)

    fragment = "Desktop.create(" not in block
    if fragment:
        namespace["desktop"] = Desktop.create()

    try:
        exec(compile(block, f"README.md::{_title(block)}", "exec"), namespace)
    finally:
        made = namespace.get("desktop")
        if isinstance(made, Desktop):
            made.delete(wait=False)

    if scripted is not None:
        _check_claude_loop(scripted, capsys.readouterr().out)


def _check_claude_loop(scripted: _ScriptedMessages, printed: str) -> None:
    assert len(scripted.requests) == 3
    first = scripted.requests[0]
    assert first["model"] == "claude-opus-5-5"
    assert "betas" not in first
    assert first["tools"] == [{"type": "computer_toolset_20260801", "configs": {"zoom": {"enabled": False}}}]

    # Each tool call of a reply gets exactly one result, in order, and each result names the toolset.
    second_turn_results = scripted.requests[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in second_turn_results] == ["toolu_1"]
    third_turn_results = scripted.requests[2]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in third_turn_results] == ["toolu_2", "toolu_3"]
    for result in second_turn_results + third_turn_results:
        assert result["type"] == "tool_result"
        assert result["toolset_name"] == "computer"
        assert not result.get("is_error")
    assert any(part["type"] == "image" for part in second_turn_results[0]["content"])

    # The reply blocks go back unchanged, including blocks that are not tool calls.
    assistant_turn = scripted.requests[2]["messages"][-2]
    assert assistant_turn["role"] == "assistant"
    assert [b.type for b in assistant_turn["content"]] == ["thinking", "tool_use", "tool_use"]

    assert "The title is Example Domain." in printed


def test_readme_names_no_missing_file():
    text = README.read_text(encoding="utf-8")
    for target in re.findall(r"\]\(((?!https?://|#)[^)]+)\)", text):
        assert (README.parent / target).exists(), target

