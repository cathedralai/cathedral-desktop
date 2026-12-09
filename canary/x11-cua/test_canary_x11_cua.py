"""Unit checks for the separate X11 + cua-driver canary image.

Reads repository files only: no Docker, no network.
"""
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[2]
CANARY_DIR = ROOT / "canary" / "x11-cua"
CANARY_DOCKERFILE = CANARY_DIR / "Dockerfile"
SMOKE_SCRIPT = CANARY_DIR / "smoke-x11-cua.sh"
README = CANARY_DIR / "README.md"

POOL_DIGEST = (
    "ghcr.io/cathedralai/cathedral-desktop"
    "@sha256:2bbb6194a63caba5448ff5d42bca369100aa77cc275725cef094cc4e53eca24c"
)
LIVE_DIGEST = (
    "ghcr.io/cathedralai/cathedral-desktop"
    "@sha256:20f01a7562ed9ec894dbb6fb8904ff92b64d9b6c810d5bd3307fa063c2e2ec72"
)
POOL_CMD = ["desktop-up", "--foreground", "--vnc-auth", "none", "--web-listen", "127.0.0.1"]
REQUIRED_PACKAGES = (
    "at-spi2-core",
    "dbus-x11",
    "libx11-6",
    "libxtst6",
    "libxi6",
    "libxrandr2",
    "libxfixes3",
    "libxkbcommon0",
)


def parse_instructions(path):
    """Return (INSTRUCTION, rest) tuples ignoring comments, blanks, and continuations."""
    out = []
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#") or line[:1].isspace():
            continue
        word, _, rest = line.partition(" ")
        out.append((word.upper(), rest.strip()))
    return out


def load_wording_module():
    spec = importlib.util.spec_from_file_location("test_wording", ROOT / "tee" / "test_wording.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class CanaryX11CuaTest(unittest.TestCase):
    def test_dockerfile_pins_pool_digest_and_preserves_cmd(self):
        steps = parse_instructions(CANARY_DOCKERFILE)
        froms = [rest for word, rest in steps if word == "FROM"]
        self.assertEqual(froms, [POOL_DIGEST])
        self.assertNotIn("ENTRYPOINT", [word for word, _ in steps])
        cmds = [json.loads(rest) for word, rest in steps if word == "CMD"]
        self.assertEqual(cmds, [POOL_CMD])

    def test_dockerfile_installs_runtime_packages_and_cua_driver(self):
        text = CANARY_DOCKERFILE.read_text()
        for pkg in REQUIRED_PACKAGES:
            self.assertRegex(text, rf"(?m)\b{re.escape(pkg)}\b", f"missing package {pkg}")
        self.assertIn("ARG CUA_DRIVER_BIN=", text)
        self.assertIn("COPY --chmod=755 ${CUA_DRIVER_BIN} /usr/local/bin/cua-driver", text)

    def test_pool_dockerfile_remains_untouched(self):
        steps = parse_instructions(ROOT / "pool" / "Dockerfile")
        self.assertEqual(
            steps,
            [
                ("FROM", LIVE_DIGEST),
                ("COPY", "--chmod=755 desktop/desktop-up /usr/local/bin/desktop-up"),
                ("CMD", json.dumps(POOL_CMD)),
            ],
        )

    def test_smoke_script_bash_syntax(self):
        res = subprocess.run(["bash", "-n", str(SMOKE_SCRIPT)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_readme_has_zero_wording_violations_and_no_em_dashes(self):
        wording = load_wording_module()
        hits = wording.find_violations("canary/x11-cua/README.md", README.read_text(), [], {})
        self.assertEqual(hits, [], f"banned wording hits in README: {hits}")
        for path in (CANARY_DOCKERFILE, SMOKE_SCRIPT, README, Path(__file__)):
            self.assertNotIn("\u2014", path.read_text(), f"em dash found in {path.name}")


if __name__ == "__main__":
    unittest.main()
