"""Unit tests for pool/sway waybar launcher buttons and default-off DESKTOP_PERSIST_PROFILE."""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

SWAY_DIR = Path(__file__).resolve().parent
WAYBAR_CONFIG = SWAY_DIR / "waybar" / "config"
WAYBAR_STYLE = SWAY_DIR / "waybar" / "style.css"
SWAY_CONF = SWAY_DIR / "sway.conf"
SUPERVISOR_PATH = SWAY_DIR / "desktop-supervisor"

BASE_CHROMIUM_FLAGS = [
    "--no-sandbox",
    "--ozone-platform=wayland",
    "--disable-dev-shm-usage",
    "--no-first-run",
    "--password-store=basic",
]


def load_supervisor():
    loader = importlib.machinery.SourceFileLoader("desktop_supervisor_mod", str(SUPERVISOR_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def expand_shell_command_argv(shell_cmd, bin_name, extra_env=None):
    """Execute a POSIX sh command with a stub binary in PATH and capture exact argv."""
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        out_file = td_path / "argv.json"
        stub = td_path / bin_name
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "with open(os.environ['CAPTURE_ARGV_FILE'], 'w') as f:\n"
            "    json.dump(sys.argv[1:], f)\n"
        )
        stub.chmod(0o755)
        env = {
            "PATH": f"{td}:/usr/bin:/bin",
            "CAPTURE_ARGV_FILE": str(out_file),
        }
        if extra_env:
            env.update(extra_env)
        # Wait for background jobs if the command ends with '&'.
        wrapped = f"{shell_cmd}\nwait\n"
        res = subprocess.run(["/bin/sh", "-c", wrapped], env=env, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise AssertionError(f"sh failed ({res.returncode}): {res.stderr}")
        return json.loads(out_file.read_text())


class WaybarConfigTest(unittest.TestCase):
    def test_waybar_config_is_valid_json_with_browser_and_terminal_launchers(self):
        cfg = json.loads(WAYBAR_CONFIG.read_text())
        self.assertIn("custom/browser", cfg["modules-left"])
        self.assertIn("custom/terminal", cfg["modules-left"])

        browser = cfg["custom/browser"]
        terminal = cfg["custom/terminal"]
        self.assertEqual(browser["format"], "Browser")
        self.assertEqual(terminal["format"], "Terminal")
        self.assertIn("chromium --no-sandbox --ozone-platform=wayland --disable-dev-shm-usage "
                      "--no-first-run --password-store=basic", browser["on-click"])
        self.assertEqual(terminal["on-click"], "foot &")

    def test_waybar_on_click_commands_pass_sh_syntax_check(self):
        cfg = json.loads(WAYBAR_CONFIG.read_text())
        for mod_name in ("custom/browser", "custom/terminal"):
            cmd = cfg[mod_name]["on-click"]
            res = subprocess.run(["/bin/sh", "-n", "-c", cmd], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"{mod_name} syntax error: {res.stderr}")

    def test_waybar_browser_command_default_off_and_persist_profile_argv(self):
        cfg = json.loads(WAYBAR_CONFIG.read_text())
        cmd = cfg["custom/browser"]["on-click"]

        argv_default = expand_shell_command_argv(cmd, "chromium")
        self.assertEqual(argv_default, BASE_CHROMIUM_FLAGS)

        argv_empty = expand_shell_command_argv(cmd, "chromium", {"DESKTOP_CHROMIUM_USER_DATA_DIR": ""})
        self.assertEqual(argv_empty, BASE_CHROMIUM_FLAGS)

        argv_persist = expand_shell_command_argv(
            cmd, "chromium", {"DESKTOP_CHROMIUM_USER_DATA_DIR": "/work/.config/chromium"}
        )
        self.assertEqual(argv_persist, BASE_CHROMIUM_FLAGS + ["--user-data-dir=/work/.config/chromium"])

    def test_waybar_style_styles_launcher_buttons(self):
        css = WAYBAR_STYLE.read_text()
        self.assertIn("#custom-browser", css)
        self.assertIn("#custom-terminal", css)


class SwayConfTest(unittest.TestCase):
    def _browser_command(self):
        for line in SWAY_CONF.read_text().splitlines():
            if line.startswith("set $browser "):
                return line[len("set $browser "):].strip()
        self.fail("set $browser not found in sway.conf")

    def test_sway_browser_command_passes_sh_syntax_and_expands_cleanly(self):
        cmd = self._browser_command()
        res = subprocess.run(["/bin/sh", "-n", "-c", cmd], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, f"sway $browser syntax error: {res.stderr}")

        self.assertEqual(expand_shell_command_argv(cmd, "chromium"), BASE_CHROMIUM_FLAGS)
        self.assertEqual(
            expand_shell_command_argv(cmd, "chromium", {"DESKTOP_CHROMIUM_USER_DATA_DIR": "/work/.config/chromium"}),
            BASE_CHROMIUM_FLAGS + ["--user-data-dir=/work/.config/chromium"],
        )


class SupervisorPersistProfileTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sup = load_supervisor()

    def test_persist_profile_is_default_off(self):
        for env in ({}, {"DESKTOP_PERSIST_PROFILE": ""}, {"DESKTOP_PERSIST_PROFILE": "0"},
                    {"DESKTOP_PERSIST_PROFILE": "false"}, {"DESKTOP_PERSIST_PROFILE": "true"}):
            self.assertFalse(self.sup.persist_profile_enabled(env), env)
            self.assertEqual(self.sup.chromium_extra_env(env), {})

    def test_persist_profile_enabled_sets_expected_env(self):
        env = {"DESKTOP_PERSIST_PROFILE": "1"}
        self.assertTrue(self.sup.persist_profile_enabled(env))
        self.assertEqual(
            self.sup.chromium_extra_env(env),
            {
                "DESKTOP_PERSIST_PROFILE": "1",
                "DESKTOP_CHROMIUM_USER_DATA_DIR": "/work/.config/chromium",
            },
        )

    def test_user_env_does_not_leak_profile_vars_by_default(self):
        env = self.sup.user_env()
        self.assertNotIn("DESKTOP_PERSIST_PROFILE", env)
        self.assertNotIn("DESKTOP_CHROMIUM_USER_DATA_DIR", env)

    def test_prepare_chromium_profile_creates_chowns_and_cleans_stale_singletons(self):
        with tempfile.TemporaryDirectory() as td:
            profile_dir = os.path.join(td, ".config", "chromium")
            os.makedirs(profile_dir, exist_ok=True)

            # Chromium creates broken symlinks for SingletonLock/SingletonSocket and a file for SingletonCookie.
            os.symlink("stale-host-99999", os.path.join(profile_dir, "SingletonLock"))
            os.symlink("/tmp/.org.chromium.Chromium.dead/SingletonSocket", os.path.join(profile_dir, "SingletonSocket"))
            Path(profile_dir, "SingletonCookie").write_text("123456")

            # Real user profile data must remain untouched.
            prefs = Path(profile_dir, "Local State")
            prefs.write_text('{"profile": {}}')

            fchown_calls = []

            def fake_fchown(fd, uid, gid):
                st = os.fstat(fd)
                fchown_calls.append((st.st_ino, uid, gid))

            removed = self.sup.prepare_chromium_profile(profile_dir=profile_dir, fchown=fake_fchown)
            self.assertEqual(set(removed), {"SingletonLock", "SingletonCookie", "SingletonSocket"})
            self.assertEqual(
                fchown_calls,
                [
                    (os.lstat(os.path.join(td, ".config")).st_ino, 10001, 10001),
                    (os.lstat(profile_dir).st_ino, 10001, 10001),
                ],
            )
            for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
                self.assertFalse(os.path.lexists(os.path.join(profile_dir, name)))
            self.assertTrue(prefs.exists())
            self.assertEqual(prefs.read_text(), '{"profile": {}}')

            # Second call with no stale files is idempotent and returns [].
            self.assertEqual(self.sup.prepare_chromium_profile(profile_dir=profile_dir, fchown=fake_fchown), [])

    def test_prepare_chromium_profile_creates_missing_dirs_with_0700(self):
        with tempfile.TemporaryDirectory() as td:
            profile_dir = os.path.join(td, ".config", "chromium")
            fchown_calls = []
            removed = self.sup.prepare_chromium_profile(
                profile_dir=profile_dir,
                fchown=lambda fd, u, g: fchown_calls.append((os.fstat(fd).st_ino, u, g)),
            )
            self.assertEqual(removed, [])
            self.assertTrue(os.path.isdir(profile_dir))
            self.assertEqual(stat.S_IMODE(os.lstat(profile_dir).st_mode), 0o700)
            self.assertEqual(
                fchown_calls,
                [
                    (os.lstat(os.path.join(td, ".config")).st_ino, 10001, 10001),
                    (os.lstat(profile_dir).st_ino, 10001, 10001),
                ],
            )

    def test_prepare_chromium_profile_refuses_symlinks_without_fchown(self):
        with tempfile.TemporaryDirectory() as td:
            outside = os.path.join(td, "outside_root_dir")
            os.makedirs(outside, exist_ok=True)
            victim_file = Path(outside, "SingletonLock")
            victim_file.write_text("do-not-delete")

            # Case 1: /work/.config is a symlink to an outside directory.
            work1 = os.path.join(td, "work1")
            os.makedirs(work1, exist_ok=True)
            os.symlink(outside, os.path.join(work1, ".config"))
            fchown_calls = []
            with self.assertRaises(OSError):
                self.sup.prepare_chromium_profile(
                    profile_dir=os.path.join(work1, ".config", "chromium"),
                    fchown=lambda fd, u, g: fchown_calls.append((fd, u, g)),
                )
            self.assertEqual(fchown_calls, [], "must never fchown through a symlinked .config")

            # Case 2: /work/.config/chromium is a symlink to an outside directory.
            work2 = os.path.join(td, "work2")
            os.makedirs(os.path.join(work2, ".config"), exist_ok=True)
            os.symlink(outside, os.path.join(work2, ".config", "chromium"))
            fchown_inodes = []
            with self.assertRaises(OSError):
                self.sup.prepare_chromium_profile(
                    profile_dir=os.path.join(work2, ".config", "chromium"),
                    fchown=lambda fd, u, g: fchown_inodes.append(os.fstat(fd).st_ino),
                )
            self.assertNotIn(os.lstat(outside).st_ino, fchown_inodes, "must never fchown symlink target")
            self.assertTrue(victim_file.exists(), "must never unlink files through symlinked chromium dir")

    def test_build_sway_env_catches_oserror_and_falls_back_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            outside = os.path.join(td, "outside")
            os.makedirs(outside, exist_ok=True)
            work = os.path.join(td, "work")
            os.makedirs(work, exist_ok=True)
            os.symlink(outside, os.path.join(work, ".config"))

            # Symlink triggers OSError; build_sway_env must not crash PID 1 and must not export user-data-dir.
            env = self.sup.build_sway_env(
                environ={"DESKTOP_PERSIST_PROFILE": "1"},
                profile_dir=os.path.join(work, ".config", "chromium"),
                fchown=lambda fd, u, g: None,
            )
            self.assertEqual(env["WLR_BACKENDS"], "headless")
            self.assertNotIn("DESKTOP_CHROMIUM_USER_DATA_DIR", env)

            # Missing /work root also falls back cleanly instead of raising OSError.
            env_missing = self.sup.build_sway_env(
                environ={"DESKTOP_PERSIST_PROFILE": "1"},
                profile_dir=os.path.join(td, "nonexistent-work", ".config", "chromium"),
                fchown=lambda fd, u, g: None,
            )
            self.assertNotIn("DESKTOP_CHROMIUM_USER_DATA_DIR", env_missing)

            # Valid directory exports DESKTOP_CHROMIUM_USER_DATA_DIR.
            good_work = os.path.join(td, "good_work")
            os.makedirs(good_work, exist_ok=True)
            good_profile = os.path.join(good_work, ".config", "chromium")
            env_ok = self.sup.build_sway_env(
                environ={"DESKTOP_PERSIST_PROFILE": "1"},
                profile_dir=good_profile,
                fchown=lambda fd, u, g: None,
            )
            self.assertEqual(env_ok["DESKTOP_CHROMIUM_USER_DATA_DIR"], good_profile)


if __name__ == "__main__":
    unittest.main()
