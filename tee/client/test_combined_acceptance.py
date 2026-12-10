"""Runner acceptance/cleanup regressions; no SNP hardware or production launch."""
import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import signal
import tempfile
import time
import unittest
from unittest.mock import patch

import combined_check as runner


class AcceptanceTests(unittest.TestCase):
    def run_count(self, count, extra_hosts=0):
        def box(name, opts, verify, binary, tampered, launch=None, box_host=None, index=0):
            return {"box": name, "tampered": tampered, "ms": {"boot": 1} if launch else {},
                    "ok": True, "detail": "measurement refused" if tampered else ""}
        with tempfile.TemporaryDirectory() as tmp:
            binary = Path(tmp) / 'job'
            binary.write_bytes(b'fixture')
            output = Path(tmp) / 'result.json'
            args = ['--boxes', str(count), '--launch', 'unused', '--tampered-launch', 'unused',
                    '--measurement', 'ab' * 48, '--binary', str(binary), '--json-out', str(output)]
            for _ in range(extra_hosts):
                args += ['--box', 'unused']
            with patch.object(runner, 'check_box', side_effect=box), contextlib.redirect_stdout(io.StringIO()):
                rc = runner.main(args)
            return rc, json.loads(output.read_text())

    def test_one_boot_cannot_claim_ten_box_acceptance(self):
        rc, result = self.run_count(1)
        self.assertEqual(rc, 2)
        self.assertFalse(result['complete'])

    def test_nine_boots_plus_existing_host_are_incomplete(self):
        rc, result = self.run_count(9, extra_hosts=1)
        self.assertEqual(rc, 2)
        self.assertFalse(result['complete'])

    def test_ten_boots_and_measurement_refusal_complete(self):
        rc, result = self.run_count(10)
        self.assertEqual(rc, 0)
        self.assertTrue(result['complete'])

    def test_cleanup_after_shell_leader_exits(self):
        launched = runner.Launched('sleep 60 & echo CHILD:$!; exit 0')
        child = None
        try:
            line = launched.wait_for('CHILD:', time.monotonic() + 3)
            child = int(line.split(':')[1])
            self.assertEqual(launched.proc.wait(timeout=3), 0)
            launched.halt()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                status = Path(f'/proc/{child}/stat')
                if not status.exists() or status.read_text().split(') ', 1)[1].startswith('Z'):
                    break
                time.sleep(0.01)
            else:
                self.fail('background child survived halt after its leader exited')
            launched.halt()  # Idempotent: do not signal a later reused process group.
        finally:
            # Clean up even when running this regression against the old implementation. macOS answers
            # EPERM, not ESRCH, for a group whose members have all exited.
            try:
                runner.os.killpg(launched.proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            launched.proc.wait()
            launched.proc.stdout.close()


class DeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_connected_peer_never_sends_attest_times_out_and_closes(self):
        closed = asyncio.Event()

        async def peer(reader, writer):
            try:
                await reader.read()  # HELLO arrives, but we deliberately never answer.
            finally:
                writer.close()
                closed.set()

        server = await asyncio.start_server(peer, '127.0.0.1', 0)
        try:
            started = time.monotonic()
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(runner._attest_only('127.0.0.1', server.sockets[0].getsockname()[1],
                                                         timeout=0.05), 1)
            self.assertLess(time.monotonic() - started, 0.5)
            await asyncio.wait_for(closed.wait(), 1)
        finally:
            server.close()
            await server.wait_closed()

    async def test_connect_wait_is_inside_deadline(self):
        cancelled = asyncio.Event()

        async def stalled(*args):
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        started = time.monotonic()
        with patch.object(runner.asyncio, 'open_connection', side_effect=stalled):
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(runner._attest_only('unused', 1, timeout=0.05), 1)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertTrue(cancelled.is_set())

    async def test_valid_attest_exchange_still_returns_key_and_binding(self):
        from sealed_stream import read_frame, write_frame
        import base64

        async def peer(reader, writer):
            try:
                await read_frame(reader)
                write_frame(writer, json.dumps({'report': 'present', 'static': base64.urlsafe_b64encode(bytes(32)).decode().rstrip('='),
                                                'binding': 'binding'}).encode())
                await writer.drain()
            finally:
                writer.close()

        server = await asyncio.start_server(peer, '127.0.0.1', 0)
        try:
            result = await runner._attest_only('127.0.0.1', server.sockets[0].getsockname()[1])
            self.assertEqual(result, (bytes(32), 'binding'))
        finally:
            server.close()
            await server.wait_closed()


def wait_gone(pid: int, timeout: float = 5) -> bool:
    """True once pid has exited (or is a zombie), on Linux and macOS."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        stat = Path(f"/proc/{pid}/stat")
        if stat.exists() and stat.read_text().split(") ", 1)[1].startswith("Z"):
            return True
        time.sleep(0.02)
    return False


class SignalCleanupTests(unittest.TestCase):
    def test_halt_after_the_box_exited_on_its_own(self):
        """A box whose shell exits by itself leaves an unreaped leader; halt() must still return."""
        launched = runner.Launched("echo DONE")
        try:
            self.assertEqual(launched.wait_for("DONE", time.monotonic() + 5), "DONE")
            deadline = time.monotonic() + 5
            while launched.lines.get(timeout=5) is not None and time.monotonic() < deadline:
                pass
            time.sleep(0.2)  # the leader has exited; nothing has reaped it
            launched.halt()
            self.assertEqual(launched.proc.returncode, 0)
        finally:
            launched.proc.stdout.close()

    def test_launched_halts_its_box_when_setup_fails_after_popen(self):
        """Nothing outside holds the box until Launched() returns, so Launched() must halt it itself."""
        created = []
        real_popen = runner.subprocess.Popen

        def popen(*a, **k):
            created.append(real_popen(*a, **k))
            return created[-1]

        with patch.object(runner.subprocess, "Popen", side_effect=popen), \
                patch.object(runner.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            with self.assertRaisesRegex(RuntimeError, "can't start new thread"):
                runner.Launched("exec sleep 300")
        self.assertEqual(len(created), 1)
        try:
            self.assertIsNotNone(created[0].poll(), "box survived a failed Launched()")
        finally:
            if created[0].poll() is None:
                os.killpg(created[0].pid, signal.SIGKILL)
                created[0].wait()
            created[0].stdout.close()

    def test_a_signal_while_launching_halts_the_box_through_check_box(self):
        """The real check_box path: a signal after Popen and before check_box holds the box still halts it."""
        import subprocess
        import sys
        here = Path(__file__).resolve().parent
        # Two windows, each slowed so the signal lands in it. inside: Launched() is still setting up. after:
        # Launched() has returned and check_box has not stored the box yet. The deferral halts the box in both;
        # Launched's own cleanup is the backstop for "inside" only, so removing the deferral fails "after".
        slow = {
            "inside": (
                "start = threading.Thread.start\n"
                "def slow_start(self):\n"
                "    print(self._target.__self__.proc.pid, flush=True)\n"
                "    time.sleep(1)\n"
                "    start(self)\n"
                "threading.Thread.start = slow_start\n"
            ),
            "after": (
                "Real = r.Launched\n"
                "def slow_launched(cmd):\n"
                "    b = Real(cmd)\n"
                "    print(b.proc.pid, flush=True)\n"
                "    time.sleep(1)\n"
                "    return b\n"
                "r.Launched = slow_launched\n"
            ),
        }
        for window, hook in slow.items():
            script = (
                "import threading, time, types, combined_check as r\n"
                "r._exit_on_signals()\n"
                + hook +
                "a = types.SimpleNamespace(tls_port=18443, stream_port=18444, port_stride=0, boot_timeout=60,\n"
                "                          wait_desktop=False)\n"
                "r.check_box('b0', a, None, b'', False, launch='exec sleep 300')\n"
            )
            for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                with self.subTest(window=window, signum=signum):
                    proc = subprocess.Popen([sys.executable, "-c", script], cwd=here, stdout=subprocess.PIPE,
                                            text=True)
                    child = int(proc.stdout.readline())
                    try:
                        proc.send_signal(signum)
                        self.assertEqual(proc.wait(timeout=10), 128 + signum)
                        self.assertTrue(wait_gone(child), f"box survived signal {signum} ({window})")
                    finally:
                        try:
                            os.killpg(child, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                        proc.stdout.close()

    def test_a_signal_while_a_box_is_assigned_waits_until_it_is_held(self):
        """A signal inside Launched() used to leave box None, so the finally never halted it."""
        saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
        try:
            runner._exit_on_signals()
            box = None
            with self.assertRaises(SystemExit) as raised:
                with runner._signals_deferred():
                    runner.os.kill(runner.os.getpid(), signal.SIGTERM)
                    time.sleep(0.05)  # the handler has run by now, and only recorded the signal
                    box = "held"
            self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
            self.assertEqual(box, "held")
            self.assertIsNone(runner._deferred)
            with self.assertRaises(SystemExit):  # outside the window a signal still exits at once
                runner.os.kill(runner.os.getpid(), signal.SIGHUP)
                time.sleep(0.05)
        finally:
            for s, h in saved.items():
                signal.signal(s, h)

    def test_sigterm_sighup_and_sigint_halt_the_launched_box(self):
        import subprocess
        import sys
        here = Path(__file__).resolve().parent
        # The pid is printed inside the try: the test signals as soon as it reads the pid, and a signal
        # that landed between the print and the try skipped the halt (box survived signal 15 in CI).
        script = (
            "import time, combined_check as r\n"
            "r._exit_on_signals()\n"
            "b = r.Launched('exec sleep 300')\n"
            "try:\n"
            "    print(b.proc.pid, flush=True)\n"
            "    time.sleep(60)\n"
            "finally:\n"
            "    b.halt()\n"
        )
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            proc = subprocess.Popen([sys.executable, "-c", script], cwd=here, stdout=subprocess.PIPE, text=True)
            child = int(proc.stdout.readline())
            try:
                proc.send_signal(signum)
                self.assertEqual(proc.wait(timeout=10), 128 + signum)
                self.assertTrue(wait_gone(child), f"box survived signal {signum}")
            finally:
                try:
                    runner.os.killpg(child, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                proc.stdout.close()


if __name__ == '__main__':
    unittest.main()
