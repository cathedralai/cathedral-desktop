"""Drop-in Anthropic and OpenAI Computer Use adapters for cathedral-computer.

Designed so a complete Claude or OpenAI computer-use loop takes ~10 lines of code,
with automatic coordinate rescaling, wait+screenshot batch fusion, and per-step guest receipts.
"""

from __future__ import annotations

import math
from typing import Any, Callable, Literal

from .desktop import Desktop
from .errors import CathedralError, DesktopInputUncertainError
from .models import Screenshot

AnthropicToolVersion = Literal[
    "computer_20250124",
    "computer_20251124",
    "computer_toolset_20260801",
]

_ANTHROPIC_CLICK_ACTIONS = {
    "left_click": ("click", "left", 1),
    "right_click": ("click", "right", 1),
    "middle_click": ("click", "middle", 1),
    "double_click": ("double_click", "left", 2),
    "triple_click": ("triple_click", "left", 3),
}


def _get_attr_or_key(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _anthropic_image_block(shot: Screenshot) -> dict[str, Any]:
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": shot.media_type,
            "data": shot.base64,
        },
    }


class AnthropicComputerAdapter:
    """Drop-in adapter for Anthropic's computer tool (`computer_20250124` / `20251124` / `20260801`)."""

    def __init__(
        self,
        desktop: Desktop,
        *,
        format: Literal["jpeg", "png"] = "jpeg",
        quality: int = 75,
        scale: int = 80,
        settle_ms: int = 200,
        tool_version: AnthropicToolVersion = "computer_20250124",
    ) -> None:
        self.desktop = desktop
        self.format = format
        self.quality = quality
        self.scale = scale
        self.settle_ms = settle_ms
        self.tool_version = tool_version

    @property
    def display_size(self) -> tuple[int, int]:
        if self.desktop.last_screenshot_size:
            return self.desktop.last_screenshot_size
        w = int(math.floor(self.desktop.desktop_width * self.scale / 100.0 + 0.5))
        h = int(math.floor(self.desktop.desktop_height * self.scale / 100.0 + 0.5))
        return w, h

    def tool_definition(self) -> dict[str, Any]:
        """Return the Anthropic `tools` entry for this desktop."""
        if self.tool_version == "computer_toolset_20260801":
            return {"type": "computer_toolset_20260801", "configs": {"zoom": {"enabled": False}}}
        w, h = self.display_size
        return {
            "type": self.tool_version,
            "name": "computer",
            "display_width_px": w,
            "display_height_px": h,
            "display_number": 1,
        }

    def _to_desktop_action(self, action_name: str, inp: dict[str, Any]) -> dict[str, Any] | None:
        coord = inp.get("coordinate")
        mods = [inp["text"]] if action_name in _ANTHROPIC_CLICK_ACTIONS and inp.get("text") else None

        if action_name == "screenshot":
            return None
        if action_name in _ANTHROPIC_CLICK_ACTIONS:
            atype, button, count = _ANTHROPIC_CLICK_ACTIONS[action_name]
            act: dict[str, Any] = {"type": atype, "button": button}
            if atype == "click":
                act["count"] = count
            if coord:
                act["x"], act["y"] = int(coord[0]), int(coord[1])
            if mods:
                act["modifiers"] = mods
            return act
        if action_name == "mouse_move":
            return {"type": "move", "x": int(coord[0]), "y": int(coord[1])}
        if action_name == "left_mouse_down":
            act = {"type": "mouse_down", "button": "left"}
            if coord:
                act["x"], act["y"] = int(coord[0]), int(coord[1])
            return act
        if action_name == "left_mouse_up":
            act = {"type": "mouse_up", "button": "left"}
            if coord:
                act["x"], act["y"] = int(coord[0]), int(coord[1])
            return act
        if action_name == "left_click_drag":
            start = inp.get("start_coordinate")
            act = {"type": "drag", "x": int(coord[0]), "y": int(coord[1]), "button": "left"}
            if start:
                act["start_x"], act["start_y"] = int(start[0]), int(start[1])
            return act
        if action_name == "scroll":
            act = {
                "type": "scroll",
                "direction": str(inp.get("scroll_direction") or "down"),
                "amount": int(inp.get("scroll_amount") or 3),
            }
            if coord:
                act["x"], act["y"] = int(coord[0]), int(coord[1])
            return act
        if action_name == "type":
            return {"type": "type", "text": str(inp["text"])}
        if action_name == "key":
            return {"type": "key", "key": str(inp["text"])}
        if action_name == "hold_key":
            ms = int(round(float(inp.get("duration", 0.5)) * 1000))
            return {"type": "hold_key", "key": str(inp["text"]), "duration_ms": max(10, min(ms, 5000))}
        if action_name == "wait":
            ms = int(round(float(inp.get("duration", 1.0)) * 1000))
            return {"type": "wait", "duration_ms": max(10, min(ms, 10000))}
        raise ValueError(f"Unsupported Anthropic computer action: {action_name}")

    def _extract_action(self, tool_use: Any) -> tuple[str, str, dict[str, Any]]:
        tu_id = str(_get_attr_or_key(tool_use, "id"))
        tu_name = str(_get_attr_or_key(tool_use, "name"))
        inp = dict(_get_attr_or_key(tool_use, "input") or {})
        if tu_name == "computer":
            action_name = str(inp.get("action") or "")
        else:
            action_name = tu_name
        return tu_id, action_name, inp

    def handle(self, tool_use: Any, *, include_screenshot: bool = True) -> dict[str, Any]:
        """Execute one Anthropic computer tool_use block and return a tool_result dict."""
        tu_id, action_name, inp = self._extract_action(tool_use)
        try:
            if action_name == "screenshot":
                shot = self.desktop.screenshot(
                    format=self.format, quality=self.quality, scale=self.scale
                )
                return {
                    "type": "tool_result",
                    "tool_use_id": tu_id,
                    "content": [_anthropic_image_block(shot)],
                }
            if action_name == "cursor_position":
                res = self.desktop.batch([{"type": "wait", "duration_ms": 10}])
                text = (
                    f"X={res.cursor[0]}, Y={res.cursor[1]}"
                    if res.cursor
                    else "cursor position not reported by backend"
                )
                return {"type": "tool_result", "tool_use_id": tu_id, "content": [{"type": "text", "text": text}]}

            act = self._to_desktop_action(action_name, inp)
            assert act is not None
            res = self.desktop.batch(
                [act],
                coordinate_space=self.display_size,
                include_screenshot=include_screenshot,
                settle_ms=self.settle_ms,
                screenshot_format=self.format,
                screenshot_quality=self.quality,
                screenshot_scale=self.scale,
            )
            content: list[dict[str, Any]] = []
            if res.screenshot:
                content.append(_anthropic_image_block(res.screenshot))
            else:
                content.append({"type": "text", "text": "OK"})
            return {"type": "tool_result", "tool_use_id": tu_id, "content": content}
        except DesktopInputUncertainError as exc:
            content = [
                {
                    "type": "text",
                    "text": f"The last action may have partially run ({exc}). Check the screen before repeating.",
                }
            ]
            try:
                shot = self.desktop.screenshot(
                    format=self.format, quality=self.quality, scale=self.scale
                )
                content.append(_anthropic_image_block(shot))
            except Exception:
                pass
            return {"type": "tool_result", "tool_use_id": tu_id, "content": content}
        except Exception as exc:
            return {
                "type": "tool_result",
                "tool_use_id": tu_id,
                "is_error": True,
                "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
            }

    def handle_turn(self, tool_uses: list[Any]) -> list[dict[str, Any]]:
        """Execute a full turn of Anthropic tool_use blocks, fusing consecutive actions into 1 batch call."""
        parsed = [self._extract_action(tu) for tu in tool_uses]
        if not parsed:
            return []
        if len(parsed) == 1:
            return [self.handle(tool_uses[0], include_screenshot=True)]

        # Fuse all batchable actions in one round trip when no cursor_position is present.
        if all(name != "cursor_position" for _, name, _ in parsed):
            actions: list[dict[str, Any]] = []
            wants_shot = False
            try:
                for _, name, inp in parsed:
                    if name == "screenshot":
                        wants_shot = True
                    else:
                        act = self._to_desktop_action(name, inp)
                        if act is not None:
                            actions.append(act)
            except Exception as exc:  # malformed or unsupported action: nothing was sent
                return _turn_error(parsed, f"Desktop action error: {exc}")
            if not actions:
                try:
                    shot = self.desktop.screenshot(
                        format=self.format, quality=self.quality, scale=self.scale
                    )
                except CathedralError as exc:
                    return [
                        {
                            "type": "tool_result",
                            "tool_use_id": tu_id,
                            "is_error": True,
                            "content": [{"type": "text", "text": f"Desktop screenshot error: {exc}"}],
                        }
                        for tu_id, _, _ in parsed
                    ]
                return [
                    {
                        "type": "tool_result",
                        "tool_use_id": tu_id,
                        "content": [_anthropic_image_block(shot)],
                    }
                    for tu_id, _, _ in parsed
                ]
            try:
                res = self.desktop.batch(
                    actions,
                    coordinate_space=self.display_size,
                    include_screenshot=True,
                    settle_ms=self.settle_ms,
                    screenshot_format=self.format,
                    screenshot_quality=self.quality,
                    screenshot_scale=self.scale,
                )
            except (DesktopInputUncertainError, TimeoutError, OSError) as exc:
                # A timeout or dropped connection after the POST may follow input that already ran.
                return _turn_error(
                    parsed,
                    f"Desktop action outcome uncertain (input may already have been sent, "
                    f"not retried): {exc}. Take a screenshot to inspect state before acting again.",
                )
            except CathedralError as exc:
                return [
                    {
                        "type": "tool_result",
                        "tool_use_id": tu_id,
                        "is_error": True,
                        "content": [{"type": "text", "text": f"Desktop action error: {exc}"}],
                    }
                    for tu_id, _, _ in parsed
                ]
            results: list[dict[str, Any]] = []
            for idx, (tu_id, name, _) in enumerate(parsed):
                is_last = idx == len(parsed) - 1
                if (name == "screenshot" or (is_last and not wants_shot)) and res.screenshot:
                    content = [_anthropic_image_block(res.screenshot)]
                else:
                    content = [{"type": "text", "text": "OK"}]
                results.append({"type": "tool_result", "tool_use_id": tu_id, "content": content})
            return results

        return [self.handle(tu, include_screenshot=(i == len(tool_uses) - 1)) for i, tu in enumerate(tool_uses)]


class OpenAIComputerAdapter:
    """Drop-in adapter for OpenAI Responses API `computer_use_preview` `computer_call` items."""

    def __init__(
        self,
        desktop: Desktop,
        *,
        format: Literal["jpeg", "png"] = "jpeg",
        quality: int = 75,
        scale: int = 80,
        settle_ms: int = 200,
    ) -> None:
        self.desktop = desktop
        self.format = format
        self.quality = quality
        self.scale = scale
        self.settle_ms = settle_ms

    @property
    def display_size(self) -> tuple[int, int]:
        if self.desktop.last_screenshot_size:
            return self.desktop.last_screenshot_size
        w = int(math.floor(self.desktop.desktop_width * self.scale / 100.0 + 0.5))
        h = int(math.floor(self.desktop.desktop_height * self.scale / 100.0 + 0.5))
        return w, h

    def tool_definition(self) -> dict[str, Any]:
        """Return the OpenAI Responses API `tools` entry for this desktop."""
        w, h = self.display_size
        return {
            "type": "computer_use_preview",
            "display_width": w,
            "display_height": h,
            "environment": "linux",
        }

    def _map_action(self, action: Any) -> dict[str, Any] | None:
        atype = str(_get_attr_or_key(action, "type"))
        if atype == "screenshot":
            return None
        if atype == "click":
            btn = str(_get_attr_or_key(action, "button", "left"))
            if btn == "wheel":
                btn = "middle"
            return {
                "type": "click",
                "x": int(_get_attr_or_key(action, "x")),
                "y": int(_get_attr_or_key(action, "y")),
                "button": btn,
            }
        if atype == "double_click":
            return {
                "type": "double_click",
                "x": int(_get_attr_or_key(action, "x")),
                "y": int(_get_attr_or_key(action, "y")),
            }
        if atype == "move":
            return {
                "type": "move",
                "x": int(_get_attr_or_key(action, "x")),
                "y": int(_get_attr_or_key(action, "y")),
            }
        if atype == "drag":
            raw_path = _get_attr_or_key(action, "path") or []
            pts = [
                [int(_get_attr_or_key(p, "x")), int(_get_attr_or_key(p, "y"))]
                for p in raw_path
            ]
            return {"type": "drag", "path": pts, "button": "left"}
        if atype == "scroll":
            return {
                "type": "scroll",
                "x": int(_get_attr_or_key(action, "x")),
                "y": int(_get_attr_or_key(action, "y")),
                "delta_x": int(_get_attr_or_key(action, "scroll_x", 0)),
                "delta_y": int(_get_attr_or_key(action, "scroll_y", 0)),
            }
        if atype == "type":
            return {"type": "type", "text": str(_get_attr_or_key(action, "text"))}
        if atype == "keypress":
            keys = list(_get_attr_or_key(action, "keys") or [])
            return {"type": "key", "keys": [str(k) for k in keys]}
        if atype == "wait":
            ms = int(_get_attr_or_key(action, "ms", 1000))
            return {"type": "wait", "duration_ms": max(10, min(ms, 10000))}
        raise ValueError(f"Unsupported OpenAI computer action: {atype}")

    def handle(
        self,
        computer_call: Any,
        *,
        on_safety_checks: Callable[[list[Any]], list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """Execute one OpenAI `computer_call` and return a `computer_call_output` item."""
        call_id = str(_get_attr_or_key(computer_call, "call_id"))
        pending = list(_get_attr_or_key(computer_call, "pending_safety_checks") or [])
        acknowledged: list[dict[str, Any]] = []
        if pending:
            if on_safety_checks is None:
                raise PermissionError(
                    "OpenAI computer_call has pending_safety_checks; pass on_safety_checks callback to approve."
                )
            acknowledged = on_safety_checks(pending)

        action = _get_attr_or_key(computer_call, "action")
        mapped = self._map_action(action)
        if mapped is None:
            shot = self.desktop.screenshot(
                format=self.format, quality=self.quality, scale=self.scale
            )
        else:
            res = self.desktop.batch(
                [mapped],
                coordinate_space=self.display_size,
                include_screenshot=True,
                settle_ms=self.settle_ms,
                screenshot_format=self.format,
                screenshot_quality=self.quality,
                screenshot_scale=self.scale,
            )
            shot = res.screenshot or self.desktop.screenshot(
                format=self.format, quality=self.quality, scale=self.scale
            )

        out: dict[str, Any] = {
            "type": "computer_call_output",
            "call_id": call_id,
            "output": {
                "type": "input_image",
                "image_url": shot.data_url,
            },
        }
        if acknowledged:
            out["acknowledged_safety_checks"] = acknowledged
        return out


def _turn_error(parsed: list[Any], text: str) -> list[dict[str, Any]]:
    """One is_error tool_result per tool_use in the turn, so the agent loop always gets an answer."""
    return [
        {
            "type": "tool_result",
            "tool_use_id": tu_id,
            "is_error": True,
            "content": [{"type": "text", "text": text}],
        }
        for tu_id, _, _ in parsed
    ]
