"""The CMD of each image this repo publishes (AB#894). Reads files only: no Docker, no network.

The root Dockerfile is the desktop the API runs today, with its tunnel CMD. pool/Dockerfile is that image
by digest with only CMD changed. The hotel matches a start's argv exactly, so a changed CMD is a changed
allowlist entry in cathedral-sandbox."""
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_CMD = ["desktop-up", "--tunnel", "--foreground"]
POOL_CMD = ["desktop-up", "--foreground", "--vnc-auth", "none"]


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

    def test_pool_image_is_a_digest_with_only_cmd_changed(self):
        # No RUN, COPY, ENV, ENTRYPOINT or anything else: the same layers and config as BASE.
        self.assertEqual(instructions(ROOT / "pool" / "Dockerfile"),
                         [("ARG", "BASE"), ("FROM", "${BASE}"), ("CMD", json.dumps(POOL_CMD))])

    def test_publish_pushes_both_tags_and_builds_pool_from_a_digest(self):
        workflow = (ROOT / ".github" / "workflows" / "publish-image.yml").read_text()
        self.assertIn('--tag "$IMAGE:$GITHUB_SHA" --push .', workflow)
        self.assertIn('--file pool/Dockerfile --build-arg "BASE=$BASE" --tag "$IMAGE:$TAG" --push pool', workflow)
        # By default the base is the digest this run pushed; pool_base names an already published one.
        self.assertIn('echo "ref=$IMAGE@$digest" >> "$GITHUB_OUTPUT"', workflow)
        self.assertIn("BUILT: ${{ steps.desktop.outputs.ref }}", workflow)
        self.assertIn('BASE="$BUILT"; TAG="pool-$GITHUB_SHA"', workflow)
        self.assertIn('BASE="$IMAGE@$POOL_BASE"; TAG="pool-${POOL_BASE:7:12}"', workflow)
        # The registry check names both CMDs.
        self.assertIn(json.dumps(DESKTOP_CMD), workflow)
        self.assertIn(json.dumps(POOL_CMD), workflow)


if __name__ == "__main__":
    unittest.main()
