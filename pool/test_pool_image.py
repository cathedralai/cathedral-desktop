"""The CMD of each image this repo publishes (AB#894). Reads files only: no Docker, no network.

The root Dockerfile is the desktop the API runs today, with its tunnel CMD. pool/Dockerfile is the live
desktop pinned by digest, plus one layer with desktop-up, and its own CMD. The hotel matches a start's
argv exactly, so a changed CMD is a changed allowlist entry in cathedral-sandbox."""
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_CMD = ["desktop-up", "--tunnel", "--foreground"]
POOL_CMD = ["desktop-up", "--foreground", "--vnc-auth", "none", "--web-listen", "127.0.0.1"]
# cathedral-desktop 3a7bbe71 (publish run 45485629321): the API's live desktop and its allowlist entry.
LIVE = "ghcr.io/cathedralai/cathedral-desktop@sha256:20f01a7562ed9ec894dbb6fb8904ff92b64d9b6c810d5bd3307fa063c2e2ec72"
# pool/sway: Debian by digest (the product image's base) and the supervisor as the whole argv.
SWAY_BASE = "debian:trixie-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2"
SWAY_CMD = ["/usr/local/bin/desktop-supervisor"]


def instructions(path):
    """(INSTRUCTION, rest) per Dockerfile line, without comments, blanks or continuation lines."""
    out = []
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#") or line[:1].isspace():
            continue
        word, _, rest = line.partition(" ")
        out.append((word.upper(), rest.strip()))
    return out


class ImageCmdTest(unittest.TestCase):
    def test_desktop_image_keeps_its_tunnel_cmd(self):
        cmds = [rest for word, rest in instructions(ROOT / "Dockerfile") if word == "CMD"]
        self.assertEqual([json.loads(rest) for rest in cmds], [DESKTOP_CMD])

    def test_pool_image_is_the_live_digest_plus_desktop_up_and_a_cmd(self):
        # Nothing else: no RUN, ENV, ENTRYPOINT or second COPY, so the live layers and config stay as
        # they are and the one added layer is desktop-up.
        self.assertEqual(instructions(ROOT / "pool" / "Dockerfile"), [
            ("FROM", LIVE),
            ("COPY", "--chmod=755 desktop/desktop-up /usr/local/bin/desktop-up"),
            ("CMD", json.dumps(POOL_CMD)),
        ])

    def test_publish_builds_the_pool_variant_alone_from_main_only(self):
        workflow = (ROOT / ".github" / "workflows" / "publish-image.yml").read_text()
        # The desktop image is built as before, and never in a pool run.
        self.assertIn('--tag "$IMAGE:$GITHUB_SHA" --push .', workflow)
        self.assertEqual(workflow.count("if: inputs.target != 'pool' && inputs.target != 'pool-sway'"), 2)
        # The pool run: main only, one tag, the base read from pool/Dockerfile.
        self.assertIn("if: inputs.target == 'pool' && github.ref != 'refs/heads/main'", workflow)
        self.assertIn("if: inputs.target == 'pool' && github.ref == 'refs/heads/main'", workflow)
        self.assertIn('--file pool/Dockerfile --tag "$IMAGE:pool-$GITHUB_SHA" --push .', workflow)
        self.assertIn("sed -n 's/^FROM //p' pool/Dockerfile", workflow)
        # The registry check names both CMDs.
        self.assertIn(json.dumps(DESKTOP_CMD), workflow)
        self.assertIn(json.dumps(POOL_CMD), workflow)

    def test_sway_pool_image_cmd_is_the_supervisor_with_no_entrypoint(self):
        steps = instructions(ROOT / "pool" / "sway" / "Dockerfile")
        self.assertEqual(steps[0], ("FROM", SWAY_BASE))
        self.assertEqual([w for w, _ in steps].count("FROM"), 1)
        self.assertNotIn("ENTRYPOINT", [w for w, _ in steps])
        self.assertEqual([json.loads(rest) for w, rest in steps if w == "CMD"], [SWAY_CMD])
        self.assertIn(("COPY", "desktop-supervisor /usr/local/bin/"), steps)

    def test_publish_builds_the_sway_pool_variant_alone_from_main_only_and_pushes_the_tested_image(self):
        workflow = (ROOT / ".github" / "workflows" / "publish-image.yml").read_text()
        self.assertIn("options: [desktop, pool, pool-sway]", workflow)
        self.assertIn("if: inputs.target == 'pool-sway' && github.ref != 'refs/heads/main'", workflow)
        self.assertEqual(workflow.count("if: inputs.target == 'pool-sway' && github.ref == 'refs/heads/main'"), 2)
        build = workflow.index("docker build -t pool-sway:publish pool/sway")
        test = workflow.index("bash pool/sway/test-image.sh pool-sway:publish runsc")
        push = workflow.index('docker push "$tag"')
        self.assertLess(build, test)
        self.assertLess(test, push)
        self.assertIn('tag="$IMAGE:pool-sway-$GITHUB_SHA"', workflow)
        self.assertIn("null " + json.dumps(SWAY_CMD), workflow)


if __name__ == "__main__":
    unittest.main()
