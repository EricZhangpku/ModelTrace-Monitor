"""Release regressions. Uses only local fixtures, never the user's Docker or login."""

import csv
import hashlib
import io
import json
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from test_watch import Clock

import bridge
import control
import engine
import install
import monitor as m


class Release(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(m, "DATA", self.root / "新 data"))
        self.docker = self.enterContext(
            patch.object(engine, "docker", side_effect=AssertionError("offline only"))
        )
        m.initialize()
        self.names = ["gpt-one", "gpt-two"]
        self.auth = {"Authorization": "Bearer " + bridge.access}
        self.web = TestClient(bridge.app, headers=self.auth)

    def begin(self, names=None, **kwargs):
        return m.begin(123, 1, names or self.names, "xhigh", "mock", "test", **kwargs)

    def inspect(self, key):
        with m.db(True) as c:
            r = dict(c.execute("SELECT * FROM runs WHERE id=?", (key,)).fetchone())
            return m.coverage(c, r), [
                dict(j)
                for j in c.execute(
                    "SELECT * FROM jobs WHERE experiment=? ORDER BY rowid", (key,)
                )
            ]

    def test_legacy_schema_and_install(self):
        m.DATA = self.root / "old"
        m.DATA.mkdir()
        untouched = m.DATA / "monitor.sqlite"
        untouched.write_bytes(b"legacy")
        with closing(sqlite3.connect(m.DATA / m.DATABASE)) as c, c:
            c.execute(
                "CREATE TABLE runs(id TEXT PRIMARY KEY,project TEXT,created REAL,closed REAL,pid INTEGER,born REAL,models TEXT,effort TEXT,image TEXT,stage TEXT,exited REAL,note TEXT DEFAULT '',cli TEXT)"
            )
            c.execute(
                "INSERT INTO runs(id,project,models,stage) VALUES('old','legacy','[]','watching')"
            )
        m.initialize()
        m.initialize()
        run = bridge.state()["run"]
        self.assertIsNone(run["coverage"])
        self.assertEqual(run["stage"], "unconfirmed")
        self.begin()
        self.assertEqual(bridge.state("old")["run"]["stage"], "interrupted")
        self.assertEqual(untouched.read_bytes(), b"legacy")
        dest = self.root / "staged"
        install.stage(dest)
        for name in ("control.py", "probe/preflight.js", "vendor/data/legacy.json"):
            self.assertTrue((dest / name).is_file())
        for filename, _, expected in engine.BANKS.values():
            self.assertEqual(
                hashlib.sha256(
                    (dest / "vendor/data" / filename).read_bytes()
                ).hexdigest(),
                expected,
            )

    def test_short_initial_exit(self):
        names = ["gpt-" + str(i) for i in range(7)]
        t = Clock(120 / 3600)
        key = self.begin(names)
        calls = []

        def sample(name, kind, r, stop):
            for i in range(3):
                if stop():
                    raise m.ProbeError("rollout_ended")
                calls.append((name, kind))
                t.wait(40)

        m.series(key, names, t, sample, lambda: t.now)
        c, rows = self.inspect(key)
        self.assertEqual(len(calls), 3)
        self.assertEqual([j["phase"] for j in rows], ["initial"])
        self.assertEqual(c[names[1]]["fingerprint"]["baseline"], "missing")
        self.assertEqual(c[names[0]]["fingerprint"]["missed"], 0)

    def test_fingerprint_only_long(self):
        t = Clock(4)
        key = self.begin()
        m.series(key, self.names, t, lambda *a: None, lambda: t.now)
        counts, rows = self.inspect(key)
        self.assertEqual({j["kind"] for j in rows}, {"fingerprint"})
        self.assertEqual(len(rows), 10)
        self.assertEqual(counts["gpt-one"]["fingerprint"]["planned"], 3)

    def test_coverage_sleep_and_failure(self):
        t = Clock(9)
        key = self.begin()

        def probe(name, kind, *args):
            if not t.now:
                t.now = 6 * 3600 + 180
            elif t.now == 7 * 3600 and name == "gpt-two":
                raise m.ProbeError("short_sample")

        m.series(key, self.names, t, probe, lambda: t.now)
        stats, _ = self.inspect(key)
        self.assertEqual(stats["gpt-one"]["fingerprint"]["planned"], 8)
        self.assertEqual(stats["gpt-one"]["fingerprint"]["missed"], 6)
        self.assertEqual(stats["gpt-two"]["fingerprint"]["missed"], 7)
        m.report(key)
        self.assertEqual(
            json.loads((m.DATA / (key + ".json")).read_text(encoding="utf8"))["run"][
                "coverage"
            ],
            stats,
        )

    def test_cancel_no_exit_round(self):
        for mode in ("agent", "signal", "outcome"):
            with self.subTest(mode=mode):
                m.launch(123, mode)
                key = self.begin(request=mode)
                marker = self.root / "exit"
                ctl = control.Control(mode, marker if mode == "outcome" else None)
                t = Clock(48)

                def probe(*args):
                    if mode == "signal":
                        ctl.stop.set()
                    elif mode == "agent":
                        self.assertTrue(control.cancel(mode)["cancel_requested"])
                    else:
                        marker.write_text("130")
                    ctl.refresh()

                with self.assertRaises(m.Cancelled):
                    m.series(key, self.names, t, probe, lambda: t.now, control=ctl)
                rows = self.inspect(key)[1]
                self.assertEqual(
                    [(j["phase"], j["status"]) for j in rows],
                    [("initial", "cancelled")],
                )

    def test_exit_confirmation(self):
        m.launch(123, "test")
        path = self.root / "exit"
        ctl = control.Control("test", path)
        with self.assertRaisesRegex(m.Cancelled, "exit_unconfirmed"):
            ctl.confirm_exit(0)
        path.write_text("0")
        ctl.confirm_exit(0)
        with self.assertRaises(ValueError):
            control.Control("test", path)
        path.write_text("failed")
        with self.assertRaises(m.Cancelled):
            ctl.confirm_exit(0)

    def test_running_probe_cancel_targets_own_container_only(self):
        m.launch(123, "current")
        probe = engine.Probe("offline", "high")
        probe.control = control.Control("current")
        removed = threading.Event()

        def docker(*args, **kwargs):
            if args[0] == "run":
                Path(args[args.index("--cidfile") + 1]).write_text("a" * 64)
                control.cancel("current")
                self.assertTrue(removed.wait(5))
            else:
                self.assertEqual(args, ("rm", "-f", "a" * 64))
                removed.set()
            return subprocess.CompletedProcess([], 0, b"", b"")

        with (
            patch.object(engine, "docker", side_effect=docker),
            patch.object(engine, "login_volume", return_value="qa-vault"),
            probe.control.listen(),
            self.assertRaises(m.Cancelled),
        ):
            probe.container("sample", "gpt-test", "high", prompt="test")
        self.assertTrue(removed.is_set())

    def test_correlated_status(self):
        m.launch(123, "old")
        self.begin(request="old")
        m.launch(999, "new")
        self.assertEqual(control.status()["stage"], "starting")
        with m.db() as c:
            c.execute("UPDATE launches SET error='busy' WHERE id='new'")
        self.assertEqual(control.status("new")["stage"], "failed")
        self.assertEqual(control.status("old")["stage"], "initial")
        self.assertEqual(control.status("wrong")["stage"], "not_found")
        with patch.object(m, "alive", return_value=False):
            self.assertEqual(control.status("old")["stage"], "interrupted")
            self.assertEqual(bridge.state()["run"]["stage"], "interrupted")

    def test_auth_and_minimization(self):
        key = self.begin()
        m.record(
            key,
            self.names[0],
            "fingerprint",
            "initial",
            1,
            lambda r: r.update(samples=[dict(answer="private fixture")]),
        )
        client = TestClient(bridge.app)
        for path in [
            "/state",
            "/history",
            "/catalog",
            "/trend",
            "/overhead",
            "/export/json",
            "/export/csv",
        ]:
            self.assertEqual(client.get(path).status_code, 401)
        self.assertEqual(
            client.post("/export/json", data={"access": "wrong"}).status_code, 401
        )
        for path in ["/state", "/history"]:
            self.assertNotIn("private fixture", self.web.get(path).text)
        self.assertIn(
            "private fixture",
            client.post("/export/json", data={"access": bridge.access}).text,
        )
        self.assertNotIn(bridge.access, client.get("/").text)

    def test_damaged_import(self):
        logs = self.root / "logs"
        logs.mkdir()
        for i, body in enumerate(
            [
                "{",
                '{"type":"thread.started"}\n{',
                '{"type":"other"}',
                '{"type":"turn.completed"}',
            ]
        ):
            (logs / f"{i}.jsonl").write_text(body)
        with patch.object(m, "alive", side_effect=[True, False]):
            key = m.watch_job(
                123, 1, self.names, "high", "mock", "test", lambda *a: None, logs
            )
        r = bridge.state(key)["run"]
        self.assertEqual(r["stage"], "partial")
        self.assertIn("log_import_failed", r["note"])
        self.assertEqual(
            r["imports"],
            dict(found=4, imported=1, damaged=2, unrelated=1, unreadable=0),
        )
        self.assertEqual(self.web.get("/history?status=partial").json()["total"], 1)

    def test_trend_split_and_offline_replay(self):
        key = self.begin(["gpt-6.3-astra"])
        for bank in [None, "a" * 64, "b" * 64]:
            m.record(
                key,
                "gpt-6.3-astra",
                "fingerprint",
                "initial",
                1,
                lambda r: r.update(
                    verdict="match",
                    probability=0.99,
                    bank_sha256=bank,
                    samples=[
                        dict(
                            answer=" ".join(map(str, range(1, 321))), expected_count=320
                        )
                    ]
                    * 3,
                ),
            )
        pts = self.web.get("/trend").json()["points"]
        self.assertEqual({p["bank"] for p in pts}, {"legacy", "a" * 64, "b" * 64})
        previous = bridge.state(key, "previous")["jobs"][0]["result"]
        self.assertEqual(previous["verdict"], "unlisted")
        self.assertTrue(previous["replayed"])
        self.assertNotEqual(
            bridge.state(key, "current")["jobs"][0]["result"]["verdict"], "unlisted"
        )
        self.assertEqual(bridge.state(key)["jobs"][0]["result"]["probability"], 0.99)
        self.docker.assert_not_called()

    def test_preflight_errors(self):
        p = engine.Probe("offline", "xhigh")
        for msg in [
            "login_required",
            "model_unavailable",
            "effort_unavailable",
            "priority_default",
            "rate_limit",
            "quota_unknown",
            "private detail",
        ]:
            with (
                patch.object(p, "container", return_value=msg) as op,
                self.assertRaises(m.StopMonitoring) as exc,
            ):
                p.preflight(self.names)
            op.assert_called_once_with("metadata", "xhigh", *self.names)
            self.assertNotIn("private", str(exc.exception))

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_metadata_no_network(self):
        # Evaluate the actual metadata script against a fake stdio client.
        subprocess.run(
            ["node", "tests/metadata.js"], check=True, timeout=20, cwd=m.ROOT
        )

    def test_scheduler_168h_monitored_coverage(self):
        # Exercise a full week, including an overloaded week with skipped windows.
        for n, seconds in ((7, 200), (20, 200)):
            names = ["gpt-" + str(i) for i in range(n)]
            t = Clock(168)
            key = self.begin(names)

            def sample(name, kind, result, stopped):
                t.wait(seconds)

            m.series(key, names, t, sample, lambda: t.now)
            c, rows = self.inspect(key)
            for group in c.values():
                for typ, expected in [("fingerprint", 167)]:
                    checks = group[typ]
                    self.assertEqual(checks["planned"], expected)
                    self.assertEqual(checks["completed"] + checks["missed"], expected)
                    self.assertEqual(checks["missed"] == 0, n == 7)
            totals = [group["fingerprint"]["completed"] for group in c.values()]
            self.assertGreater(min(totals), 0)
            self.assertLessEqual(max(totals) - min(totals), 1)
            # The hour boundary is exclusive, including a finish at exactly 3600s.
            self.assertEqual(sum(totals), 7 * 167 if n == 7 else 17 * 166)
            for phase in ("initial", "final"):
                self.assertEqual(
                    [r["model"] for r in rows if r["phase"] == phase], names
                )
            periodic = [r for r in rows if r["phase"] == "periodic"]
            self.assertEqual(len(periodic), 7 * 167 if n == 7 else 18 * 166)
            for name in names:
                times = [r["due"] for r in periodic if r["model"] == name]
                self.assertTrue(all(y - x >= 3600 for x, y in zip(times, times[1:])))

    def test_rotates_after_truncated_sample_without_replay(self):
        names = ["gpt-a", "gpt-b", "gpt-c"]
        t = Clock(5)
        key = self.begin(names)
        starts = []

        def sample(name, kind, result, stopped):
            if not t.now or t.done():
                return
            starts.append((t.now, name))
            if name == "gpt-b" and t.now < 7200:
                t.wait(3600)
                stopped()  # First attempt was truncated before the next sample.
            elif name == "gpt-b" and t.now == 7200:
                t.wait(3600)  # A whole window spent on this model must yield.

        m.series(key, names, t, sample, lambda: t.now)
        self.assertEqual(
            starts[:4],
            [(3600, "gpt-a"), (3600, "gpt-b"), (7200, "gpt-b"), (10800, "gpt-c")],
        )
        self.assertEqual(len(starts), len(set(starts)))
        self.assertEqual(names, ["gpt-a", "gpt-b", "gpt-c"])

    def test_context_alerts_across_reports_and_batches(self):
        logs = self.root / "fixtures"
        logs.mkdir()
        tools = dict(
            type="additional_tools", tools=[dict(name="mcp__modeltrace-monitor__watch")]
        )

        def response(payload):
            return dict(type="response_item", payload=payload)

        cases = {
            "definition": [response(tools), response(tools)],
            "call": [
                response(
                    dict(type="function_call", namespace="mcp__modeltrace_monitor")
                )
            ],
            "exec": [
                dict(
                    type="item.completed",
                    item=dict(type="mcp_tool_call", server="modeltrace-monitor"),
                )
            ],
            "native": [
                dict(
                    type="event_msg",
                    payload=dict(
                        type="mcp_tool_call_begin",
                        invocation=dict(server="modeltrace_monitor"),
                    ),
                )
            ],
            "other": [
                response(
                    dict(
                        type="function_call",
                        name="mcp__modeltrace-monitor-extra__watch",
                        arguments="mcp__modeltrace-monitor__cancel",
                    )
                )
            ],
            "text": [response(dict(type="message", text="modeltrace-monitor"))],
        }
        for name, events in cases.items():
            (logs / (name + ".jsonl")).write_text(
                "\n".join(map(json.dumps, events)), encoding="utf8"
            )
        m.launch(123, "audit")
        key = self.begin(request="audit")
        self.assertEqual(m.import_logs(key, logs)["imported"], 6)
        # Even a successful run and a matching fingerprint must surface the alert.
        m.record(
            key,
            self.names[0],
            "fingerprint",
            "initial",
            1,
            lambda r: r.update(verdict="match", monitor_tool_visible=True),
        )
        with m.db() as c:
            c.execute("UPDATE runs SET stage='complete',closed=1 WHERE id=?", (key,))
        m.report(key)
        newer = self.begin()
        self.assertEqual(bridge.state(newer)["run"]["context_alerts"], 0)
        self.assertEqual(bridge.state(key)["run"]["context_alerts"], 4)
        self.assertEqual(bridge.state(key, "previous")["run"]["context_alerts"], 4)
        self.assertEqual(control.status("audit")["context_alerts"], 4)
        catalog = self.web.get("/catalog").json()["experiments"]
        self.assertEqual(
            {r["id"]: r["context_alerts"] for r in catalog}, {key: 4, newer: 0}
        )
        query = "?kind=context_alert&experiment=" + key
        rows = self.web.get("/history" + query).json()["jobs"]
        self.assertEqual(
            {r["result"]["task_id"] for r in rows},
            {x + ".jsonl" for x in ("definition", "call", "exec", "native")},
        )
        self.assertEqual(
            self.web.get("/history?kind=context_alert&experiment=" + newer).json()[
                "total"
            ],
            0,
        )
        self.assertEqual(len(self.web.get("/export/json" + query).json()), 4)
        text = self.web.get("/export/csv" + query).content.decode("utf-8-sig")
        self.assertEqual(
            [r["monitor_tool_visible"] for r in csv.DictReader(io.StringIO(text))],
            ["True"] * 4,
        )
        self.assertEqual(
            json.loads((m.DATA / (key + ".json")).read_text(encoding="utf8"))["run"][
                "context_alerts"
            ],
            4,
        )
        html = (m.DATA / (key + ".html")).read_text(encoding="utf8")
        self.assertIn("答题上下文需复核", html)
        self.assertIn("definition.jsonl", html)
        self.assertNotIn("other.jsonl", html)

    def test_cancelled_job_persists_no_import(self):
        for mode in ("control", "outcome"):
            marker = self.root / (mode + ".txt")
            m.launch(123, mode)
            ctl = control.Control(mode, marker)

            def cancel(*args):
                if mode == "control":
                    control.cancel(mode)
                else:
                    marker.write_text("130")
                ctl.refresh()

            with (
                patch.object(m, "alive", return_value=True),
                self.assertRaises(m.Cancelled),
                patch.object(m, "import_logs") as reader,
            ):
                m.watch_job(
                    123,
                    1,
                    self.names,
                    "high",
                    "mock",
                    "test",
                    cancel,
                    self.root,
                    request=mode,
                    control=ctl,
                )
            reader.assert_not_called()
            state = control.status(mode)
            self.assertEqual(state["stage"], "cancelled")
            self.assertFalse(control.cancel(mode)["cancel_requested"])
            record = json.loads(
                (m.DATA / (state["run_id"] + ".json")).read_text(encoding="utf-8")
            )
            self.assertEqual([j["phase"] for j in record["jobs"]], ["initial"])

    def test_launch_fails_closed(self):
        import argparse

        ctl = control.Control("test")
        args = argparse.Namespace(pid=123, born=1, models=self.names, effort="xhigh")
        m.launch(123, "test")
        with (
            patch.object(m, "identify", return_value=1),
            patch.object(engine, "image_id", return_value="offline"),
            patch.object(engine.Probe, "container", return_value="codex-cli 0.1.0"),
            patch.object(m, "watch_job") as job,
            self.assertRaises(m.StopMonitoring),
        ):
            bridge.start(args, ctl)
        job.assert_not_called()

    def test_retired_jobs_stay_private(self):
        key = self.begin()
        for kind in ("retired", "fingerprint"):
            m.record(
                key,
                self.names[0],
                kind,
                "initial",
                1,
                lambda r: r.update(samples=[{}] * 3, usage=dict(input_tokens=15)),
            )
        self.assertEqual(self.web.get("/catalog").json()["experiments"][0]["total"], 1)
        self.assertEqual(self.web.get("/history").json()["total"], 1)
        self.assertEqual(self.web.get("/overhead").json()["calls"], 3)
        self.assertEqual(self.web.get("/overhead").json()["input_tokens"], 15)
        self.assertEqual(len(self.web.get("/export/json").json()), 1)
        self.assertNotIn("retired", self.web.get("/export/csv").text)
        m.report(key)
        self.assertNotIn(
            "retired", (m.DATA / (key + ".json")).read_text(encoding="utf8")
        )
        self.assertEqual(len(self.inspect(key)[1]), 2)

    def test_pending_exit_file_only_allows_success(self):
        for status in ("0", "130"):
            m.launch(123, status)
            key = self.begin(request=status)
            path = self.root / ("job" + status)
            ctl = control.Control(status, path)
            clock = Clock(0.6)

            def finish(*args):
                if not path.exists():
                    clock.wait(2500)
                    path.write_text(status)

            if status == "0":
                m.series(key, self.names, clock, finish, lambda: clock.now, control=ctl)
                self.assertEqual(
                    [r["phase"] for r in self.inspect(key)[1]],
                    ["initial", "final", "final"],
                )
            else:
                with self.assertRaises(m.Cancelled):
                    m.series(
                        key, self.names, clock, finish, lambda: clock.now, control=ctl
                    )
                self.assertEqual(
                    [r["phase"] for r in self.inspect(key)[1]], ["initial"]
                )
