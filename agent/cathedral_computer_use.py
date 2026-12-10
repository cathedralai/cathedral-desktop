#!/usr/bin/env python3
"""Drive a Cathedral sealed desktop with Claude's computer toolset.

Each step is one `ctcli sandbox exec`: by default the room's `step` runs the input (xdotool) and
returns the screenshot after it, so a turn of "input, waits, screenshot" is one exec (the waits become
step's settle); with --no-one-call-steps the input and `shot --b64` are two execs. The room's evidence
is downloaded once into the run's folder and passed to every exec; ctcli still checks it each time.
Each exec leaves a receipt that the room's guest signs: the sha256 of the command and of the room's
answer (exit code and output, so the screenshot). Input a person gives in the viewer goes over VNC,
not exec, and leaves none. Nothing from the room reaches the model except the screenshots.

Usage:
  cathedral_computer_use.py --sandbox ID --task "Open a terminal and run uname -a" [--max-turns 40]
                            [--launch "browser https://cathedral.computer"] [--out runs]
                            [--no-one-call-steps] [--settle auto|MS] [--jpeg 75 | --png] [--scale 80]
Screenshots: JPEG at quality 75, scaled to 80 percent (1024x640 of a 1280x800 desktop), by default. The
model gives coordinates in the screenshot's pixels; the agent maps them back to the desktop before xdotool.
Env:
  ANTHROPIC_API_KEY  Claude API key read by the Anthropic Python SDK
  CTCLI_CONFIG       optional ctcli login file for the room
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import math
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import anthropic

MODEL = "claude-opus-5-5"
SYSTEM = (
    "You are operating a Linux desktop (openbox) inside a Cathedral sealed sandbox. "
    "Screenshots are {width}x{height} pixels; give every coordinate in those pixels. "
    "Right-click the desktop background for a menu with a terminal. A browser may already be open. "
    "Work step by step. After each action take a screenshot and check the result before the next action. "
    "Use keyboard shortcuts when menus are awkward. When the task is done or impossible, say so and stop."
)
BUTTONS = {"left_click": 1, "middle_click": 2, "right_click": 3, "double_click": 1, "triple_click": 1}
REPEATS = {"double_click": 2, "triple_click": 3}
SCROLL_BUTTONS = {"up": 4, "down": 5, "left": 6, "right": 7}
# Actions that are one xdotool call whose output nobody reads. With --one-call-steps the last one of a
# turn runs through `step` when only waits and a screenshot follow it (fuse_plan). cursor_position reads
# xdotool's output, hold_key and wait are not one xdotool call, so they stay as they are.
FUSABLE = set(BUTTONS) | {"left_click_drag", "mouse_move", "left_mouse_down", "left_mouse_up", "scroll", "type", "key"}


class ExecError(RuntimeError):
    """An exec that exited non-zero; rc is its exit code."""

    def __init__(self, rc: int, detail: str):
        super().__init__(f"exec rc={rc}: {detail}")
        self.rc = rc


UNKNOWN_INPUT = "the last action may or may not have happened; check the screen before repeating it"


class InputMayHaveHappened(Exception):
    """A step failed after its input may have been sent. b64 is a fresh screenshot taken after it, or
    None with shot_error when that screenshot failed too."""

    def __init__(self, b64: str | None, cause: Exception, shot_error: Exception | None = None):
        super().__init__(f"{UNKNOWN_INPUT} ({cause})")
        self.b64, self.shot_error = b64, shot_error


class Room:
    """A sealed sandbox reached only through ctcli, every exec sealed to the attested guest.

    --sealed makes ctcli seal the command or refuse, never fall back to plaintext. On that path ctcli checks
    the guest-signed receipt of every exec itself (exit 125 when it cannot) and prints no request id, so a
    request id is logged only when ctcli prints one.
    """

    def __init__(self, sandbox_id: str):
        self.id = sandbox_id
        self.receipts: list[dict] = []
        self.settle = "auto"  # `step --settle`: auto (wait for a quiet screen) or milliseconds
        self.shot_args: list[str] = []  # e.g. ["--jpeg", "75", "--scale", "80"]; empty means a full-size PNG
        self.scale = 100  # percent: the screenshot the model sees is this much of the desktop
        self.evidence: str | None = None  # the room's evidence file, passed to every exec once loaded

    def load_evidence(self, path) -> bool:
        """Download the room's evidence once, so each exec passes it (--evidence) instead of downloading it again.

        That download is about 2.1 s of every sealed exec (measured 1 Dec 2026: `true` 3.9 s without, 1.8 s with).
        ctcli still runs every check on the file, and the command is sealed to the key the file proves, so a room
        made again cannot read it: that exec fails closed (exit 125) and exec() reloads the file for the next one."""
        try:
            p = subprocess.run(["ctcli", "sandbox", "evidence", self.id, "-o", str(path), "--force"],
                               capture_output=True, text=True)
        except OSError as e:  # no ctcli here: the first exec reports that
            p = subprocess.CompletedProcess([], 1, "", str(e))
        self.evidence = str(path) if p.returncode == 0 else None
        if p.returncode != 0:
            print(f"could not keep the room's evidence ({p.stderr.strip()[-200:]}); each exec downloads it",
                  file=sys.stderr)
        return self.evidence is not None

    def exec(self, argv: list, timeout: int = 40) -> str:
        kept = ["--evidence", self.evidence] if self.evidence else []
        cmd = ["ctcli", "sandbox", "exec", self.id, "--sealed", *kept, "--timeout", str(timeout), "--"] + [str(a) for a in argv]
        p = subprocess.run(cmd, capture_output=True, text=True)
        m = re.search(r"exec request id: (\S+)", p.stderr)
        self.receipts.append({"request_id": m.group(1) if m else None, "sealed": True, "argv": [str(a) for a in argv],
                              "rc": p.returncode})
        if p.returncode != 0:
            if p.returncode == 125 and self.evidence:
                # Unconfirmed after the send: the room may have been made again since the file was read.
                self.load_evidence(self.evidence)
            raise ExecError(p.returncode, p.stderr.strip()[-300:])
        return p.stdout

    def xdo(self, *args) -> str:
        return self.exec(["env", "DISPLAY=:1", "xdotool", *args])

    def screenshot(self) -> str:
        """Base64 screenshot of the whole display (PNG, or JPEG with --jpeg), in one receipted exec."""
        return self.exec(["shot", "--b64", *self.shot_args]).strip()

    def step(self, *args, settle: str | None = None) -> str:
        """One xdotool call, then the screen once it has settled: the input and the base64 PNG in one
        receipted exec (the room's `step`). step prints an image only when it exits 0. Exit 2 is a
        usage error before any input; any other failure may come after the input was sent, so this
        never repeats it: it waits 300 ms, takes a fresh screenshot and raises InputMayHaveHappened."""
        try:
            try:
                return self.exec(["step", "--settle", settle or self.settle, *self.shot_args, "--", *args]).strip()
            except ExecError as e:
                # A desktop image older than `step --settle auto` refuses the flag before it runs the
                # input (step checks its flags first), so retrying with the fixed wait cannot repeat it.
                if (settle or self.settle) != "auto" or "--settle must be" not in str(e):
                    raise
                print("room's step has no --settle auto; using a fixed 300 ms wait", file=sys.stderr)
                self.settle = "300"
                return self.exec(["step", "--settle", self.settle, *self.shot_args, "--", *args]).strip()
        except ExecError as e:
            if e.rc == 2:
                raise
            time.sleep(0.3)
            try:
                b64 = self.screenshot()
            except Exception as shot_error:
                raise InputMayHaveHappened(None, e, shot_error) from e
            raise InputMayHaveHappened(b64, e) from e


def to_desktop(room, v) -> int:
    """A coordinate the model gave in screenshot pixels, as a desktop pixel. Rounds half up."""
    scale = getattr(room, "scale", 100)
    return int(math.floor(float(v) * 100 / scale + 0.5)) if scale != 100 else v


def to_screenshot(room, v: int) -> int:
    """A desktop pixel (what xdotool reports), as a screenshot pixel the model can use again."""
    scale = getattr(room, "scale", 100)
    return int(math.floor(v * scale / 100 + 0.5))


def image_info(data: bytes) -> tuple[str, int, int] | None:
    """('png' or 'jpeg', width, height) read from the image header, or None when it is neither."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        return "png", int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None
        marker, length = data[i + 1], int.from_bytes(data[i + 2:i + 4], "big")
        # Start-of-frame markers carry the size; C4 (huffman), C8 and CC (arithmetic) are not frames.
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return "jpeg", int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + length
    return None


def with_mods(mods: str | None, args: list) -> list:
    return ["keydown", mods, *args, "keyup", mods] if mods else args


def do_action(room: Room, name: str, inp: dict, shot_out: list | None = None, settle: str | None = None) -> str:
    """Run one toolset member. Returns 'image' when the caller must attach a screenshot, else text.
    With shot_out (a list) a FUSABLE action runs through room.step and its screenshot is appended there."""
    coord = inp.get("coordinate")
    if coord:
        coord = [to_desktop(room, coord[0]), to_desktop(room, coord[1])]

    fused = shot_out is not None and name in FUSABLE

    def clicks(button, n, gap, old):
        # xdotool sleeps --delay (default 100 ms) after every click, the last one too. In a fused
        # step that sleep is waste: `step --settle` already waits before the screenshot. The gap
        # stays between presses, so a double click is still one double click. Unfused input keeps
        # the old arguments (`old`): there the trailing sleep spaces it from the next input.
        if not fused or n < 1:
            return old
        head = ["click", "--repeat", n - 1, "--delay", gap, button] if n > 1 else []
        return head + ["click", "--delay", 0, button]

    def run(*args) -> None:
        if fused:
            shot_out.append(room.step(*args, settle=settle) if settle else room.step(*args))
        else:
            room.xdo(*args)
    if name == "screenshot":
        return "image"
    if name == "cursor_position":
        out = room.xdo("getmouselocation", "--shell")
        d = dict(line.split("=", 1) for line in out.split() if "=" in line)
        try:
            return f"X={to_screenshot(room, int(d['X']))}, Y={to_screenshot(room, int(d['Y']))}"
        except (KeyError, ValueError):
            return f"X={d.get('X')}, Y={d.get('Y')}"
    if name in BUTTONS:
        args = ["mousemove", coord[0], coord[1]] if coord else []
        rep = REPEATS.get(name, 1)
        args += clicks(BUTTONS[name], rep, 80, ["click"] + (["--repeat", rep, "--delay", 80] if rep > 1 else []) + [BUTTONS[name]])
        run(*with_mods(inp.get("text"), args))
        return "OK"
    if name == "left_click_drag":
        s = [to_desktop(room, v) for v in inp["start_coordinate"]]
        e = coord
        run(*with_mods(inp.get("text"), ["mousemove", s[0], s[1], "mousedown", 1, "mousemove", "--sync", e[0], e[1], "mouseup", 1]))
        return "OK"
    if name == "mouse_move":
        run("mousemove", coord[0], coord[1])
        return "OK"
    if name == "left_mouse_down":
        run("mousedown", 1)
        return "OK"
    if name == "left_mouse_up":
        run("mouseup", 1)
        return "OK"
    if name == "scroll":
        n = int(inp.get("scroll_amount", 3))
        args = (["mousemove", coord[0], coord[1]] if coord else []) + clicks(SCROLL_BUTTONS[inp["scroll_direction"]], n, 40,
                                                                       ["click", "--repeat", n, "--delay", 40, SCROLL_BUTTONS[inp["scroll_direction"]]])
        run(*with_mods(inp.get("text"), args))
        return "OK"
    if name == "type":
        run("type", "--delay", 12, "--", inp["text"])
        return "OK"
    if name == "key":
        run("key", "--repeat", int(inp.get("repeat", 1)), "--delay", 60, "--", inp["text"])
        return "OK"
    if name == "hold_key":
        d = min(float(inp["duration"]), 30)
        k = shlex.quote(inp["text"])
        room.exec(["bash", "-c", f"export DISPLAY=:1; xdotool keydown -- {k}; sleep {d}; xdotool keyup -- {k}"], timeout=int(d) + 10)
        return "OK"
    if name == "wait":
        time.sleep(min(float(inp.get("duration", 1)), 60))
        return "OK"
    raise ValueError(f"unsupported computer action: {name}")


def image_block(b64: str, media_type: str = "image/png") -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64}}


def settle_value(v: str) -> str:
    if v == "auto":
        return v
    if v.isdigit() and int(v) <= 10000:
        return str(int(v))  # step reads the value in shell arithmetic, where a leading zero means octal
    raise argparse.ArgumentTypeError("must be auto or milliseconds, 0 to 10000")


def fuse_plan(tool_uses: list, settle: str) -> tuple[int | None, str | None]:
    """Which input of a turn runs as one `step` with the screenshot the model sees next, and with what settle.

    The last FUSABLE input, when everything after it in the turn is waits and then at most one screenshot.
    The step's own screenshot answers that screenshot, and the waits become its settle (the model asked to
    see the screen that long after the input). Otherwise, and for waits over step's 10 s cap, nothing is fused
    beyond the old rule (the turn's last action is an input)."""
    inputs = [i for i, t in enumerate(tool_uses) if t.name in FUSABLE]
    if not inputs:
        return None, None
    i = inputs[-1]
    rest = [t.name for t in tool_uses[i + 1:]]
    body = rest[:-1] if rest and rest[-1] == "screenshot" else rest
    if any(n != "wait" for n in body):
        return None, None
    try:
        ms = sum(min(float((t.input or {}).get("duration", 1)), 60) for t in tool_uses[i + 1:] if t.name == "wait") * 1000
    except (TypeError, ValueError):
        return None, None  # the wait itself reports the bad duration, as before
    if ms > 10000:
        return None, None
    return i, (str(int(round(ms))) if ms > 0 else settle)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sandbox", required=True, help="sealed sandbox id with the desktop running")
    ap.add_argument("--task", required=True)
    ap.add_argument("--max-turns", type=int, default=40)
    ap.add_argument("--launch", action="append", default=[], help="command to start on the desktop first, e.g. 'browser https://example.com'")
    ap.add_argument("--out", default="runs", help="directory for screenshots and the receipt log")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--one-call-steps", action=argparse.BooleanOptionalAction, default=True,
                    help="run the last input of a turn and its screenshot as one exec (the room's `step`), "
                         "one round trip per step, not two. On by default; --no-one-call-steps sends the "
                         "input and the screenshot as two execs, for a desktop image without `step`")
    ap.add_argument("--settle", type=settle_value, default="auto",
                    help="with one-call steps: how long to wait after the input before the screenshot. auto (the "
                         "default) waits by input: moves, scrolls, typing and navigation keys 50 ms after the "
                         "screen's answer stops changing (300 ms when nothing changes), anything else (clicks, "
                         "Return, shortcuts) at least 300 ms, at most 1 s; a number is a fixed wait in "
                         "milliseconds (0 to 10000)")
    ap.add_argument("--settle-ms", dest="settle", type=settle_value, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    fmt = ap.add_mutually_exclusive_group()
    fmt.add_argument("--jpeg", type=int, metavar="Q", default=75,
                     help="JPEG screenshots at quality Q, 1 to 100 (default 75): a fraction of the PNG's bytes")
    fmt.add_argument("--png", action="store_true", help="send lossless PNG screenshots instead of JPEG")
    ap.add_argument("--scale", type=int, metavar="PCT", default=80,
                    help="screenshot size in percent of the desktop, 1 to 100 (default 80: 1024x640 of 1280x800). "
                         "Clicks are mapped back to the desktop; 100 sends full size")
    ap.add_argument("--display", default="1280x800", metavar="WxH",
                    help="the desktop's expected size (default 1280x800); the model is told the first "
                         "screenshot's real size, and a mismatch is reported")
    args = ap.parse_args()
    if not args.png and not 1 <= args.jpeg <= 100:
        ap.error("--jpeg must be 1 to 100")
    if not 1 <= args.scale <= 100:
        ap.error("--scale must be 1 to 100")
    m = re.fullmatch(r"(\d+)x(\d+)", args.display)
    if not m:
        ap.error("--display must be WIDTHxHEIGHT, e.g. 1280x800")
    # shot scales with ImageMagick's -scale N%, which rounds each side to the nearest pixel.
    shot_w, shot_h = (int(math.floor(int(v) * args.scale / 100 + 0.5)) for v in m.groups())

    room = Room(args.sandbox)
    room.settle = args.settle
    room.scale = args.scale
    room.shot_args = ([] if args.png else ["--jpeg", str(args.jpeg)]) + (["--scale", str(args.scale)] if args.scale != 100 else [])
    media_type, ext = ("image/png", "png") if args.png else ("image/jpeg", "jpg")
    run_dir = Path(args.out) / dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir.mkdir(parents=True, exist_ok=True)
    room.load_evidence(run_dir / "evidence.json")
    shots = 0
    sizes: list[tuple[int, int]] = []

    def keep(b64: str) -> str:
        nonlocal shots
        data = base64.b64decode(b64)
        info = image_info(data)
        # A desktop image older than `shot --jpeg/--scale` ignores the flags and answers a full-size PNG.
        # Sent on as image/jpeg it fails at the API, and every click would land 25 percent off.
        if info is None or info[0] != ext.replace("jpg", "jpeg"):
            got = info[0] if info else "not an image"
            raise RuntimeError(f"the room's screenshot is {got}, not {ext}: its desktop image may predate "
                               f"`shot --jpeg/--scale` and `step`; run with --png --scale 100 --no-one-call-steps")
        (run_dir / f"step-{shots:03d}.{ext}").write_bytes(data)
        shots += 1
        sizes.append(info[1:])
        return b64

    def snap() -> str:
        return keep(room.screenshot())

    outcome = "max turns reached"
    succeeded = False

    def write_log(complete: bool = False) -> None:
        # Written after every receipted action and once more at the end, so a run
        # that fails (model API error, screenshot failure, Ctrl-C) keeps its audit trail.
        (run_dir / "receipts.json").write_text(json.dumps(
            {"sandbox": room.id, "task": args.task, "outcome": outcome, "complete": complete,
             "execs": room.receipts}, indent=2))

    try:
        client = anthropic.Anthropic()
        for launch in args.launch:
            room.exec(["bash", "-c", f"export DISPLAY=:1; setsid {launch} >/dev/null 2>&1 < /dev/null &"])
            time.sleep(3)

        tools = [{"type": "computer_toolset_20260801", "configs": {"zoom": {"enabled": False}}}]
        messages = [{"role": "user", "content": [{"type": "text", "text": args.task}, image_block(snap(), media_type)]}]
        # Tell the model the size it really sees: the first screenshot's, not one derived from --display
        # (a desktop started with another --res differs).
        system = SYSTEM.format(width=sizes[0][0], height=sizes[0][1])
        if sizes[0] != (shot_w, shot_h):
            # Not the size --display and --scale predict: a desktop started with another --res, or an old
            # image whose shot ignores --scale (with --png it passes the format check). Clicks mapped by
            # --scale would land off, so read the desktop's size once and map by the real ratio.
            desk = room.xdo("getdisplaygeometry").split()
            if len(desk) < 2 or not all(v.isdigit() and int(v) > 0 for v in desk[:2]):
                raise RuntimeError(f"screenshots are {sizes[0][0]}x{sizes[0][1]}, not {shot_w}x{shot_h}, and "
                                   f"xdotool getdisplaygeometry gave {' '.join(desk)!r}")
            dw, dh = int(desk[0]), int(desk[1])
            rx, ry = sizes[0][0] * 100 / dw, sizes[0][1] * 100 / dh
            if abs(rx - ry) > 1:
                raise RuntimeError(f"screenshots are {sizes[0][0]}x{sizes[0][1]} but the desktop is {dw}x{dh}: "
                                   f"the two sides are not one scale, so clicks cannot be mapped")
            room.scale = 100 if abs(rx - 100) < 0.5 else rx
            print(f"note: screenshots are {sizes[0][0]}x{sizes[0][1]}, not the {shot_w}x{shot_h} that --display "
                  f"{args.display} at --scale {args.scale} gives; the desktop is {dw}x{dh}, so clicks are "
                  f"mapped at {room.scale:.4g} percent and the model is told the real size", file=sys.stderr)
        for turn in range(1, args.max_turns + 1):
            resp = client.beta.messages.create(
                model=args.model,
                max_tokens=4096,
                system=system,
                tools=tools,
                messages=messages,
                betas=["server-side-fallback-2026-07-01"],
                extra_body={"fallbacks": "default"},
            )
            messages.append({"role": "assistant", "content": resp.content})
            for b in resp.content:
                if b.type == "text" and b.text.strip():
                    print(f"[turn {turn}] claude: {b.text.strip()}")
            if resp.stop_reason == "refusal":
                outcome = f"refusal: {getattr(resp, 'stop_details', None)}"
                break
            tool_uses = [b for b in resp.content if b.type == "tool_use"]
            if resp.stop_reason != "tool_use" or not tool_uses:
                succeeded = resp.stop_reason == "end_turn" and not tool_uses
                outcome = f"done ({resp.stop_reason})" if succeeded else f"incomplete ({resp.stop_reason})"
                break
            results, failed, fused = [], False, None
            fuse_at, fuse_settle = fuse_plan(tool_uses, room.settle) if args.one_call_steps else (None, None)
            for idx, tu in enumerate(tool_uses):
                base = {"type": "tool_result", "tool_use_id": tu.id, "toolset_name": "computer"}
                if failed:
                    results.append({**base, "is_error": True, "content": "Not executed: an earlier computer action in this turn failed."})
                    continue
                inp = dict(tu.input or {})
                if fuse_at is not None and idx > fuse_at and fused is not None:
                    # The step already waited and took this screenshot (fuse_plan).
                    content = [image_block(fused, media_type)] if tu.name == "screenshot" else [{"type": "text", "text": "OK"}]
                    results.append({**base, "content": content})
                    print(f"[turn {turn}] {tu.name} {json.dumps(inp)}  (in the step above)")
                    continue
                try:
                    prior_receipts = len(room.receipts)
                    shot_out = [] if idx == fuse_at else None
                    r = do_action(room, tu.name, inp, shot_out, fuse_settle if idx == fuse_at else None)
                    if shot_out:
                        fused = keep(shot_out[-1])
                    content = [image_block(snap(), media_type)] if r == "image" else [{"type": "text", "text": r}]
                    results.append({**base, "content": content})
                    new_receipts = room.receipts[prior_receipts:]
                    request_ids = [entry["request_id"] for entry in new_receipts]
                    print(f"[turn {turn}] {tu.name} {json.dumps(inp)}  exec requests {request_ids}")
                    write_log()
                except InputMayHaveHappened as e:  # show the model the screen, stop the batch
                    failed = True
                    try:
                        if e.b64 is None:
                            raise e.shot_error
                        content = [{"type": "text", "text": UNKNOWN_INPUT}, image_block(keep(e.b64), media_type)]
                    except Exception as shot_error:  # never a bare error: the warning goes with it
                        content = [{"type": "text", "text": f"{UNKNOWN_INPUT}. The screenshot after it failed too: "
                                                            f"{type(shot_error).__name__}: {shot_error}"[:500]}]
                    results.append({**base, "content": content})
                    print(f"[turn {turn}] {tu.name} {json.dumps(inp)}: {e}", file=sys.stderr)
                    write_log()
                except Exception as e:  # report to the model, stop the batch
                    failed = True
                    results.append({**base, "is_error": True, "content": [{"type": "text", "text": f"{type(e).__name__}: {e}"[:500]}]})
                    print(f"[turn {turn}] {tu.name} failed: {e}", file=sys.stderr)
            if tool_uses[-1].name != "screenshot" and not failed:
                results[-1]["content"] = list(results[-1]["content"]) + [image_block(fused if fused is not None else snap(), media_type)]
            messages.append({"role": "user", "content": results})

    except BaseException as exc:
        outcome = f"error: {type(exc).__name__}: {exc}"[:300]
        raise
    finally:
        write_log(complete=succeeded)
    print(f"{outcome}; {len(room.receipts)} exec requests, {shots} screenshots in {run_dir}")
    return 0 if succeeded else 1


if __name__ == "__main__":
    sys.exit(main())
