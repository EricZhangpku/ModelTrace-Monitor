"""Offline tests. No Docker daemon, Harbor installation or model service required."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import psutil
from fastapi.testclient import TestClient
import bridge
import engine
import monitor as m
from passive import passive


class Clock:
    def __init__(self, hours):
        self.ended = self
        self.now = 0
        self.end = hours * 3600
        self.exited_at = None
        self.past_cutoff = False

    def wait(self, seconds):
        self.now = min(self.now + seconds, self.end)
        if self.done():
            self.exited_at = time.time()
            self.past_cutoff = self.end > 1800

    def done(self):
        return self.now >= self.end


class WatchTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(patch.object(m, "DATA", self.root / "records"))
        self.docker = self.enterContext(
            patch.object(
                engine, "docker", side_effect=AssertionError("no external client")
            )
        )
        m.initialize()
        self.models = ["gpt-one", "gpt-two"]

    def begin(self):
        return m.begin(123, 10, self.models, "high", "fixture", "模拟实验")

    def rows(self):
        with m.db(True) as c:
            return [dict(r) for r in c.execute("SELECT * FROM jobs ORDER BY rowid")]

    def harbor(self):
        script = self.root / "harbor.py"
        script.write_text(
            "import time\nfrom pathlib import Path\nwhile not Path(__file__).with_name('exit').exists():time.sleep(.03)\n"
        )
        proc = subprocess.Popen([sys.executable, str(script), "run"])

        def finish():
            (self.root / "exit").touch()
            proc.wait(timeout=5)

        self.addCleanup(finish)
        return proc

    def test_models(self):
        self.assertEqual(m.models(self.models * 5), self.models)
        for invalid in [[], ["claude"], ["gpt-one", "--help"], ["gpt-one;echo"]]:
            with self.assertRaises(ValueError):
                m.models(invalid)

    def test_selection(self):
        proc = self.harbor()
        born = m.identify(proc.pid)
        self.assertIn({"pid": proc.pid, "born": born}, m.candidates())
        self.assertFalse(m.alive(proc.pid, born - 1))
        with self.assertRaises(ValueError):
            m.identify(proc.pid, born - 1)
        with self.assertRaises(ValueError):
            m.identify(0)
        with self.assertRaises(ValueError):
            m.identify(psutil.Process().pid)
        for argv in [
            ["python", "-m", "harbor", "run"],
            ["python", "harbor", "job", "run"],
        ]:
            p = Mock()
            p.name.return_value = "python3"
            p.cmdline.return_value = argv
            self.assertTrue(m.is_harbor(p))

    def test_lost_visibility(self):
        watch = m.Watch(999, 1)
        with patch.object(m, "alive", side_effect=psutil.AccessDenied(999)):
            watch.poll()
        with self.assertRaises(RuntimeError):
            watch.done()
        self.assertIsNone(watch.exited_at)

    def test_external_process_survives_watcher_crash(self):
        proc = self.harbor()
        born = m.identify(proc.pid)
        code = f"import monitor,time,threading; w=monitor.Watch({proc.pid},{born!r}); threading.Thread(target=w.poll,daemon=True).start(); print('ready',flush=True); time.sleep(10)"
        observer = subprocess.Popen(
            [sys.executable, "-B", "-c", code], cwd=m.ROOT, stdout=subprocess.PIPE
        )
        try:
            self.assertEqual(observer.stdout.readline().strip(), b"ready")
        finally:
            observer.kill()
            observer.wait(timeout=5)
            observer.stdout.close()
        self.assertTrue(m.alive(proc.pid, born))
        self.assertIsNone(proc.poll())

    def simulate_exit(self, lifetime, attach_at, lag=0):
        # Test the production PID watcher without sleeping or starting any clients.
        born = 1700000000.0
        now = born + attach_at
        watch = m.Watch(123, born)

        def wait(seconds):
            nonlocal now
            now += seconds + lag
            return False

        with (
            patch.object(m.time, "time", side_effect=lambda: now),
            patch.object(m, "alive", side_effect=lambda *args: now < born + lifetime),
            patch.object(watch.cancel, "wait", side_effect=wait),
        ):
            watch.poll()
        self.assertTrue(watch.done())
        return watch

    def check_final(self, watch, full):
        key = self.begin()
        calls = []

        def sample(model, kind, result, stopped):
            calls.append((model, kind))
            result["samples"] = [{}] * 3

        m.series(key, self.models, watch, sample)
        rows = [j for j in self.rows() if j["experiment"] == key]
        expected = [(name, "fingerprint") for name in self.models]
        last = expected if full else []
        self.assertEqual(calls, last)
        self.assertEqual([j["phase"] for j in rows], ["final"] * len(last))
        self.assertTrue(all(j["status"] == "done" for j in rows))
        with m.db(True) as c:
            note = c.execute("SELECT note FROM runs WHERE id=?", (key,)).fetchone()[0]
        self.assertEqual(note, "" if full else m.SHORT_RUN_NOTE)
        overhead = (
            TestClient(bridge.app, headers={"Authorization": "Bearer " + bridge.access})
            .get("/overhead", params={"experiment": key})
            .json()
        )
        self.assertEqual(overhead["calls"], 6 if full else 0)
        self.assertEqual(overhead["failures"], 0)

    def test_short_run_threshold(self):
        for seconds in (1799, 1800, 1801):
            with self.subTest(seconds=seconds):
                self.check_final(self.simulate_exit(seconds, 1798.75), seconds > 1800)

    def test_attach_after_cutoff_uses_harbor_start(self):
        self.check_final(self.simulate_exit(2402, 2400), True)

    def test_late_poll_cannot_trigger_extra_fingerprint(self):
        watch = self.simulate_exit(1799.9, 1799.7, lag=3)
        self.assertGreater(watch.exited_at - watch.born, 1800)
        self.check_final(watch, False)

    def test_slow_initial_round_does_not_extend_harbor_runtime(self):
        watch = Clock(0.01)
        now = 0

        def probe(*args):
            nonlocal now
            now += 2000
            watch.wait(2000)

        m.series(self.begin(), self.models, watch, probe, lambda: now)
        self.assertGreater(now, 1800)
        self.assertEqual(sum(j["phase"] == "initial" for j in self.rows()), 1)
        self.assertEqual(
            [j["kind"] for j in self.rows() if j["phase"] == "final"],
            [],
        )

    def test_short_run_still_reports_import_failure(self):
        proc = self.harbor()

        def probe(*args):
            if proc.poll() is None:
                (self.root / "exit").touch()
                proc.wait(timeout=5)

        key = m.watch_job(
            proc.pid,
            m.identify(proc.pid),
            self.models,
            "high",
            "mock",
            "test",
            probe,
            self.root / "missing",
        )
        run = json.loads((m.DATA / (key + ".json")).read_text(encoding="utf-8"))["run"]
        self.assertEqual(run["stage"], "partial")
        self.assertIn("log_import_failed", run["note"])
        self.assertIn(m.SHORT_RUN_NOTE, run["note"])

    def test_schedule_168h(self):
        clock = Clock(168)

        def sample(*args):
            clock.now += 47

        m.series(self.begin(), self.models, clock, sample, lambda: clock.now)
        for name in self.models:
            rows = [j for j in self.rows() if j["model"] == name]
            self.assertEqual(sum(j["kind"] == "fingerprint" for j in rows), 169)
            anchor = rows[0]["due"]
            for kind, step in [("fingerprint", 1)]:
                times = [
                    j["due"] - anchor
                    for j in rows
                    if j["phase"] == "periodic" and j["kind"] == kind
                ]
                self.assertEqual(times, [3600 * i for i in range(step, 168, step)])
            self.assertEqual([j["phase"] for j in rows][-1:], ["final"])

    def test_sleep_does_not_replay(self):
        clock = Clock(9)

        def delay(*args):
            if not clock.now:
                clock.now = 6 * 3600 + 180

        m.series(self.begin(), self.models, clock, delay, lambda: clock.now)
        rows = self.rows()
        self.assertEqual(
            [r["due"] - rows[0]["due"] for r in rows if r["phase"] == "periodic"],
            [25200] * 2 + [28800] * 2,
        )

    def test_attach_exit_final_then_read_only(self):
        proc = self.harbor()
        log = self.root / "logs" / "test.jsonl"
        log.parent.mkdir()
        payload = [
            {
                "type": "turn_context",
                "timestamp": "2026-01-01T00:00:00Z",
                "payload": {"model": "gpt-test", "effort": "high"},
            },
            {
                "type": "turn.completed",
                "usage": {"input_tokens": 1, "secret": "private"},
            },
            {
                "type": "item.completed",
                "item": {"type": "command_execution", "command": "private"},
            },
            {
                "type": "turn.completed",
                "timestamp": "2026-01-01T00:00:09Z",
                "usage": {"input_tokens": 3},
            },
        ]
        log.write_text("\n".join(map(json.dumps, payload)))
        before = log.stat().st_mtime_ns
        starts = []

        def sample(*args):
            starts.append(proc.poll())
            if len(starts) == 2:
                (self.root / "exit").touch()
                proc.wait(timeout=5)

        def parse(path):
            self.assertEqual(proc.poll(), 0)
            self.assertEqual(len(starts), 2)
            return passive(path)

        with patch.object(m, "passive", side_effect=parse) as reader:
            key = m.watch_job(
                proc.pid,
                m.identify(proc.pid),
                self.models,
                "xhigh",
                "offline",
                "demo",
                sample,
                log.parent,
            )
            reader.assert_called_once_with(log)
        self.assertEqual(starts, [None] * 2)
        final = [j for j in self.rows() if j["phase"] == "final"]
        self.assertEqual([j["kind"] for j in final], [])
        self.assertEqual(
            json.loads((m.DATA / (key + ".json")).read_text(encoding="utf-8"))["run"][
                "stage"
            ],
            "complete",
        )
        self.assertIn(
            "已跳过末轮指纹", (m.DATA / (key + ".html")).read_text(encoding="utf-8")
        )
        self.assertEqual(before, log.stat().st_mtime_ns)
        report = (m.DATA / (key + ".json")).read_text(encoding="utf-8")
        self.assertNotIn("private", report)
        stats = json.loads(report)["jobs"][-1]["result"]
        self.assertEqual(stats["tools"], 1)
        self.assertEqual(stats["rollout_duration_s"], 9)
        self.assertEqual(stats["usage"], {"input_tokens": 4})
        self.assertEqual(self.rows()[-1]["effort"], "high")
        self.assertTrue((m.DATA / (key + ".html")).exists())

    def test_no_automatic_import(self):
        proc = self.harbor()

        def probe(*args):
            (self.root / "exit").touch()
            proc.wait(timeout=5)

        with patch.object(m, "import_logs") as reader:
            m.watch_job(
                proc.pid,
                m.identify(proc.pid),
                self.models,
                "high",
                "mock",
                "test",
                probe,
            )
            reader.assert_not_called()
        self.assertIn(len(self.rows()), (1, 2))

    def test_no_symlinks(self):
        outside = self.root / "private.jsonl"
        outside.write_text('{"type":"thread.started"}')
        logs = self.root / "input"
        logs.mkdir()
        try:
            (logs / "alias.jsonl").symlink_to(outside)
        except OSError:
            self.skipTest("symlink creation not available")
        m.import_logs(self.begin(), logs)
        self.assertFalse(self.rows())

    def test_subscription_error_stops_sampling(self):
        def refuse(*args):
            raise m.StopMonitoring("rate_limit")

        with self.assertRaises(m.StopMonitoring):
            m.series(self.begin(), self.models, Clock(8), refuse)
        self.assertEqual([r["status"] for r in self.rows()], ["failed"])

    def test_read_only_api_and_interrupt_recovery(self):
        old = self.begin()
        key = self.begin()
        m.record(
            key,
            "gpt-one",
            "fingerprint",
            "initial",
            1,
            lambda r: r.update(samples=[{"answer": "probe"}], verdict="unlisted"),
        )
        client = TestClient(
            bridge.app, headers={"Authorization": "Bearer " + bridge.access}
        )
        self.assertNotIn("answer", client.get("/state").text)
        self.assertEqual(
            client.get("/catalog").json()["experiments"][-1]["stage"], "interrupted"
        )
        self.assertEqual(
            client.get("/history", params={"experiment": old}).json()["total"], 0
        )
        self.assertEqual(client.get("/overhead").json()["calls"], 1)
        self.assertEqual(client.post("/state").status_code, 405)
        self.assertEqual(
            client.get("/state", headers={"host": "example.com"}).status_code, 400
        )
        self.assertEqual(client.get("/export/json").json()[0]["phase"], "initial")
        self.assertFalse((m.DATA / "monitor.sqlite").exists())


class ProbeTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(engine, "login_volume", return_value="qa-vault"))
        self.probe = engine.Probe("sha256:" + "a" * 64, "xhigh")
        self.docker = self.enterContext(patch.object(engine, "docker"))

    def test_container_boundary(self):
        self.docker.return_value = subprocess.CompletedProcess([], 0, b"ok", b"")
        for _ in range(3):
            self.probe.container("sample", "gpt-test", "high", prompt="dummy")
        self.assertEqual(self.docker.call_count, 3)
        for call in self.docker.call_args_list:
            args = call.args
            self.assertEqual(args[0], "run")
            for flag in [
                "--rm",
                "--read-only",
                "--pull=never",
                "--cap-drop=ALL",
                "--tmpfs",
            ]:
                self.assertIn(flag, args)
            self.assertEqual(
                [a for a in args if "type=" in a],
                ["type=volume,src=qa-vault,dst=/vault"],
            )
            self.assertNotIn("dummy", args)
            self.assertEqual(call.kwargs["input"], b"dummy")
            self.assertNotIn("-e", args)
            self.assertNotIn("--env", args)

    def test_auth_limit_and_infra(self):
        for code, stderr in [(41, b"secret"), (1, b"429 private"), (125, b"failure")]:
            self.docker.return_value = subprocess.CompletedProcess(
                [], code, b"", stderr
            )
            with self.assertRaises(m.StopMonitoring) as raised:
                self.probe.container("check")
            self.assertNotIn("secret", str(raised.exception))
        self.assertEqual(self.docker.call_count, 3)

    def test_reject_tool_use(self):
        events = '{"type":"item.completed","item":{"type":"mcp_tool_call"}}\n{"type":"turn.completed"}'
        with (
            patch.object(self.probe, "container", return_value=events),
            self.assertRaisesRegex(m.ProbeError, "tool"),
        ):
            self.probe.ask("gpt-test", "dummy", {})

    def test_no_general_task(self):
        with self.assertRaises(ValueError):
            self.probe("gpt-test", "rollout", {}, lambda: False)
        self.docker.assert_not_called()
