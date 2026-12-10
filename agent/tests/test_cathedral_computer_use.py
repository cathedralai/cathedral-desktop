"""Evidence status must match the outcome of the computer-use loop."""

import base64
import contextlib
import io
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "cathedral_computer_use.py"
PNG = base64.b64encode(
    base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
).decode()


def png_header(w, h):
    """The start of a PNG: signature and IHDR. The agent reads only this."""
    return base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + w.to_bytes(4, "big") + h.to_bytes(4, "big")
                            + b"\x08\x02\x00\x00\x00" + b"\x00" * 4).decode()


def jpeg_header(w, h):
    """SOI, an APP0 segment, then SOF0 with the size, as a real JPEG starts."""
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof0 = b"\xff\xc0\x00\x11\x08" + h.to_bytes(2, "big") + w.to_bytes(2, "big") + b"\x03" + b"\x01\x22\x00" * 3
    return base64.b64encode(b"\xff\xd8" + app0 + sof0 + b"\xff\xd9").decode()


class FakeRoom:
    """Answers screenshots in the format and size the flags ask for, like the room's shot."""
    desktop = (1280, 800)

    def __init__(self, sandbox_id):
        self.id = sandbox_id
        self.receipts = []

    def image(self):
        args = getattr(self, "shot_args", [])
        scale = int(args[args.index("--scale") + 1]) if "--scale" in args else 100
        w, h = (int(v * scale / 100 + 0.5) for v in self.desktop)
        return jpeg_header(w, h) if "--jpeg" in args else png_header(w, h)

    def screenshot(self):
        self.receipts.append({"request_id": f"shot-{len(self.receipts)}", "argv": ["shot"], "rc": 0})
        return self.image()

    def xdo(self, *args):
        self.receipts.append({"request_id": f"action-{len(self.receipts)}", "argv": list(args), "rc": 0})
        if args and args[0] == "getdisplaygeometry":
            return f"{self.desktop[0]} {self.desktop[1]}\n"
        return "X=5\nY=6\n" if args and args[0] == "getmouselocation" else ""

    def step(self, *args, settle=None):
        self.receipts.append({"request_id": f"step-{len(self.receipts)}", "argv": list(args), "rc": 0,
                              "settle": settle or getattr(self, "settle", None)})
        return self.image()

    def load_evidence(self, path):
        self.evidence = str(path)
        return True


def no_real_subprocess(cmd, *_a, **_kw):
    raise AssertionError(f"a test reached a real subprocess (it would run the real ctcli): {cmd}")


_guard = patch("subprocess.run", side_effect=no_real_subprocess)


def setUpModule():
    """No test may run the real ctcli: it would act with whatever login this machine has."""
    _guard.start()


def tearDownModule():
    _guard.stop()


class AgentLoopStatusTests(unittest.TestCase):
    def setUp(self):
        fake_anthropic = types.ModuleType("anthropic")
        with patch.dict(sys.modules, {"anthropic": fake_anthropic}):
            spec = importlib.util.spec_from_file_location("cathedral_computer_use_test", SCRIPT)
            self.agent = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.agent)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_loop(self, responses, max_turns=1, extra=()):
        calls = iter(responses)
        client = types.SimpleNamespace(
            beta=types.SimpleNamespace(
                messages=types.SimpleNamespace(create=lambda **_kwargs: next(calls))
            )
        )
        args = [
            "cathedral_computer_use.py", "--sandbox", "test-room", "--task", "Look at the desktop",
            "--max-turns", str(max_turns), "--out", self.tmp.name, *extra,
        ]
        with patch.object(self.agent, "Room", FakeRoom), patch.object(
            self.agent.anthropic, "Anthropic", return_value=client, create=True
        ), patch.object(sys, "argv", args):
            try:
                code = self.agent.main()
            except Exception as exc:
                code = exc
        run_dir = next(Path(self.tmp.name).iterdir())
        return code, json.loads((run_dir / "receipts.json").read_text())

    def test_end_turn_is_complete(self):
        response = types.SimpleNamespace(stop_reason="end_turn", content=[])
        code, log = self.run_loop([response])
        self.assertEqual(code, 0)
        self.assertTrue(log["complete"])
        self.assertEqual(log["outcome"], "done (end_turn)")

    def test_max_tokens_is_incomplete(self):
        response = types.SimpleNamespace(stop_reason="max_tokens", content=[])
        code, log = self.run_loop([response])
        self.assertEqual(code, 1)
        self.assertFalse(log["complete"])
        self.assertEqual(log["outcome"], "incomplete (max_tokens)")

    def test_turn_limit_is_incomplete(self):
        action = types.SimpleNamespace(type="tool_use", id="call-1", name="wait", input={"duration": 0})
        response = types.SimpleNamespace(stop_reason="tool_use", content=[action])
        code, log = self.run_loop([response])
        self.assertEqual(code, 1)
        self.assertFalse(log["complete"])
        self.assertEqual(log["outcome"], "max turns reached")

    def test_computer_toolset_action_batch_then_end_turn(self):
        click = types.SimpleNamespace(
            type="tool_use", id="call-1", name="left_click", toolset_name="computer",
            input={"coordinate": [12, 34]},
        )
        screenshot = types.SimpleNamespace(
            type="tool_use", id="call-2", name="screenshot", toolset_name="computer", input={},
        )
        action = types.SimpleNamespace(stop_reason="tool_use", content=[click, screenshot])
        done = types.SimpleNamespace(stop_reason="end_turn", content=[])
        code, log = self.run_loop([action, done], max_turns=2)
        self.assertEqual(code, 0)
        self.assertTrue(log["complete"])
        self.assertEqual([item["request_id"] for item in log["execs"]], ["shot-0", "step-1"])
        # Default screenshots are 80 percent of the desktop, so the model's (12, 34) is desktop (15, 43).
        # A step clicks with no hold (#33).
        self.assertEqual(log["execs"][1]["argv"], ["mousemove", 15, 43, "click", "--delay", 0, 1])

    def tool(self, call_id, name, **inp):
        return types.SimpleNamespace(type="tool_use", id=call_id, name=name, toolset_name="computer", input=inp)

    def shots_written(self):
        run_dir = next(Path(self.tmp.name).iterdir())
        return sorted(f.name for f in run_dir.glob("step-*"))

    def test_a_click_is_one_exec_by_default(self):
        """One-call steps are the default: the click and its screenshot are one exec, the room's `step`."""
        turn = types.SimpleNamespace(stop_reason="tool_use", content=[self.tool("c1", "left_click", coordinate=[12, 34])])
        done = types.SimpleNamespace(stop_reason="end_turn", content=[])
        code, log = self.run_loop([turn, done], max_turns=2)
        self.assertEqual(code, 0)
        self.assertEqual([e["request_id"] for e in log["execs"]], ["shot-0", "step-1"])
        self.assertEqual(log["execs"][1]["settle"], "auto")
        self.assertEqual(self.shots_written(), ["step-000.jpg", "step-001.jpg"])

    def test_no_one_call_steps_keeps_two_execs(self):
        """--no-one-call-steps: the input, then a separate screenshot, as before (an image without `step`)."""
        turn = types.SimpleNamespace(stop_reason="tool_use", content=[self.tool("c1", "left_click", coordinate=[12, 34])])
        done = types.SimpleNamespace(stop_reason="end_turn", content=[])
        code, log = self.run_loop([turn, done], max_turns=2, extra=("--no-one-call-steps",))
        self.assertEqual(code, 0)
        self.assertEqual([e["request_id"] for e in log["execs"]], ["shot-0", "action-1", "shot-2"])
        self.assertEqual(self.shots_written(), ["step-000.jpg", "step-001.jpg"])

    def test_one_call_steps_fuses_the_click_and_its_screenshot(self):
        turn = types.SimpleNamespace(stop_reason="tool_use", content=[self.tool("c1", "left_click", coordinate=[12, 34])])
        done = types.SimpleNamespace(stop_reason="end_turn", content=[])
        code, log = self.run_loop([turn, done], max_turns=2, extra=("--settle-ms", "120"))
        self.assertEqual(code, 0)
        self.assertEqual([e["request_id"] for e in log["execs"]], ["shot-0", "step-1"])
        self.assertEqual(log["execs"][1]["argv"], ["mousemove", 15, 43, "click", "--delay", 0, 1])
        self.assertEqual(log["execs"][1]["settle"], "120")
        # The fused screenshot is kept on disk like any other: the first look plus the step.
        self.assertEqual(self.shots_written(), ["step-000.jpg", "step-001.jpg"])

    def test_one_call_steps_fuses_only_the_last_input_of_a_turn(self):
        turn = types.SimpleNamespace(stop_reason="tool_use", content=[
            self.tool("c1", "mouse_move", coordinate=[1, 2]), self.tool("c2", "type", text="hi")])
        done = types.SimpleNamespace(stop_reason="end_turn", content=[])
        code, log = self.run_loop([turn, done], max_turns=2, extra=())
        self.assertEqual(code, 0)
        self.assertEqual([e["request_id"] for e in log["execs"]], ["shot-0", "action-1", "step-2"])
        self.assertEqual(log["execs"][2]["argv"], ["type", "--delay", 12, "--", "hi"])

    def test_one_call_steps_leaves_actions_that_are_not_one_plain_input(self):
        """cursor_position reads xdotool's output and wait is no input: both keep the separate screenshot."""
        for name, inp, ids in (("cursor_position", {}, ["shot-0", "action-1", "shot-2"]), ("wait", {"duration": 0}, ["shot-0", "shot-1"])):
            with self.subTest(name=name):
                self.tmp.cleanup(); self.tmp = tempfile.TemporaryDirectory()
                turn = types.SimpleNamespace(stop_reason="tool_use", content=[self.tool("c1", name, **inp)])
                done = types.SimpleNamespace(stop_reason="end_turn", content=[])
                code, log = self.run_loop([turn, done], max_turns=2, extra=())
                self.assertEqual(code, 0)
                self.assertEqual([e["request_id"] for e in log["execs"]], ids)

    def test_input_then_screenshot_is_one_step(self):
        """The live run of 1 Dec: every turn ended in a screenshot, so no step ever fired. Now it does."""
        turn = types.SimpleNamespace(stop_reason="tool_use", content=[
            self.tool("c1", "left_click", coordinate=[12, 34]), self.tool("c2", "screenshot")])
        done = types.SimpleNamespace(stop_reason="end_turn", content=[])
        code, log = self.run_loop([turn, done], max_turns=2, extra=())
        self.assertEqual(code, 0)
        self.assertEqual([e["request_id"] for e in log["execs"]], ["shot-0", "step-1"])
        self.assertEqual(log["execs"][1]["settle"], "auto")
        self.assertEqual(self.shots_written(), ["step-000.jpg", "step-001.jpg"])

    def test_input_wait_screenshot_is_one_step_that_waits_as_asked(self):
        turn = types.SimpleNamespace(stop_reason="tool_use", content=[
            self.tool("c1", "left_click", coordinate=[12, 34]), self.tool("c2", "wait", duration=1),
            self.tool("c3", "wait", duration=0.5), self.tool("c4", "screenshot")])
        done = types.SimpleNamespace(stop_reason="end_turn", content=[])
        with patch.object(self.agent.time, "sleep") as sleep:
            code, log = self.run_loop([turn, done], max_turns=2, extra=())
        self.assertEqual(code, 0)
        self.assertEqual([e["request_id"] for e in log["execs"]], ["shot-0", "step-1"])
        self.assertEqual(log["execs"][1]["settle"], "1500")
        sleep.assert_not_called()  # the step waited; the agent does not wait again

    def test_input_then_wait_with_no_screenshot_is_one_step(self):
        turn = types.SimpleNamespace(stop_reason="tool_use", content=[
            self.tool("c1", "type", text="hi"), self.tool("c2", "wait", duration=2)])
        done = types.SimpleNamespace(stop_reason="end_turn", content=[])
        code, log = self.run_loop([turn, done], max_turns=2, extra=())
        self.assertEqual([e["request_id"] for e in log["execs"]], ["shot-0", "step-1"])
        self.assertEqual(log["execs"][1]["settle"], "2000")

    def test_turns_that_must_not_fuse(self):
        """A wait over step's 10 s cap, a screenshot before a wait, or another action after the input."""
        cases = (
            ([("left_click", {"coordinate": [12, 34]}), ("wait", {"duration": 11}), ("screenshot", {})],
             ["shot-0", "action-1", "shot-2"]),
            ([("left_click", {"coordinate": [12, 34]}), ("screenshot", {}), ("wait", {"duration": 1})],
             ["shot-0", "action-1", "shot-2", "shot-3"]),
            ([("left_click", {"coordinate": [12, 34]}), ("cursor_position", {}), ("screenshot", {})],
             ["shot-0", "action-1", "action-2", "shot-3"]),
        )
        for actions, ids in cases:
            with self.subTest(actions=[a for a, _ in actions]):
                self.tmp.cleanup(); self.tmp = tempfile.TemporaryDirectory()
                turn = types.SimpleNamespace(stop_reason="tool_use", content=[
                    self.tool(f"c{i}", name, **inp) for i, (name, inp) in enumerate(actions)])
                done = types.SimpleNamespace(stop_reason="end_turn", content=[])
                with patch.object(self.agent.time, "sleep"):
                    code, log = self.run_loop([turn, done], max_turns=2, extra=())
                self.assertEqual(code, 0)
                self.assertEqual([e["request_id"] for e in log["execs"]], ids)

    def failing_step_turn(self, rc, shot_fails_after=False):
        """A turn whose click step exits rc, through the real Room.step; returns the tool result the model
        gets next, the execs in order, and the sleeps the agent took."""
        agent = self.agent

        shots = []

        class StepFails(agent.Room):
            desktop, image = FakeRoom.desktop, FakeRoom.image  # shots in the format and size asked for

            def load_evidence(self, path):
                return False

            def exec(self, argv, timeout=40):
                argv = [str(a) for a in argv]
                failed = argv[0] == "step"
                self.receipts.append({"request_id": f"r-{len(self.receipts)}", "argv": argv, "rc": rc if failed else 0})
                if failed:
                    raise agent.ExecError(rc, "step: failed")
                if shot_fails_after and "step" in [e["argv"][0] for e in self.receipts]:
                    self.receipts[-1]["rc"] = 1
                    raise agent.ExecError(1, "shot: capture failed")
                shots.append(self.image())
                return shots[-1] + "\n"

        seen, sleeps = {}, []

        def create(**kwargs):
            seen.setdefault("calls", []).append(list(kwargs["messages"]))  # a copy: the loop keeps appending
            return next(calls)
        turn = types.SimpleNamespace(stop_reason="tool_use", content=[self.tool("c1", "left_click", coordinate=[1, 1])])
        done = types.SimpleNamespace(stop_reason="end_turn", content=[])
        calls = iter([turn, done])
        client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=types.SimpleNamespace(create=create)))
        args = ["cathedral_computer_use.py", "--sandbox", "r", "--task", "t", "--max-turns", "2", "--out", self.tmp.name]
        with patch.object(self.agent, "Room", StepFails), patch.object(
            self.agent.anthropic, "Anthropic", return_value=client, create=True
        ), patch.object(self.agent.time, "sleep", sleeps.append), patch.object(sys, "argv", args), patch("sys.stderr"):
            self.agent.main()
        run_dir = next(Path(self.tmp.name).iterdir())
        execs = [e["argv"][0] for e in json.loads((run_dir / "receipts.json").read_text())["execs"]]
        return seen["calls"][1][-1]["content"][0], execs, sleeps, shots

    def assert_fresh_screenshot(self, rc):
        """Any step failure but usage may come after the input was sent: never repeat it; wait 300 ms,
        take a fresh screenshot (no input) and show it to the model with the warning."""
        result, execs, sleeps, shots = self.failing_step_turn(rc)
        self.assertNotIn("is_error", result)
        self.assertEqual([c["type"] for c in result["content"]], ["text", "image"])
        self.assertEqual(result["content"][0]["text"], self.agent.UNKNOWN_INPUT)
        self.assertEqual(result["content"][1]["source"]["data"], shots[-1])
        self.assertEqual(execs, ["shot", "step", "shot"])  # the step once, then a shot with no input
        self.assertEqual(sleeps, [0.3])
        self.assertEqual(self.shots_written(), ["step-000.jpg", "step-001.jpg"])

    def test_step_exit_1_shows_a_fresh_screenshot(self):
        self.assert_fresh_screenshot(1)

    def test_step_exit_3_shows_a_fresh_screenshot(self):
        self.assert_fresh_screenshot(3)

    def test_step_exit_4_shows_a_fresh_screenshot(self):
        self.assert_fresh_screenshot(4)

    def test_a_failed_fresh_screenshot_still_carries_the_warning(self):
        result, execs, sleeps, _ = self.failing_step_turn(4, shot_fails_after=True)
        self.assertEqual([c["type"] for c in result["content"]], ["text"])
        text = result["content"][0]["text"]
        self.assertTrue(text.startswith(self.agent.UNKNOWN_INPUT), text)
        self.assertIn("shot: capture failed", text)
        self.assertEqual(execs, ["shot", "step", "shot"])  # the input is still not repeated
        self.assertEqual(sleeps, [0.3])
        self.assertEqual(self.shots_written(), ["step-000.jpg"])

    def test_step_usage_error_is_a_plain_error_with_no_screenshot(self):
        result, execs, sleeps, _ = self.failing_step_turn(2)
        self.assertTrue(result["is_error"])
        self.assertEqual([c["type"] for c in result["content"]], ["text"])
        self.assertIn("exec rc=2", result["content"][0]["text"])
        self.assertEqual(execs, ["shot", "step"])
        self.assertEqual(sleeps, [])
        self.assertEqual(self.shots_written(), ["step-000.jpg"])

    def test_settle_ms_out_of_range_is_refused(self):
        with self.assertRaises(SystemExit):
            self.run_loop([], extra=("--settle-ms", "20000"))

    def click_turn(self, extra=()):
        turn = types.SimpleNamespace(stop_reason="tool_use", content=[self.tool("c1", "left_click", coordinate=[12, 34])])
        done = types.SimpleNamespace(stop_reason="end_turn", content=[])
        code, log = self.run_loop([turn, done], max_turns=2, extra=extra)
        self.assertEqual(code, 0)
        return log["execs"][1]["settle"]

    def test_settle_is_auto_by_default(self):
        self.assertEqual(self.click_turn(), "auto")

    def test_settle_takes_a_fixed_wait(self):
        self.assertEqual(self.click_turn(("--settle", "0")), "0")

    def test_settle_takes_the_top_of_the_range(self):
        self.assertEqual(self.click_turn(("--settle", "10000")), "10000")

    def test_settle_ms_still_works(self):
        """Old commands keep working: --settle-ms is the fixed wait it always was."""
        self.assertEqual(self.click_turn(("--settle-ms", "250")), "250")

    def test_bad_settle_is_refused(self):
        for bad in ("10001", "-1", "fast", "", "1.5"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                self.run_loop([], extra=("--settle", bad))

    def test_old_step_without_auto_falls_back_to_a_fixed_wait(self):
        """A room whose step predates --settle auto refuses the flag before the input; the agent retries
        once with 300 ms and keeps that for the rest of the run."""
        room = self.agent.Room("r")
        calls = []

        def fake_exec(argv, timeout=40):
            calls.append(list(argv))
            if argv[2] == "auto":
                raise self.agent.ExecError(2, "step: --settle must be milliseconds, 0 to 10000")
            return PNG + "\n"

        room.exec = fake_exec
        with patch("sys.stderr"):
            self.assertEqual(room.step("click", 1), PNG)
            self.assertEqual(room.step("click", 1), PNG)
        self.assertEqual([c[:3] for c in calls], [["step", "--settle", "auto"], ["step", "--settle", "300"], ["step", "--settle", "300"]])

    def test_other_step_failures_are_not_retried(self):
        """The input is never sent twice: a failed step is followed only by a screenshot. Covers step's own
        3 and 4 and ctcli's 1 (error, possibly after the send), 125 (sent, answer unverified) and 130."""
        for rc in (1, 3, 4, 125, 130):
            with self.subTest(rc=rc):
                room = self.agent.Room("r")
                calls = []

                def fake_exec(argv, timeout=40):
                    calls.append(list(argv))
                    if argv[0] == "step":
                        raise self.agent.ExecError(rc, "the input may have been sent")
                    return PNG + "\n"

                room.exec = fake_exec
                with patch.object(self.agent.time, "sleep"), \
                        self.assertRaises(self.agent.InputMayHaveHappened) as caught:
                    room.step("click", 1)
                self.assertEqual([c[0] for c in calls], ["step", "shot"])
                self.assertEqual(caught.exception.b64, PNG)

    def test_a_usage_error_after_the_old_step_fallback_stays_an_error(self):
        room = self.agent.Room("r")

        def fake_exec(argv, timeout=40):
            raise self.agent.ExecError(2, "step: --settle must be auto or milliseconds, 0 to 10000")

        room.exec = fake_exec
        with patch("sys.stderr"), self.assertRaises(self.agent.ExecError):
            room.step("click", 1)

    def test_api_error_keeps_log_incomplete(self):
        def fail(**_kwargs):
            raise RuntimeError("model unavailable")

        client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=types.SimpleNamespace(create=fail)))
        args = ["cathedral_computer_use.py", "--sandbox", "test-room", "--task", "Look", "--out", self.tmp.name]
        with patch.object(self.agent, "Room", FakeRoom), patch.object(
            self.agent.anthropic, "Anthropic", return_value=client, create=True
        ), patch.object(sys, "argv", args):
            with self.assertRaisesRegex(RuntimeError, "model unavailable"):
                self.agent.main()
        run_dir = next(Path(self.tmp.name).iterdir())
        log = json.loads((run_dir / "receipts.json").read_text())
        self.assertFalse(log["complete"])
        self.assertIn("model unavailable", log["outcome"])

    def test_missing_api_key_keeps_log_incomplete(self):
        args = ["cathedral_computer_use.py", "--sandbox", "test-room", "--task", "Look", "--out", self.tmp.name]
        with patch.object(self.agent, "Room", FakeRoom), patch.object(
            self.agent.anthropic, "Anthropic", side_effect=RuntimeError("missing API key"), create=True
        ), patch.object(sys, "argv", args):
            with self.assertRaisesRegex(RuntimeError, "missing API key"):
                self.agent.main()
        run_dir = next(Path(self.tmp.name).iterdir())
        log = json.loads((run_dir / "receipts.json").read_text())
        self.assertFalse(log["complete"])
        self.assertIn("missing API key", log["outcome"])


class ExecRequestLogTests(unittest.TestCase):
    def setUp(self):
        fake_anthropic = types.ModuleType("anthropic")
        with patch.dict(sys.modules, {"anthropic": fake_anthropic}):
            spec = importlib.util.spec_from_file_location("cathedral_computer_use_exec_test", SCRIPT)
            self.agent = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.agent)

    def test_every_exec_is_sealed_and_needs_no_request_id(self):
        """ctcli 0.6.0+ seals by default and its sealed path prints no request id; it checks the receipt itself."""
        room = self.agent.Room("test-room")
        response = types.SimpleNamespace(returncode=0, stdout="ok", stderr="")
        with patch.object(self.agent.subprocess, "run", return_value=response) as run:
            self.assertEqual(room.exec(["true"]), "ok")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[:5], ["ctcli", "sandbox", "exec", "test-room", "--sealed"])
        self.assertLess(cmd.index("--sealed"), cmd.index("--"))
        self.assertIsNone(room.receipts[0]["request_id"])
        self.assertTrue(room.receipts[0]["sealed"])

    def test_a_ctcli_that_cannot_seal_stops_the_run(self):
        room = self.agent.Room("test-room")
        response = types.SimpleNamespace(returncode=2, stdout="", stderr="ctcli: error: unrecognized arguments: --sealed")
        with patch.object(self.agent.subprocess, "run", return_value=response):
            with self.assertRaises(self.agent.ExecError) as raised:
                room.exec(["true"])
        self.assertEqual(raised.exception.rc, 2)

    def test_settle_milliseconds_lose_leading_zeros(self):
        self.assertEqual(self.agent.settle_value("0300"), "300")
        self.assertEqual(self.agent.settle_value("08"), "8")
        self.assertEqual(self.agent.settle_value("auto"), "auto")
        for bad in ("10001", "-1", "3e2", ""):
            with self.assertRaises(self.agent.argparse.ArgumentTypeError):
                self.agent.settle_value(bad)

    def test_a_bad_wait_duration_is_not_fused_and_does_not_stop_the_turn(self):
        tu = lambda name, **inp: types.SimpleNamespace(name=name, input=inp)
        for bad in ("soon", None, [1]):
            with self.subTest(duration=bad):
                plan = self.agent.fuse_plan([tu("left_click"), tu("wait", duration=bad), tu("screenshot")], "auto")
                self.assertEqual(plan, (None, None))

    def test_evidence_is_kept_once_and_passed_to_every_exec(self):
        room = self.agent.Room("test-room")
        calls = []

        def run(cmd, **_kw):
            calls.append(cmd)
            return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")

        with patch.object(self.agent.subprocess, "run", side_effect=run):
            self.assertTrue(room.load_evidence("/tmp/ev.json"))
            room.exec(["true"])
            room.exec(["true"])
        self.assertEqual(calls[0], ["ctcli", "sandbox", "evidence", "test-room", "-o", "/tmp/ev.json", "--force"])
        for cmd in calls[1:]:
            self.assertEqual(cmd[cmd.index("--evidence") + 1], "/tmp/ev.json")
            self.assertLess(cmd.index("--evidence"), cmd.index("--"))
        self.assertEqual(len(calls), 3)  # one download, then two execs without downloading again

    def test_no_ctcli_is_a_failed_load_not_a_crash(self):
        room = self.agent.Room("test-room")
        with patch.object(self.agent.subprocess, "run", side_effect=FileNotFoundError("ctcli")), patch("sys.stderr"):
            self.assertFalse(room.load_evidence("/tmp/ev.json"))
        self.assertIsNone(room.evidence)

    def test_a_125_reloads_the_evidence_and_a_failed_load_drops_it(self):
        room = self.agent.Room("test-room")
        room.evidence = "/tmp/ev.json"
        answers = iter([types.SimpleNamespace(returncode=125, stdout="", stderr="unconfirmed"),
                        types.SimpleNamespace(returncode=1, stdout="", stderr="no evidence")])
        calls = []

        def run(cmd, **_kw):
            calls.append(cmd)
            return next(answers)

        with patch.object(self.agent.subprocess, "run", side_effect=run), patch("sys.stderr"):
            with self.assertRaises(self.agent.ExecError):
                room.exec(["true"])
        self.assertEqual(calls[1][:3], ["ctcli", "sandbox", "evidence"])
        self.assertIsNone(room.evidence)  # the reload failed, so later execs download it each time

    def test_logs_request_id_without_calling_it_a_receipt(self):
        room = self.agent.Room("test-room")
        response = types.SimpleNamespace(returncode=0, stdout="ok", stderr="ctcli: exec request id: exec-123\n")
        with patch.object(self.agent.subprocess, "run", return_value=response):
            self.assertEqual(room.exec(["true"]), "ok")
        self.assertEqual(room.receipts[0]["request_id"], "exec-123")


if __name__ == "__main__":
    unittest.main()


class ClickArgumentTests(unittest.TestCase):
    """A fused step drops xdotool's sleep after the last click; unfused input keeps the old arguments."""

    def setUp(self):
        with patch.dict(sys.modules, {"anthropic": types.ModuleType("anthropic")}):
            spec = importlib.util.spec_from_file_location("cathedral_computer_use_clicks", SCRIPT)
            self.agent = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.agent)

    def argv(self, name, fused, **inp):
        room = FakeRoom("r")
        self.agent.do_action(room, name, inp, [] if fused else None)
        return room.receipts[-1]["argv"]

    def test_fused_clicks_keep_the_gap_between_presses_and_drop_the_last_sleep(self):
        self.assertEqual(self.argv("left_click", True, coordinate=[1, 2]), ["mousemove", 1, 2, "click", "--delay", 0, 1])
        self.assertEqual(self.argv("double_click", True, coordinate=[1, 2]),
                         ["mousemove", 1, 2, "click", "--repeat", 1, "--delay", 80, 1, "click", "--delay", 0, 1])
        self.assertEqual(self.argv("triple_click", True)[-10:], ["click", "--repeat", 2, "--delay", 80, 1, "click", "--delay", 0, 1])
        self.assertEqual(self.argv("scroll", True, coordinate=[1, 2], scroll_direction="down", scroll_amount=3),
                         ["mousemove", 1, 2, "click", "--repeat", 2, "--delay", 40, 5, "click", "--delay", 0, 5])

    def test_unfused_input_is_unchanged(self):
        self.assertEqual(self.argv("left_click", False, coordinate=[1, 2]), ["mousemove", 1, 2, "click", 1])
        self.assertEqual(self.argv("double_click", False), ["click", "--repeat", 2, "--delay", 80, 1])
        self.assertEqual(self.argv("scroll", False, scroll_direction="up", scroll_amount=1), ["click", "--repeat", 1, "--delay", 40, 4])

    def test_zero_scroll_keeps_the_old_arguments(self):
        self.assertEqual(self.argv("scroll", True, scroll_direction="up", scroll_amount=0), ["click", "--repeat", 0, "--delay", 40, 4])


class JpegOptionTests(unittest.TestCase):
    """--jpeg Q: the room's shot and step get the flag, the model gets image/jpeg, the run keeps .jpg files."""

    def setUp(self):
        with patch.dict(sys.modules, {"anthropic": types.ModuleType("anthropic")}):
            spec = importlib.util.spec_from_file_location("cathedral_computer_use_jpeg", SCRIPT)
            self.agent = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.agent)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_room_passes_the_jpeg_flag_to_shot_and_step(self):
        room, seen = self.agent.Room("r"), []
        room.exec = lambda argv, **_: seen.append(argv) or "B64"
        room.shot_args = ["--jpeg", "70"]
        room.screenshot()
        room.step("click", 1)
        self.assertEqual(seen, [["shot", "--b64", "--jpeg", "70"], ["step", "--settle", "auto", "--jpeg", "70", "--", "click", 1]])

    def test_a_room_alone_sends_no_flags(self):
        room, seen = self.agent.Room("r"), []
        room.exec = lambda argv, **_: seen.append(argv) or "B64"
        room.screenshot()
        self.assertEqual(seen, [["shot", "--b64"]])

    def run_with(self, extra):
        sent = []
        done = types.SimpleNamespace(stop_reason="end_turn", content=[])
        client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=types.SimpleNamespace(
            create=lambda **kwargs: sent.append(kwargs) or done)))
        argv = ["cathedral_computer_use.py", "--sandbox", "r", "--task", "t", "--max-turns", "1", "--out", self.tmp.name, *extra]
        with patch.object(self.agent, "Room", FakeRoom), patch.object(self.agent.anthropic, "Anthropic", return_value=client, create=True), \
                patch.object(sys, "argv", argv):
            code = self.agent.main()
        return code, sent

    def test_model_gets_image_jpeg_and_the_run_keeps_jpg(self):
        code, sent = self.run_with(["--jpeg", "70"])
        self.assertEqual(code, 0)
        block = sent[0]["messages"][0]["content"][1]
        self.assertEqual(block["source"]["media_type"], "image/jpeg")
        run_dir = next(Path(self.tmp.name).iterdir())
        self.assertEqual(sorted(f.name for f in run_dir.glob("step-*")), ["step-000.jpg"])

    def test_bad_quality_is_refused(self):
        for q in ("0", "101"):
            with self.assertRaises(SystemExit):
                self.run_with(["--jpeg", q])


class SmallScreenshotTests(unittest.TestCase):
    """Default screenshots are JPEG 75 at 80 percent; the model's coordinates are mapped back to the desktop."""

    def setUp(self):
        with patch.dict(sys.modules, {"anthropic": types.ModuleType("anthropic")}):
            spec = importlib.util.spec_from_file_location("cathedral_computer_use_small", SCRIPT)
            self.agent = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.agent)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_with(self, extra, turns=()):
        sent, rooms = [], []

        class Captured(FakeRoom):
            def __init__(self, sandbox_id):
                super().__init__(sandbox_id)
                rooms.append(self)

        replies = iter([*turns, types.SimpleNamespace(stop_reason="end_turn", content=[])])
        client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=types.SimpleNamespace(
            create=lambda **kwargs: sent.append(kwargs) or next(replies))))
        argv = ["cathedral_computer_use.py", "--sandbox", "r", "--task", "t", "--max-turns", str(len(turns) + 1),
                "--out", self.tmp.name, *extra]
        with patch.object(self.agent, "Room", Captured), patch.object(self.agent.anthropic, "Anthropic", return_value=client, create=True), \
                patch.object(sys, "argv", argv):
            code = self.agent.main()
        return code, sent, rooms[0]

    def test_default_is_jpeg_75_at_80_percent(self):
        code, sent, room = self.run_with([])
        self.assertEqual(code, 0)
        self.assertEqual(room.shot_args, ["--jpeg", "75", "--scale", "80"])
        self.assertEqual(room.scale, 80)
        self.assertIn("Screenshots are 1024x640 pixels", sent[0]["system"])
        self.assertEqual(sent[0]["messages"][0]["content"][1]["source"]["media_type"], "image/jpeg")

    def test_png_at_full_size_is_the_old_behaviour(self):
        turn = types.SimpleNamespace(stop_reason="tool_use", content=[types.SimpleNamespace(
            type="tool_use", id="c1", name="left_click", toolset_name="computer", input={"coordinate": [12, 34]})])
        code, sent, room = self.run_with(["--png", "--scale", "100"], [turn])
        self.assertEqual(code, 0)
        self.assertEqual(room.shot_args, [])
        self.assertIn("Screenshots are 1280x800 pixels", sent[0]["system"])
        self.assertEqual(sent[0]["messages"][0]["content"][1]["source"]["media_type"], "image/png")
        self.assertEqual(room.receipts[1]["argv"], ["mousemove", 12, 34, "click", "--delay", 0, 1])

    def test_other_display_sizes_set_the_screenshot_size(self):
        with patch.object(FakeRoom, "desktop", (1920, 1080)):
            _, sent, _ = self.run_with(["--display", "1920x1080", "--scale", "50"])
        self.assertIn("Screenshots are 960x540 pixels", sent[0]["system"])

    def test_the_model_is_told_the_real_screenshot_size(self):
        """A desktop started with another --res: the prompt follows the screenshot, not --display."""
        with patch.object(FakeRoom, "desktop", (1920, 1080)):
            _, sent, _ = self.run_with([])
        self.assertIn("Screenshots are 1536x864 pixels", sent[0]["system"])

    def test_an_old_image_that_ignores_jpeg_fails_clearly(self):
        class OldShot(FakeRoom):
            def image(self):
                return png_header(1280, 800)  # shot before --jpeg/--scale: always a full PNG
        args = ["cathedral_computer_use.py", "--sandbox", "r", "--task", "t", "--max-turns", "1", "--out", self.tmp.name]
        client = types.SimpleNamespace(beta=types.SimpleNamespace(messages=types.SimpleNamespace(create=lambda **_: None)))
        with patch.object(self.agent, "Room", OldShot), patch.object(self.agent.anthropic, "Anthropic", return_value=client, create=True), \
                patch.object(sys, "argv", args):
            with self.assertRaisesRegex(RuntimeError, "is png, not jpg.*--png --scale 100"):
                self.agent.main()

    def test_an_old_png_image_that_ignores_scale_maps_clicks_by_the_real_size(self):
        """--png passes the format check on an image whose shot ignores --scale: full-size screenshots.
        The agent must read the desktop size and stop scaling clicks, not send (1000,700) to 1250,875."""
        err = io.StringIO()
        with patch.object(FakeRoom, "image", lambda self: png_header(1280, 800)), contextlib.redirect_stderr(err):
            code, sent, room = self.run_with(["--png"])
        self.assertEqual(code, 0)
        self.assertIn("Screenshots are 1280x800 pixels", sent[0]["system"])
        self.assertEqual(room.scale, 100)
        self.assertIn(["getdisplaygeometry"], [r["argv"] for r in room.receipts])
        self.assertEqual(self.agent.to_desktop(room, 1000), 1000)
        self.assertIn("mapped at 100 percent", err.getvalue())

    def test_a_desktop_at_another_size_keeps_the_scale_ratio(self):
        """shot honours --scale, so the real ratio is --scale: the read must not change the mapping."""
        with patch.object(FakeRoom, "desktop", (1600, 1000)):
            _, sent, room = self.run_with([])
        self.assertIn("Screenshots are 1280x800 pixels", sent[0]["system"])
        self.assertAlmostEqual(room.scale, 80)
        self.assertEqual(self.agent.to_desktop(room, 1279), 1599)

    def test_the_expected_size_needs_no_extra_exec(self):
        _, _, room = self.run_with([])
        self.assertNotIn(["getdisplaygeometry"], [r["argv"] for r in room.receipts])

    def test_sides_at_different_scales_stop_the_run(self):
        with patch.object(FakeRoom, "image", lambda self: png_header(1280, 600)):
            with self.assertRaisesRegex(RuntimeError, "not one scale"):
                self.run_with(["--png"])

    def test_image_info_reads_png_and_jpeg_headers(self):
        self.assertEqual(self.agent.image_info(base64.b64decode(png_header(1280, 800))), ("png", 1280, 800))
        self.assertEqual(self.agent.image_info(base64.b64decode(jpeg_header(1024, 640))), ("jpeg", 1024, 640))
        self.assertIsNone(self.agent.image_info(b"not an image"))

    def test_bad_values_are_refused(self):
        for extra in (["--scale", "0"], ["--scale", "101"], ["--png", "--jpeg", "70"], ["--display", "big"]):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                self.run_with(extra)

    def argv(self, name, **inp):
        room = FakeRoom("r")
        room.scale = 80
        self.agent.do_action(room, name, inp, [])
        return room.receipts[-1]["argv"]

    def test_coordinates_are_mapped_back_to_the_desktop(self):
        self.assertEqual(self.argv("left_click", coordinate=[1023, 639])[:3], ["mousemove", 1279, 799])
        self.assertEqual(self.argv("mouse_move", coordinate=[0, 0]), ["mousemove", 0, 0])
        self.assertEqual(self.argv("left_click_drag", start_coordinate=[100, 200], coordinate=[400, 300]),
                         ["mousemove", 125, 250, "mousedown", 1, "mousemove", "--sync", 500, 375, "mouseup", 1])
        self.assertEqual(self.argv("scroll", coordinate=[8, 8], scroll_direction="down", scroll_amount=1)[:3], ["mousemove", 10, 10])

    def test_cursor_position_is_reported_in_screenshot_pixels(self):
        room = FakeRoom("r")
        room.scale = 80
        self.assertEqual(self.agent.do_action(room, "cursor_position", {}), "X=4, Y=5")  # desktop (5, 6)
