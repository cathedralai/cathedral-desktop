"""desktop-link without a room: argument and precondition rules, and what the text must never contain.
Reads the script and runs it where /run/desktop/state does not exist, so it touches nothing. The room
behaviour (tunnel, VNC auth, idempotency, untouched display) is pool/test-desktop-link.sh in CI."""
from pathlib import Path
import subprocess
import unittest

SCRIPT = Path(__file__).resolve().parent / "desktop-link"


def run(*args, via_sh_c=False):
    cmd = ["sh", "-c", SCRIPT.read_text(), *args] if via_sh_c else ["sh", str(SCRIPT), *args]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30)


class DesktopLinkTest(unittest.TestCase):
    def test_is_posix_sh_and_executable(self):
        self.assertTrue(SCRIPT.read_text().startswith("#!/bin/sh\n"))
        self.assertTrue(SCRIPT.stat().st_mode & 0o111)
        self.assertEqual(subprocess.run(["sh", "-n", str(SCRIPT)]).returncode, 0)

    def test_no_em_dash_and_no_credentials_in_text(self):
        text = SCRIPT.read_text()
        self.assertNotIn(chr(0x2014), text)
        self.assertNotIn("api_key", text.lower())

    def test_bad_or_missing_room_id_exits_2(self):
        for args in (("bad id",), ("--room",), ("a;b",), ("--room", "x$(y)")):
            self.assertEqual(run(*args).returncode, 2, args)

    def test_sh_c_form_takes_the_id_as_dollar_zero(self):
        # No room here: the desktop is not ready, which is exit 3, so the id was accepted.
        self.assertEqual(run("sbx-1", via_sh_c=True).returncode, 3)
        self.assertEqual(run("bad id", via_sh_c=True).returncode, 2)

    def test_file_forms_accept_an_id(self):
        self.assertEqual(run("--room", "sbx-1").returncode, 3)
        self.assertEqual(run("sbx-1").returncode, 3)

    def test_not_ready_prints_no_secret_and_writes_nothing(self):
        done = run("sbx-1")
        self.assertEqual((done.returncode, done.stdout), (3, ""))
        self.assertEqual(done.stderr.strip(), "desktop-link: the desktop is not ready")


if __name__ == "__main__":
    unittest.main()
