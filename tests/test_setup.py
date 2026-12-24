import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import install


class Setup(unittest.TestCase):
    def test_absolute_uv(self):
        uv = install.find_uv()
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "插件 folder"
            with patch.dict(os.environ, {"UV": str(uv), "PATH": ""}):
                install.stage(target, install.find_uv())
            command = json.loads((target / ".mcp.json").read_text())["mcpServers"][
                "modeltrace-monitor"
            ]["command"]
            self.assertTrue(Path(command).is_absolute())
            result = subprocess.check_output(
                [command, "--version"], env=dict(os.environ, PATH="")
            )
            self.assertTrue(result.startswith(b"uv "))
            self.assertEqual(
                json.loads((install.ROOT / ".mcp.json").read_text())["mcpServers"][
                    "modeltrace-monitor"
                ]["command"],
                "uv",
            )

    def test_no_uv(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
            patch.dict(os.environ, {"UV": "", "PATH": ""}),
            patch.object(install.shutil, "which", return_value=None),
        ):
            with self.assertRaisesRegex(SystemExit, "Cannot run uv"):
                install.find_uv()

    def test_legacy_registration_blocks_before_install(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
            patch.dict(os.environ, {"CODEX_HOME": tmp + "/custom"}),
            patch.object(install.subprocess, "run") as run,
            patch("sys.argv", ["install.py"]),
        ):
            for folder, section in (
                (".codex", 'plugins."modeltrace-monitor@modeltrace-local"'),
                ("custom", "mcp_servers.modeltrace_monitor"),
            ):
                cfg = Path(tmp) / folder / "config.toml"
                cfg.parent.mkdir()
                active = "[" + section + "]\nenabled = true\n"
                cfg.write_text(active)
                with self.assertRaisesRegex(SystemExit, "registration found"):
                    install.main()
                self.assertEqual(cfg.read_text(), active)
                cfg.write_text(active.replace("true", "false"))
            install.check_upgrade()
            self.assertFalse((Path(tmp) / ".modeltrace-monitor").exists())
            run.assert_not_called()

    def test_legacy_marketplace_unchanged(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
            patch.dict(os.environ, {"CODEX_HOME": tmp + "/runner"}),
            patch.object(install.shutil, "which", return_value="codex"),
            patch.object(install, "find_uv", return_value=Path(tmp) / "uv"),
            patch.object(install.subprocess, "run") as run,
            patch("sys.argv", ["install.py"]),
        ):
            root = Path(tmp) / ".modeltrace-monitor"
            old = root / "marketplace/bridge.py"
            old.parent.mkdir(parents=True)
            old.write_text("old")
            install.main()
            self.assertEqual(old.read_text(), "old")
            for rel in ("LICENSE", "vendor/LICENSE", "bridge.py", "engine.py"):
                self.assertTrue((root / "controller-marketplace-v2" / rel).is_file())
            for call in run.call_args_list:
                self.assertEqual(
                    Path(call.kwargs["env"]["CODEX_HOME"]),
                    (root / "controller").resolve(),
                )

    def test_check_only_does_not_install(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
            patch.dict(os.environ, {"CODEX_HOME": tmp + "/runner"}),
            patch("sys.argv", ["install.py", "--check-upgrade"]),
            patch.object(install.subprocess, "run") as run,
        ):
            install.main()
            run.assert_not_called()
            self.assertFalse(list(Path(tmp).iterdir()))
