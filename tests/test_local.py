import os, tempfile, unittest, json, threading, time, asyncio, sys
from unittest.mock import patch

tmp = tempfile.TemporaryDirectory()
os.environ["MT_HOME"] = tmp.name
import monitor as m, engine as e, bridge as b
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class Monitor(unittest.TestCase):
    def setUp(self):
        with m.db() as c:
            for table in ["targets", "projects", "jobs"]:
                c.execute("delete from " + table)
        b.configure(4, 2, False)

    def ready(self):
        b.start("test", ["a"])
        for _ in range(2):
            m.finish(m.claim()["id"], {})

    def test_limits(self):
        self.ready()
        for _ in range(4):
            b.submit("test", "a", "secret")
        b.start("other", ["a", "b"])
        self.assertEqual(b.status()["queued"], 6)
        b.configure(3, 2, False)
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(8) as pool:
            js = list(filter(None, pool.map(lambda _: m.claim(), range(10))))
        self.assertEqual(len(js), 3)
        self.assertEqual(sum(j["kind"] in m.PERIOD for j in js), 1)
        self.assertEqual(sum(j["model"] == "a" for j in js), 2)
        client = TestClient(b.app)
        self.assertNotIn("secret", client.get("/state").text)
        self.assertEqual(client.get("/").status_code, 200)
        self.assertEqual(client.get("/icon.svg").status_code, 200)
        b.stop("test")

    def test_time(self):
        self.ready()
        with patch("monitor.time.time", return_value=time.time() + 3601):
            self.assertEqual(m.claim()["kind"], "fingerprint")
            self.assertEqual(b.status()["done"], 2)
        with patch("monitor.time.time", return_value=time.time() + 10801):
            with m.db() as c:
                m.schedule(c)
            self.assertEqual(b.status()["queued"], 2)

    def test_b(self):
        self.ready()
        trace = m.DATA / "trace"
        trace.write_text(
            '{"type":"turn_context","payload":{"model":"a"}}\n{"type":"response_item","payload":{"type":"function_call"}}\n{"type":"error","message":"429"}'
        )

        def grant():
            while not m.claim():
                time.sleep(0.01)

        t = threading.Thread(target=grant)
        t.start()
        with m.acquire_slot("test", "a", "case", trace) as k:
            pass
        t.join()
        self.assertEqual(m.get(k)["result"]["tools"], 1)
        self.assertEqual(b.state()["settings"]["paused"], 1)

    def test_a_and_scoring(self):
        b.start("test", ["a"])
        key = b.submit("test", "a", "private")

        def fake(j, p, out):
            for q, a in e.quiz:
                if p.startswith(q):
                    return a, {}
            return " ".join(str(i % 100) for i in range(500)), {"tools": 0}

        with patch("engine.invoke", fake):
            for _ in range(3):
                e.run(m.claim())
        self.assertEqual(m.get(key)["status"], "done")
        self.assertEqual(b.state()["jobs"][1]["result"]["score"], 3)
        self.assertEqual(b.state()["jobs"][2]["result"]["verdict"], "unlisted")

    def test_mcp(self):
        async def check():
            async with stdio_client(
                StdioServerParameters(
                    command=sys.executable,
                    args=["bridge.py"],
                    env={"MT_HOME": tmp.name},
                )
            ) as (r, w):
                async with ClientSession(r, w) as client:
                    await client.initialize()
                    self.assertEqual(len((await client.list_tools()).tools), 5)
                    self.assertFalse(
                        (
                            await client.call_tool(
                                "start", {"project": "p", "models": ["a", "b"]}
                            )
                        ).isError
                    )
                    self.assertEqual(b.status()["queued"], 4)

        asyncio.run(check())

    def test_cli_adapter(self):
        self.ready()
        key = b.submit("test", "a", "private prompt")
        mockbin = m.DATA / "bin"
        mockbin.mkdir(exist_ok=True)
        cmd = mockbin / "codex"
        cmd.write_text("""#!/bin/sh
set -eu
test "$(cat)" = "private prompt"
test -f "$CODEX_HOME/config.toml"
test ! -f "$CODEX_HOME/auth.json"
while [ "$1" != "-o" ]; do shift; done
echo answer > "$2"
echo artifact > output
echo '{"type":"turn.completed","usage":{"input_tokens":15,"output_tokens":3}}'
""")
        cmd.chmod(0o700)
        with patch.dict(
            os.environ,
            {"PATH": str(mockbin) + ":/usr/bin:/bin", "CODEX_HOME": str(mockbin)},
        ):
            e.run(m.claim())
        self.assertEqual(m.get(key)["result"]["usage"]["input_tokens"], 15)
        folder = m.DATA / key / "0"
        self.assertEqual((folder / "answer.txt").read_text().strip(), "answer")
        self.assertTrue((folder / "workspace/output").exists())
