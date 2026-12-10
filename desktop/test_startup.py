"""Isolated startup tests: temporary files, owned processes and loopback servers only."""
import contextlib
import http.server
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import signal
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
loader = importlib.machinery.SourceFileLoader("desktop_supervise", str(HERE / "desktop-supervise"))
spec = importlib.util.spec_from_loader(loader.name, loader)
supervisor = importlib.util.module_from_spec(spec)
loader.exec_module(supervisor)


@contextlib.contextmanager
def server(handler):
    with socketserver.TCPServer(("127.0.0.1", 0), handler) as instance:
        thread = threading.Thread(target=instance.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield instance.server_address[1]
        finally:
            instance.shutdown()
            thread.join(timeout=2)


class Web(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"desktop page")

    def log_message(self, *_args):
        pass


class Rfb(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.sendall(b"RFB 003.")
        self.request.sendall(b"008\n")


class WrongService(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.sendall(b"not vnc")


class StartupTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.work = Path(self.temp.name)
        self.state = self.work / "state"
        self.processes = []
        self.old_handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}

    def tearDown(self):
        for sig, handler in self.old_handlers.items():
            signal.signal(sig, handler)
        for process in self.processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
        self.temp.cleanup()

    def child(self, script="import time; time.sleep(60)"):
        process = subprocess.Popen([sys.executable, "-c", script], start_new_session=True)
        self.processes.append(process)
        return process

    def link(self):
        url = "https://example.trycloudflare.com/#p=test-only"
        (self.work / "desktop.json").write_text(json.dumps({"url": url}))
        (self.work / "desktop-url.txt").write_text(url + "\n")

    def run_supervisor(self, pids, **kwargs):
        # Real signal/reap behavior with a shorter grace period for disposable children.
        shutdown = supervisor.shutdown
        with patch.object(supervisor, "shutdown", side_effect=lambda ps: shutdown(ps, grace=0.05)):
            return supervisor.supervise(pids, self.work, self.state, True,
                                        interval=0.005, startup_timeout=0.03, **kwargs)

    def test_readiness_requires_http_and_real_rfb_banner(self):
        with server(Web) as web, server(Rfb) as vnc:
            self.assertTrue(supervisor.local_ready(web, vnc))
        with server(Web) as web, server(WrongService) as vnc:
            self.assertFalse(supervisor.local_ready(web, vnc))

    def test_non_200_web_page_is_not_ready(self):
        class Missing(Web):
            def do_GET(self):
                self.send_error(404)
        with server(Missing) as web, server(Rfb) as vnc:
            self.assertFalse(supervisor.local_ready(web, vnc))

    def test_live_process_without_services_times_out_and_cleans_link(self):
        process = self.child()
        self.link()
        self.assertEqual(self.run_supervisor([process.pid], ready=lambda: False), 1)
        self.assertEqual(self.state.read_text(), "failed\n")
        self.assertFalse((self.work / "desktop.json").exists())
        self.assertFalse((self.work / "desktop-url.txt").exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(process.pid, 0)

    def test_missing_tunnel_url_still_reports_local_ready(self):
        # Image startup must keep X11 for /exec when the public tunnel is late.
        process = self.child()
        seen = []
        real_sleep = time.sleep
        stop_watch = {"armed": True}

        def sleep(seconds):
            text = self.state.read_text() if self.state.exists() else ""
            seen.append(text)
            if stop_watch["armed"] and text == "ready\n":
                stop_watch["armed"] = False  # shutdown's grace sleeps must not raise
                raise supervisor.Stopped()
            real_sleep(0.001)

        with patch.object(supervisor.time, "sleep", side_effect=sleep):
            self.assertEqual(self.run_supervisor([process.pid], ready=lambda: True), 0)
        self.assertIn("ready\n", seen)
        self.assertEqual(self.state.read_text(), "stopped\n")

    def test_mismatched_link_files_still_report_local_ready(self):
        process = self.child()
        self.link()
        (self.work / "desktop-url.txt").write_text("stale")
        seen = []
        real_sleep = time.sleep
        stop_watch = {"armed": True}

        def sleep(seconds):
            text = self.state.read_text() if self.state.exists() else ""
            seen.append(text)
            if stop_watch["armed"] and text == "ready\n":
                stop_watch["armed"] = False
                raise supervisor.Stopped()
            real_sleep(0.001)

        with patch.object(supervisor.time, "sleep", side_effect=sleep):
            self.assertEqual(self.run_supervisor([process.pid], ready=lambda: True), 0)
        self.assertIn("ready\n", seen)

    def test_exited_child_is_not_live_even_when_a_zombie(self):
        process = self.child("pass")
        deadline = time.monotonic() + 5
        while Path(f"/proc/{process.pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.005)
        self.assertFalse(supervisor.alive(process.pid))

    def test_shutdown_also_stops_a_child_before_setsid(self):
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.processes.append(process)
        supervisor.shutdown([process.pid], grace=0.05)
        with self.assertRaises(ProcessLookupError):
            os.kill(process.pid, 0)

    def test_child_exit_after_ready_fails_and_stops_siblings(self):
        first, sibling = self.child(), self.child()
        self.link()
        seen = []
        real_sleep = time.sleep
        def sleep(_seconds):
            seen.append(self.state.read_text())
            if first.poll() is None:
                os.kill(first.pid, signal.SIGKILL)
                first.wait(timeout=2)
            else:
                real_sleep(_seconds)
        with patch.object(supervisor.time, "sleep", side_effect=sleep):
            # Stub only the grace sleep, retaining real termination/reaping.
            self.assertEqual(self.run_supervisor([first.pid, sibling.pid], ready=lambda: True), 1)
        self.assertIn("ready\n", seen)
        self.assertEqual(self.state.read_text(), "failed\n")
        with self.assertRaises(ProcessLookupError):
            os.kill(sibling.pid, 0)

    def test_stop_clears_readiness_and_link(self):
        process = self.child()
        self.link()
        def stopped():
            raise supervisor.Stopped()
        self.assertEqual(self.run_supervisor([process.pid], ready=stopped), 0)
        self.assertEqual(self.state.read_text(), "stopped\n")
        self.assertFalse((self.work / "desktop.json").exists())

    def test_shell_launch_preserves_child_ownership_through_exec(self):
        source = (HERE / "desktop-up").read_text()
        launch = source[source.index("CHILDREN=()"):source.index("foreground_cleanup()")]
        # Execute only the actual launch helper, never the host-mutating desktop script.
        # `setsid "$@" &` forks first and the child calls setsid() a moment later, so the check waits
        # up to 2 s for the child to lead its own group instead of reading it once (it raced in CI).
        script = launch + '''\nlaunch sleep 60
exec "$1" -c '
import os, signal, sys, time
p = int(sys.argv[1])
for _ in range(200):
    if os.getpgid(p) == p:
        break
    time.sleep(0.01)
assert os.getpgid(p) == p, ("pgid", p, os.getpgid(p))
assert os.waitpid(p, os.WNOHANG) == (0, 0), "child exited early"
os.killpg(p, signal.SIGTERM)
os.waitpid(p, 0)
' "${CHILDREN[0]}"
'''
        subprocess.run(["bash", "-c", script, "test", sys.executable], check=True, timeout=5)

    def websockify_argv(self, *args, env=None):
        """The websockify argv desktop-up launches, from its own argument parsing and launch line.

        Runs only the parsing at the top of desktop-up and the one launch line, with launch() printing
        its argv into the log the line names (moved to a temporary file). Nothing is started."""
        source = (HERE / "desktop-up").read_text()
        head = source[:source.index('if [ "$SERVER" = tigervnc ] && ! command -v Xtigervnc')]
        lines = [line for line in source.splitlines() if "launch websockify" in line]
        self.assertEqual(len(lines), 1)
        log = self.work / "websockify.log"
        line = lines[0].replace("/run/desktop/websockify.log", str(log))
        script = head + "\nrunning() { return 1; }\nlaunch() { printf '%s\\n' \"$@\"; }\nWEB=/opt/desktop/web\n" + line + "\n"
        done = subprocess.run(["bash", "-c", script, "desktop-up", *args], env={**os.environ, **(env or {})},
                              capture_output=True, text=True, timeout=5)
        if done.returncode != 0:
            return done.returncode, done.stderr
        return 0, log.read_text().splitlines()

    def test_websockify_listens_on_every_address_by_default_as_before(self):
        self.assertEqual(self.websockify_argv(),
                         (0, ["websockify", "--web", "/opt/desktop/web", "6080", "localhost:5901"]))
        self.assertEqual(self.websockify_argv("--foreground", "--vnc-auth", "none"),
                         (0, ["websockify", "--web", "/opt/desktop/web", "6080", "localhost:5901"]))

    def test_web_listen_binds_websockify_to_that_address(self):
        pool = ["websockify", "--web", "/opt/desktop/web", "127.0.0.1:6080", "localhost:5901"]
        self.assertEqual(self.websockify_argv("--foreground", "--vnc-auth", "none", "--web-listen", "127.0.0.1"),
                         (0, pool))
        self.assertEqual(self.websockify_argv(env={"DESKTOP_WEB_LISTEN": "127.0.0.1"}), (0, pool))
        self.assertEqual(self.websockify_argv("--web-listen", "[::1]")[1][3], "[::1]:6080")
        for bad in ("127.0.0.1:80", "1.2.3.4;id", "a b", "$(id)"):
            code, err = self.websockify_argv("--web-listen", bad)
            self.assertEqual(code, 2, bad)
            self.assertIn("--web-listen must be an address", err)

    def parse_desktop_up(self, *args, env=None):
        """Parse desktop-up flags/env and return (returncode, dict-of-vars or stderr)."""
        source = (HERE / "desktop-up").read_text()
        head = source[:source.index('if [ "$SERVER" = tigervnc ] && ! command -v Xtigervnc')]
        script = (
            head
            + "\nprintf 'TUNNEL=%s\\nVNC_AUTH=%s\\nWEB_LISTEN=%s\\nWEB_SRC=%s\\n' "
              '"$TUNNEL" "$VNC_AUTH" "$WEB_LISTEN" "$WEB_SRC"\n'
        )
        done = subprocess.run(["bash", "-c", script, "desktop-up", *args], env={**os.environ, **(env or {})},
                              capture_output=True, text=True, timeout=5)
        if done.returncode != 0:
            return done.returncode, done.stderr
        return 0, dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)

    def test_desktop_no_tunnel_env_overrides_tunnel_cmd_and_binds_loopback(self):
        for val in ("1", "true", "TRUE", "yes", "YES"):
            code, vals = self.parse_desktop_up("--tunnel", "--foreground", env={"DESKTOP_NO_TUNNEL": val})
            self.assertEqual(code, 0, val)
            self.assertEqual(vals, {
                "TUNNEL": "0",
                "VNC_AUTH": "none",
                "WEB_LISTEN": "127.0.0.1",
                "WEB_SRC": "127.0.0.1:6080",
            }, val)
        pool = ["websockify", "--web", "/opt/desktop/web", "127.0.0.1:6080", "localhost:5901"]
        self.assertEqual(self.websockify_argv("--tunnel", "--foreground", env={"DESKTOP_NO_TUNNEL": "1"}), (0, pool))

    def test_desktop_no_tunnel_allows_explicit_vnc_auth_and_web_listen_overrides(self):
        code, vals = self.parse_desktop_up(
            "--tunnel", "--foreground", "--vnc-auth", "password", "--web-listen", "[::1]",
            env={"DESKTOP_NO_TUNNEL": "1"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(vals, {
            "TUNNEL": "0",
            "VNC_AUTH": "password",
            "WEB_LISTEN": "[::1]",
            "WEB_SRC": "[::1]:6080",
        })

    def test_no_tunnel_flag_disables_tunnel_and_default_keeps_tunnel_unchanged(self):
        code, vals = self.parse_desktop_up("--tunnel", "--no-tunnel", "--foreground")
        self.assertEqual(code, 0)
        self.assertEqual(vals["TUNNEL"], "0")
        self.assertEqual(vals["VNC_AUTH"], "none")
        self.assertEqual(vals["WEB_LISTEN"], "127.0.0.1")
        for off in ("", "0", "false"):
            code, vals = self.parse_desktop_up("--tunnel", "--foreground", env={"DESKTOP_NO_TUNNEL": off})
            self.assertEqual(code, 0, off)
            self.assertEqual(vals["TUNNEL"], "1", off)
            self.assertEqual(vals["VNC_AUTH"], "password", off)
            self.assertEqual(vals["WEB_LISTEN"], "", off)

    def test_sigterm_after_ready_stops_children_and_removes_link(self):
        self.link()
        harness = '''
import os, runpy, signal, subprocess, sys
from pathlib import Path
m=runpy.run_path(sys.argv[1])
p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'], start_new_session=True)
work=Path(sys.argv[2])
(work/'pid').write_text(str(p.pid))
signal.signal(signal.SIGTERM,m['stop'])
sys.exit(m['supervise']([p.pid],work,work/'state',True,ready=lambda:True,interval=0.01))
'''
        process = subprocess.Popen([sys.executable, "-c", harness,
                                    str(HERE / "desktop-supervise"), str(self.work)])
        self.processes.append(process)
        deadline = time.monotonic() + 5
        while not self.state.exists() or self.state.read_text() != "ready\n":
            self.assertIsNone(process.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        process.terminate()
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertEqual(self.state.read_text(), "stopped\n")
        self.assertFalse((self.work / "desktop.json").exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.work / "pid").read_text()), 0)


retry_loader = importlib.machinery.SourceFileLoader("desktop_tunnel_retry", str(HERE / "desktop-tunnel-retry"))
retry = importlib.util.module_from_spec(importlib.util.spec_from_loader(retry_loader.name, retry_loader))
retry_loader.exec_module(retry)


class TunnelRetryTest(unittest.TestCase):
    def test_late_link_keeps_retry_alive_until_its_cloudflared_exits(self):
        # The supervisor watches this process like a desktop child: returning right after the
        # link lands would fail the room (#70 review). It must live as long as cloudflared does.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "bin").mkdir()
            fake = tmp / "bin" / "cloudflared"
            fake.write_text("#!/bin/sh\necho 'INF https://late-room-1.trycloudflare.com'\nsleep 1\n")
            fake.chmod(0o755)
            env_path = f"{tmp / 'bin'}{os.pathsep}{os.environ['PATH']}"
            real_run = subprocess.run

            def no_pkill(cmd, *args, **kwargs):
                # Never pkill real cloudflared processes on the test host.
                if cmd[:1] == ["pkill"]:
                    return subprocess.CompletedProcess(cmd, 1)
                return real_run(cmd, *args, **kwargs)

            with patch.object(retry, "LOG", tmp / "cloudflared.log"), patch.object(retry, "WORK", tmp), \
                 patch.object(retry.subprocess, "run", side_effect=no_pkill), \
                 patch.dict(os.environ, {"PATH": env_path}), \
                 patch.object(sys, "argv", ["desktop-tunnel-retry", "pw", "room1", "1280x800", "x11vnc", "/usr/share/novnc"]):
                start = time.monotonic()
                self.assertEqual(retry.main(), 1)
                elapsed = time.monotonic() - start
            self.assertGreaterEqual(elapsed, 0.9)
            data = json.loads((tmp / "desktop.json").read_text())
            self.assertTrue(data["url"].startswith("https://late-room-1.trycloudflare.com/vnc.html#"))
            self.assertEqual((tmp / "desktop-url.txt").read_text().strip(), data["url"])


if __name__ == "__main__":
    unittest.main()
