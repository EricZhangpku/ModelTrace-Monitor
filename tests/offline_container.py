"""Opt-in integration test. No pulls, no login volume and no external network."""

import contextlib
import json
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bridge
import control
import engine
import monitor as m


def verify_volumes(ref):
    """Place synthetic markers in two temporary volumes on one Docker daemon."""
    label = "org.modeltrace.qa=" + uuid.uuid4().hex
    with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as clean:

        def mount(user, marker, write):
            with patch.object(Path, "home", return_value=Path(tmp) / user):
                vault = engine.login_volume(create=write)
            if write:
                engine.docker(
                    "volume",
                    "create",
                    "--label",
                    label,
                    vault,
                    check=True,
                    capture_output=True,
                )

                def remove():
                    owned = engine.docker(
                        "volume",
                        "ls",
                        "-q",
                        "--filter",
                        "label=" + label,
                        check=True,
                        capture_output=True,
                    )
                    if vault in owned.stdout.decode().splitlines():
                        engine.docker(
                            "volume", "rm", vault, check=True, capture_output=True
                        )

                clean.callback(remove)
            script = "set -eu; test ! -e /vault/auth.json; "
            script += (
                'test ! -e /vault/qa; printf %s "$1" > /vault/qa'
                if write
                else 'test "$(cat /vault/qa)" = "$1"'
            )
            engine.docker(
                "run",
                "--rm",
                "--pull=never",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--mount",
                f"type=volume,src={vault},dst=/vault",
                "--entrypoint",
                "/bin/sh",
                ref,
                "-c",
                script,
                "qa",
                marker,
                check=True,
                timeout=30,
            )
            return vault

        a = mount("alice", "alpha", True)
        b = mount("bob", "beta", True)
        assert a != b
        assert mount("alice", "alpha", False) == a
        assert mount("bob", "beta", False) == b
    print("PASS two private profiles, four disconnected volume checks, markers removed")


def run():
    ref = engine.image_id()
    verify_volumes(ref)
    docker = engine.docker
    replay = (m.ROOT / "tests/replay.js").read_text(encoding="utf-8")
    ids = set()
    calls = []

    def offline(*args, **kwargs):
        if args[0] == "image":
            assert args[1] == "inspect"
            return docker(*args, **kwargs)
        if args[0] == "rm":
            assert args[1] == "-f" and args[2] in ids
            return docker(*args, **kwargs)
        assert args[0] == "run" and "--pull=never" in args
        args = list(args)
        i = args.index("--mount")
        assert args[i + 1] == "type=volume,src=" + vault + ",dst=/vault"
        args[i : i + 2] = [
            "--tmpfs",
            "/vault:rw,nosuid,nodev,size=1m,mode=0700,uid=1000,gid=1000",
        ]
        assert not any(vault in x or "type=bind" in x for x in args)
        i = args.index(ref)
        assert args[i + 1] in ("sample", "check")
        command = [
            "run",
            "--network=none",
            *args[1:i],
            "--entrypoint",
            "/usr/local/bin/node",
            ref,
            "-e",
            replay,
            *args[i + 1 :],
        ]
        r = docker(*command, **kwargs)
        if r.returncode:
            raise AssertionError("offline replay failed with exit " + str(r.returncode))
        if args[i + 1] == "sample":
            match = re.search(rb"verified replay ([a-z0-9]+) 1", r.stderr)
            assert match and match[1] not in ids
            ids.add(match[1])
        calls.append(args[i + 1])
        return r

    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(m, "DATA", Path(tmp)),
        patch.object(Path, "home", return_value=Path(tmp)),
        patch.object(engine, "docker", side_effect=offline),
        patch.object(engine.Probe, "preflight", return_value=None),
    ):
        vault = engine.login_volume(create=True)
        m.initialize()
        fake = m.DATA / "harbor.py"
        fake.write_text("import sys;sys.stdin.readline()")
        logs = m.DATA / "logs"
        logs.mkdir()
        log = logs / "case.jsonl"
        log.write_text('{"type":"turn.completed","usage":{"input_tokens":9}}')
        for limit, expected in [(1800, 3), (0, 6)]:
            with (
                subprocess.Popen(
                    [sys.executable, str(fake), "run"], stdin=subprocess.PIPE
                ) as proc,
                patch.object(m, "SHORT_RUN_SECONDS", limit),
            ):

                def finish():
                    deadline = time.monotonic() + 150
                    while time.monotonic() < deadline and proc.poll() is None:
                        if (
                            bridge.state()["run"]
                            and bridge.state()["run"]["stage"] == "watching"
                        ):
                            proc.stdin.close()
                            return
                        time.sleep(0.1)

                worker = threading.Thread(target=finish, daemon=True)
                worker.start()
                old = len(ids)
                try:
                    argv = [
                        "bridge.py",
                        "start",
                        "--pid",
                        str(proc.pid),
                        "--no-web",
                        "--models",
                        "gpt-fixture",
                        "--logs",
                        str(logs),
                    ]
                    with patch.object(sys, "argv", argv):
                        bridge.main()
                finally:
                    if not proc.stdin.closed:
                        proc.stdin.close()
                    proc.wait(timeout=5)
                    worker.join(timeout=2)
                record = control.status()
                assert record["stage"] == "complete" and proc.returncode == 0
                report = json.loads(
                    (m.DATA / (record["run_id"] + ".json")).read_text(encoding="utf8")
                )
                assert report["jobs"][-1]["kind"] == "observed"
                assert report["run"]["imports"]["imported"] == 1
                assert len(ids) - old == expected
                for job in report["jobs"][:-1]:
                    assert job["status"] == "done"
                    assert job["result"]["usage"]["input_tokens"] == 30
                    assert job["kind"] == "fingerprint"
                print("PASS", expected, "fresh disconnected containers", flush=True)
        assert calls == ["check"] + ["sample"] * 3 + ["check"] + ["sample"] * 6


if __name__ == "__main__":
    run()
