"""Drop-in Anthropic and OpenAI Computer Use adapters for cathedral-computer.

Designed so a complete Claude or OpenAI computer-use loop takes ~10 lines of code,
with automatic coordinate rescaling, wait+screenshot batch fusion, and per-step guest receipts.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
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

# The desktop batch call takes 1 to 64 actions (see Desktop.batch in the TypeScript client).
_MAX_BATCH_ACTIONS = 64
# Longest hold_key and wait one call may do. A longer ask is cut and the result text says so.
_MAX_HOLD_MS = 5000
_MAX_WAIT_MS = 10000
_MIN_DURATION_MS = 10
_MAX_KEY_REPEAT = 100
_SCROLL_DIRECTIONS = ("up", "down", "left", "right")
_NOT_EXECUTED = "Not executed: an earlier computer action in this turn failed."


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


def _text_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _toolset_name(tool_use: Any) -> str | None:
    """The toolset_name carried by a tool_use block, if any (dict blocks and SDK objects)."""
    value = _get_attr_or_key(tool_use, "toolset_name")
    return value if isinstance(value, str) and value else None


def _result(
    tu_id: str,
    toolset: str | None,
    content: list[dict[str, Any]],
    *,
    is_error: bool = False,
) -> dict[str, Any]:
    """Build one tool_result. It echoes toolset_name only when the tool_use block had one."""
    out: dict[str, Any] = {"type": "tool_result", "tool_use_id": tu_id}
    if toolset is not None:
        out["toolset_name"] = toolset
    if is_error:
        out["is_error"] = True
    out["content"] = content
    return out


def _error_result(tu_id: str, toolset: str | None, text: str) -> dict[str, Any]:
    return _result(tu_id, toolset, [_text_block(text)], is_error=True)


def _fmt_seconds(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def _pair(value: Any, label: str, *, required: bool) -> tuple[int, int] | None:
    if value is None:
        if required:
            raise ValueError(f"{label} requires [x, y].")
        return None
    try:
        if len(value) != 2:
            raise ValueError
        return int(value[0]), int(value[1])
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be [x, y], got {value!r}.") from None


def _required_text(inp: dict[str, Any], label: str) -> str:
    value = inp.get("text")
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} requires text.")
    return value


def _modifiers(inp: dict[str, Any]) -> list[str]:
    text = inp.get("text")
    if not isinstance(text, str):
        return []
    return [part.strip() for part in text.split("+") if part.strip()]


def _duration_ms(inp: dict[str, Any], default_s: float, limit_ms: int) -> tuple[int, float, bool]:
    """Return (ms to run, seconds asked, was it cut) for a wait or hold_key duration."""
    raw = inp.get("duration", default_s)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw < 0:
        raise ValueError(f"duration must be a number of seconds, got {raw!r}.")
    asked_ms = int(round(float(raw) * 1000))
    ms = max(_MIN_DURATION_MS, min(asked_ms, limit_ms))
    return ms, float(raw), asked_ms > limit_ms


class _SendFailed(Exception):
    """A desktop batch failed. `sent` counts actions per call that went out in earlier batches."""

    def __init__(self, cause: Exception, sent: dict[int, int], failed: list[int]) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.sent = dict(sent)
        self.failed = failed


def _with_sent(text: str, sent: int, total: int) -> str:
    """Add how far a split key repeat got, when some of it was sent before the failure."""
    if not sent:
        return text
    sep = " " if text.endswith(".") else ". "
    return f"{text}{sep}{sent} of {total} key presses were sent before the failure."


@dataclass
class _Call:
    id: str
    toolset: str | None
    name: str
    inp: dict[str, Any]


@dataclass
class _Plan:
    kind: Literal["screenshot", "cursor", "actions"]
    actions: list[dict[str, Any]] = field(default_factory=list)
    note: str | None = None


class AnthropicComputerAdapter:
    """Drop-in adapter for Anthropic's computer tool.

    The default `tool_version` is `computer_toolset_20260801`, the only shape current
    Claude models accept. It needs no beta header. Claude then calls one member per
    `tool_use` block (`left_click`, `type`, `key`, ...) and the block carries
    `toolset_name: "computer"`. Every `tool_result` this adapter returns for such a
    block echoes the same `toolset_name`, because Anthropic rejects a result without it.
    The tool definition turns `zoom` off, because this adapter does not implement it.

    `computer_20250124` and `computer_20251124` stay selectable for older models. They
    use a `name: "computer"` entry with the display size, the action in `input.action`,
    and a beta header. Their results carry no `toolset_name`.

    `handle_turn` returns exactly one result per `tool_use`, in the same order. After
    the first action that fails, every later call gets an `is_error` result that says
    it was not executed.
    """

    def __init__(
        self,
        desktop: Desktop,
        *,
        format: Literal["jpeg", "png"] = "jpeg",
        quality: int = 75,
        scale: int = 80,
        settle_ms: int = 200,
        tool_version: AnthropicToolVersion = "computer_toolset_20260801",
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
        """Return the Anthropic `tools` entry for this desktop.

        For the toolset this is only `type` and `configs`. The entry rejects a name or
        display fields. `zoom` is disabled because this adapter does not implement it.
        """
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
        coord = _pair(inp.get("coordinate"), "coordinate", required=False)

        if action_name == "screenshot":
            return None
        if action_name in _ANTHROPIC_CLICK_ACTIONS:
            atype, button, count = _ANTHROPIC_CLICK_ACTIONS[action_name]
            act: dict[str, Any] = {"type": atype, "button": button}
            if atype == "click":
                act["count"] = count
            if coord:
                act["x"], act["y"] = coord
            mods = _modifiers(inp)
            if mods:
                act["modifiers"] = mods
            return act
        if action_name == "mouse_move":
            pt = _pair(inp.get("coordinate"), "mouse_move coordinate", required=True)
            assert pt is not None
            return {"type": "move", "x": pt[0], "y": pt[1]}
        if action_name == "left_mouse_down":
            act = {"type": "mouse_down", "button": "left"}
            if coord:
                act["x"], act["y"] = coord
            return act
        if action_name == "left_mouse_up":
            act = {"type": "mouse_up", "button": "left"}
            if coord:
                act["x"], act["y"] = coord
            return act
        if action_name == "left_click_drag":
            end = _pair(inp.get("coordinate"), "left_click_drag coordinate", required=True)
            start = _pair(inp.get("start_coordinate"), "left_click_drag start_coordinate", required=False)
            assert end is not None
            act = {"type": "drag", "x": end[0], "y": end[1], "button": "left"}
            if start:
                act["start_x"], act["start_y"] = start
            return act
        if action_name == "scroll":
            direction = str(inp.get("scroll_direction") or "down")
            if direction not in _SCROLL_DIRECTIONS:
                raise ValueError(f"scroll_direction must be one of up, down, left, right, got {direction!r}.")
            act = {
                "type": "scroll",
                "direction": direction,
                "amount": int(inp.get("scroll_amount") or 3),
            }
            if coord:
                act["x"], act["y"] = coord
            return act
        if action_name == "type":
            if "text" not in inp:
                raise ValueError("type requires text.")
            return {"type": "type", "text": str(inp["text"])}
        if action_name == "key":
            return {"type": "key", "key": _required_text(inp, "key")}
        if action_name == "hold_key":
            ms, _, _ = _duration_ms(inp, 0.5, _MAX_HOLD_MS)
            return {"type": "hold_key", "key": _required_text(inp, "hold_key"), "duration_ms": ms}
        if action_name == "wait":
            ms, _, _ = _duration_ms(inp, 1.0, _MAX_WAIT_MS)
            return {"type": "wait", "duration_ms": ms}
        if action_name == "zoom":
            raise ValueError("zoom is turned off for this tool. Take a screenshot instead.")
        raise ValueError(f"Unsupported Anthropic computer action: {action_name}")

    def _plan(self, name: str, inp: dict[str, Any]) -> _Plan:
        """Validate one call and turn it into desktop actions. Raises ValueError when invalid."""
        if name == "screenshot":
            return _Plan("screenshot")
        if name == "cursor_position":
            return _Plan("cursor")
        note: str | None = None
        if name == "key":
            raw = inp.get("repeat", 1)
            if raw is None:
                raw = 1
            if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not float(raw).is_integer():
                raise ValueError(f"key repeat must be a whole number from 1 to {_MAX_KEY_REPEAT}, got {raw!r}.")
            if not 1 <= int(raw) <= _MAX_KEY_REPEAT:
                raise ValueError(f"key repeat must be from 1 to {_MAX_KEY_REPEAT}, got {int(raw)}.")
            act = self._to_desktop_action(name, inp)
            assert act is not None
            return _Plan("actions", [dict(act) for _ in range(int(raw))])
        act = self._to_desktop_action(name, inp)
        assert act is not None
        if name in ("hold_key", "wait"):
            limit = _MAX_HOLD_MS if name == "hold_key" else _MAX_WAIT_MS
            _, asked_s, cut = _duration_ms(inp, 0.5 if name == "hold_key" else 1.0, limit)
            if cut:
                done = _fmt_seconds(act["duration_ms"] / 1000.0)
                verb = f"Held {act['key']} for" if name == "hold_key" else "Waited"
                note = f"{verb} {done} s (the limit for one call); {_fmt_seconds(asked_s)} s was asked."
        elif name in ("scroll", "left_click_drag") and _modifiers(inp):
            note = f"Modifier keys are not supported for {name}. They were ignored."
        return _Plan("actions", [act], note)

    def _extract_action(self, tool_use: Any) -> tuple[str, str, dict[str, Any]]:
        tu_id = str(_get_attr_or_key(tool_use, "id"))
        tu_name = str(_get_attr_or_key(tool_use, "name"))
        inp = dict(_get_attr_or_key(tool_use, "input") or {})
        if tu_name == "computer":
            action_name = str(inp.get("action") or "")
        else:
            action_name = tu_name
        return tu_id, action_name, inp

    def _call(self, tool_use: Any) -> _Call:
        tu_id, name, inp = self._extract_action(tool_use)
        return _Call(tu_id, _toolset_name(tool_use), name, inp)

    @staticmethod
    def _pack(action_lists: list[list[dict[str, Any]]]) -> list[list[tuple[int, list[dict[str, Any]]]]]:
        """Pack whole calls into batches of at most 64 actions.

        A call is split only when it alone has more than 64 actions. Each batch lists
        (call index, that call's actions in this batch).
        """
        batches: list[list[tuple[int, list[dict[str, Any]]]]] = []
        cur: list[tuple[int, list[dict[str, Any]]]] = []
        used = 0
        for idx, acts in enumerate(action_lists):
            if len(acts) > _MAX_BATCH_ACTIONS:
                if cur:
                    batches.append(cur)
                    cur, used = [], 0
                for start in range(0, len(acts), _MAX_BATCH_ACTIONS):
                    batches.append([(idx, acts[start : start + _MAX_BATCH_ACTIONS])])
                continue
            if used + len(acts) > _MAX_BATCH_ACTIONS:
                batches.append(cur)
                cur, used = [], 0
            cur.append((idx, acts))
            used += len(acts)
        if cur:
            batches.append(cur)
        return batches

    def _send(self, action_lists: list[list[dict[str, Any]]], include_screenshot: bool) -> Any:
        """Send the calls' actions in batches. Only the last batch asks for a screenshot.

        Raises _SendFailed when a batch fails. It says which calls had actions in the
        failed batch and how many actions of each call went out before it.
        """
        batches = self._pack(action_lists)
        sent: dict[int, int] = {}
        res = None
        for k, batch in enumerate(batches):
            try:
                res = self.desktop.batch(
                    [a for _, part in batch for a in part],
                    coordinate_space=self.display_size,
                    include_screenshot=include_screenshot and k == len(batches) - 1,
                    settle_ms=self.settle_ms,
                    screenshot_format=self.format,
                    screenshot_quality=self.quality,
                    screenshot_scale=self.scale,
                )
            except Exception as exc:
                raise _SendFailed(exc, sent, [idx for idx, _ in batch]) from exc
            for idx, part in batch:
                sent[idx] = sent.get(idx, 0) + len(part)
        return res

    def _cursor_text(self) -> str:
        res = self.desktop.batch([{"type": "wait", "duration_ms": _MIN_DURATION_MS}])
        if not res.cursor:
            return "cursor position not reported by backend"
        # The backend reports desktop pixels. Claude works in screenshot pixels.
        sw, sh = self.display_size
        dw = res.desktop_width or self.desktop.desktop_width
        dh = res.desktop_height or self.desktop.desktop_height
        x = int(math.floor(res.cursor[0] * sw / float(dw) + 0.5))
        y = int(math.floor(res.cursor[1] * sh / float(dh) + 0.5))
        return f"X={x}, Y={y}"

    def handle(self, tool_use: Any, *, include_screenshot: bool = True) -> dict[str, Any]:
        """Execute one Anthropic computer tool_use block and return a tool_result dict."""
        call = self._call(tool_use)
        tu_id, ts = call.id, call.toolset
        try:
            plan = self._plan(call.name, call.inp)
            if plan.kind == "screenshot":
                shot = self.desktop.screenshot(
                    format=self.format, quality=self.quality, scale=self.scale
                )
                return _result(tu_id, ts, [_anthropic_image_block(shot)])
            if plan.kind == "cursor":
                return _result(tu_id, ts, [_text_block(self._cursor_text())])

            try:
                res = self._send([plan.actions], include_screenshot)
            except _SendFailed as sf:
                # Tell the model how far a split key repeat got before the failure.
                sf.cause.sent_note = (sf.sent.get(0, 0), len(plan.actions))  # type: ignore[attr-defined]
                raise sf.cause from None
            content: list[dict[str, Any]] = []
            if res.screenshot:
                content.append(_anthropic_image_block(res.screenshot))
                if plan.note:
                    content.append(_text_block(plan.note))
            else:
                content.append(_text_block(plan.note or "OK"))
            return _result(tu_id, ts, content)
        except DesktopInputUncertainError as exc:
            content = [
                _text_block(
                    _with_sent(
                        f"The last action may have partially run ({exc}). Check the screen before repeating.",
                        *getattr(exc, "sent_note", (0, 0)),
                    )
                )
            ]
            try:
                shot = self.desktop.screenshot(
                    format=self.format, quality=self.quality, scale=self.scale
                )
                content.append(_anthropic_image_block(shot))
            except Exception:
                pass
            return _result(tu_id, ts, content)
        except Exception as exc:
            return _error_result(
                tu_id,
                ts,
                _with_sent(f"{type(exc).__name__}: {exc}", *getattr(exc, "sent_note", (0, 0))),
            )

    def handle_turn(self, tool_uses: list[Any]) -> list[dict[str, Any]]:
        """Execute a full turn of Anthropic tool_use blocks, fusing consecutive actions into 1 batch call.

        Returns exactly one result per tool_use, in the same order. Every call is checked
        before anything is sent. If one is invalid, nothing runs. Otherwise calls run in
        order, and after the first failure every later call is answered with `is_error`
        and "Not executed: an earlier computer action in this turn failed."
        """
        if not tool_uses:
            return []
        if len(tool_uses) == 1:
            return [self.handle(tool_uses[0], include_screenshot=True)]

        calls = [self._call(tu) for tu in tool_uses]
        plans: list[_Plan] = []
        for idx, call in enumerate(calls):
            try:
                plans.append(self._plan(call.name, call.inp))
            except Exception as exc:  # malformed or unsupported action: nothing is sent
                msg = f"Desktop action error: {exc}"
                skipped = f"Not executed: nothing in this turn was run because call {idx + 1} is invalid ({exc})."
                return [
                    _error_result(c.id, c.toolset, skipped if k < idx else msg if k == idx else _NOT_EXECUTED)
                    for k, c in enumerate(calls)
                ]

        results: list[dict[str, Any]] = []
        n = len(calls)
        i = 0
        while i < n:
            plan = plans[i]
            if plan.kind != "actions":
                single = self.handle(tool_uses[i], include_screenshot=True)
                results.append(single)
                i += 1
                if single.get("is_error"):
                    break
                continue

            group: list[int] = []
            while i < n and plans[i].kind == "actions":
                group.append(i)
                i += 1
            trailing: int | None = None
            if i < n and plans[i].kind == "screenshot":
                trailing = i
                i += 1

            try:
                res = self._send([plans[j].actions for j in group], True)
            except _SendFailed as sf:
                exc = sf.cause
                if isinstance(exc, (DesktopInputUncertainError, TimeoutError, OSError)):
                    # A timeout or dropped connection after the POST may follow input that already ran.
                    text = (
                        f"Desktop action outcome uncertain (input may already have been sent, "
                        f"not retried): {exc}. Take a screenshot to inspect state before acting again."
                    )
                elif isinstance(exc, CathedralError):
                    text = f"Desktop action error: {exc}"
                else:
                    text = f"Desktop action error: {type(exc).__name__}: {exc}"
                # Calls whose actions all went out in earlier batches succeeded. Calls in the
                # failed batch get the error. Calls after it were never sent.
                first_failed = min(sf.failed)
                for pos, j in enumerate(group):
                    if pos < first_failed:
                        results.append(_result(calls[j].id, calls[j].toolset, [_text_block(plans[j].note or "OK")]))
                    elif pos in sf.failed:
                        err = _with_sent(text, sf.sent.get(pos, 0), len(plans[j].actions))
                        results.append(_error_result(calls[j].id, calls[j].toolset, err))
                    else:
                        results.append(_error_result(calls[j].id, calls[j].toolset, _NOT_EXECUTED))
                break

            for pos, j in enumerate(group):
                is_last = pos == len(group) - 1 and trailing is None
                note = plans[j].note
                if is_last and res.screenshot:
                    content = [_anthropic_image_block(res.screenshot)]
                    if note:
                        content.append(_text_block(note))
                else:
                    content = [_text_block(note or "OK")]
                results.append(_result(calls[j].id, calls[j].toolset, content))

            if trailing is not None:
                tc = calls[trailing]
                try:
                    shot = res.screenshot or self.desktop.screenshot(
                        format=self.format, quality=self.quality, scale=self.scale
                    )
                except Exception as exc:
                    results.append(_error_result(tc.id, tc.toolset, f"Desktop screenshot error: {exc}"))
                    break
                results.append(_result(tc.id, tc.toolset, [_anthropic_image_block(shot)]))

        for c in calls[len(results) :]:
            results.append(_error_result(c.id, c.toolset, _NOT_EXECUTED))
        return results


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
