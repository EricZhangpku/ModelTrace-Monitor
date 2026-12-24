"""Account isolation checks. Only temporary profiles and simulated Docker calls."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import engine
import monitor


class Accounts(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.enterContext(
            patch.object(Path, "home", return_value=self.root / "Alice")
        )
        self.docker = self.enterContext(
            patch.object(
                engine,
                "docker",
                return_value=subprocess.CompletedProcess([], 0, b"ok", b""),
            )
        )

    def test_no_legacy_fallback(self):
        for op in ("check", "metadata", "sample"):
            with self.assertRaisesRegex(monitor.StopMonitoring, "login"):
                engine.Probe("offline", "high").container(op)
        self.docker.assert_not_called()
        self.assertFalse((engine.profile_root() / "login-id-v2").exists())

    def test_profile_stability_across_processes_and_data_dirs(self):
        import sys

        v = engine.login_volume(create=True)
        self.assertRegex(v, r"^modeltrace-gpt-v2-[a-f0-9]{32}$")
        with patch.dict(
            os.environ,
            {
                "MT_HOME": str(self.root / "history"),
                "USER": "other",
                "USERNAME": "other",
            },
        ):
            self.assertEqual(engine.login_volume(create=True), v)
        # Supply only a synthetic home. Run the resolver in a new interpreter.
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP"}
        }
        env.update(
            HOME=str(self.home.return_value), USERPROFILE=str(self.home.return_value)
        )
        out = subprocess.check_output(
            [sys.executable, "-B", "-c", "import engine;print(engine.login_volume())"],
            env=env,
            cwd=monitor.ROOT,
            text=True,
        )
        self.assertEqual(out.strip(), v)

    def test_distinct_users_all_operations_and_copied_id(self):
        mounts = []
        saved = None
        for user in ("Alice", "Bob"):
            self.home.return_value = self.root / user
            with patch.object(monitor, "DATA", self.root / "same-history"):
                if saved is not None:
                    (engine.profile_root() / "login-id-v2").write_bytes(saved)
                    (engine.profile_root() / "login-id-v2").chmod(0o600)
                for op in ("login", "check", "metadata", "sample"):
                    engine.Probe("offline", "xhigh").container(op, "gpt-test")
                    cmd = self.docker.call_args.args
                    source = cmd[cmd.index("--mount") + 1]
                    self.assertEqual(
                        source,
                        "type=volume,src=" + engine.login_volume() + ",dst=/vault",
                    )
                    self.assertNotIn("modeltrace-gpt-login-v1", source)
                    self.assertNotIn(user, source)
                mounts.append(source)
                saved = (engine.profile_root() / "login-id-v2").read_bytes()
        self.assertNotEqual(*mounts)

    def test_new_profile_at_same_path_has_new_id(self):
        first = engine.login_volume(create=True)
        (engine.profile_root() / "login-id-v2").unlink()
        self.assertNotEqual(first, engine.login_volume(create=True))

    def test_malformed_or_linked_profile_is_rejected(self):
        marker = engine.profile_root() / "login-id-v2"
        marker.write_bytes(b"../bad")
        marker.chmod(0o600)
        for op in ("login", "check"):
            with self.assertRaises(monitor.StopMonitoring):
                engine.Probe("offline", "high").container(op)
        marker.unlink()
        other = self.root / "other"
        other.write_bytes(b"f" * 32)
        other.chmod(0o600)
        os.link(other, marker)
        with self.assertRaises(monitor.StopMonitoring):
            engine.login_volume()
        self.docker.assert_not_called()

    def test_distinct_identities_at_same_path(self):
        engine.login_volume(create=True)
        with patch.object(engine, "user_identity", return_value="account-1"):
            first = engine.login_volume()
        with patch.object(engine, "user_identity", return_value="account-2"):
            self.assertNotEqual(first, engine.login_volume())

    @unittest.skipIf(os.name == "nt", "POSIX filesystem modes")
    def test_insecure_file_modes(self):
        engine.login_volume(create=True)
        marker = engine.profile_root() / "login-id-v2"
        marker.chmod(0o644)
        with self.assertRaises(monitor.StopMonitoring):
            engine.login_volume()
        marker.chmod(0o600)
        marker.parent.chmod(0o777)
        with self.assertRaises(monitor.StopMonitoring):
            engine.login_volume()
