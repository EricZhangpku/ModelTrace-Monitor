"""Compare full Responses bodies against an isolated, offline Codex CLI fixture."""

import asyncio
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch


PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
IDS = {
    "session_id",
    "turn_id",
    "root_turn_id",
    "thread_id",
    "x-codex-installation-id",
    "installation_id",
    "context_window_id",
}


def normalize(bodies):
    """Rename only generated IDs, preserving references across requests and fields."""
    ids = {}

    def rename(value):
        return ids.setdefault(value, f"uuid-{len(ids)}")

    def metadata(record):
        for key in sorted(record):
            value = record[key]
            if key in IDS and isinstance(value, str) and re.fullmatch(UUID, value):
                record[key] = rename(value)
            if (
                key in ("x-codex-window-id", "window_id")
                and isinstance(value, str)
                and re.fullmatch(UUID + r":\d+", value)
            ):
                record[key] = rename(value[:36]) + value[36:]

    result = copy.deepcopy(bodies)
    for body in result:
        meta = body.get("client_metadata", {})
        if "x-codex-turn-metadata" in meta:
            detail = json.loads(meta["x-codex-turn-metadata"])
            if type(detail.get("turn_started_at_unix_ms")) is int:
                detail["turn_started_at_unix_ms"] = "<timestamp>"
            metadata(detail)
            meta["x-codex-turn-metadata"] = detail
        if re.fullmatch(UUID, body.get("prompt_cache_key") or "") and body[
            "prompt_cache_key"
        ] == meta.get("session_id"):
            body["prompt_cache_key"] = rename(body["prompt_cache_key"])
        metadata(meta)
        for item in body.get("input", []):
            expected = {"message": "msg_", "function_call_output": "fco_"}.get(
                item.get("type")
            )
            if expected and re.fullmatch(expected + UUID, item.get("id", "")):
                item["id"] = expected + rename(item["id"][len(expected) :])
    return result


def sha(data):
    return hashlib.sha256(
        json.dumps(
            data, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def differences(a, b, path="$"):
    if type(a) is not type(b):
        return [path]
    if isinstance(a, dict):
        return [
            p
            for k in sorted(a.keys() | b.keys())
            for p in (
                [path + "." + k]
                if k not in a or k not in b
                else differences(a[k], b[k], path + "." + k)
            )
        ]
    if isinstance(a, list):
        if len(a) != len(b):
            return [path + ".length"]
        return [
            p
            for i, (x, y) in enumerate(zip(a, b))
            for p in differences(x, y, f"{path}[{i}]")
        ]
    return [] if a == b else [path]


class Replay(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        # No request headers, client logs or identities are recorded.
        if (
            self.path != "/v1/responses"
            or "Authorization" in self.headers
            or "Cookie" in self.headers
        ):
            return self.send_error(403)
        self.server.bodies.append(
            json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        )
        i = len(self.server.bodies)
        if i == 1:
            item = dict(
                type="function_call",
                id="fc_fixture",
                call_id="call_fixture",
                name="view_image",
                arguments=json.dumps({"path": str(self.server.image)}),
            )
        elif i == 2:
            item = dict(
                type="message",
                role="assistant",
                id="msg_fixture",
                content=[dict(type="output_text", text='{"result":"ok"}')],
            )
        else:
            return self.send_error(400)
        r = dict(id=f"resp_{i}", object="response", status="in_progress", output=[])
        events = [
            dict(type="response.created", response=r),
            dict(type="response.output_item.done", output_index=0, item=item),
            dict(
                type="response.completed",
                response={
                    **r,
                    "status": "completed",
                    "output": [item],
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 1,
                        "total_tokens": 11,
                    },
                },
            ),
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for ev in events:
            self.wfile.write(
                ("event: " + ev["type"] + "\ndata: " + json.dumps(ev) + "\n\n").encode()
            )


@contextmanager
def replay_server():
    with ThreadingHTTPServer(("127.0.0.1", 0), Replay) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            # Stop select() before closing the socket, even if the baseline fails.
            server.shutdown()
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError("Replay server did not stop")


def offline_env(root, windows=os.name == "nt"):
    env = dict(
        HOME=str(root / "home"),
        CODEX_HOME=str(root / "state"),
        TMPDIR=str(root / "tmp"),
        PATH=os.environ["PATH"],
        # Keep background plugin discovery from cloning remote Git repositories.
        GIT_ALLOW_PROTOCOL="file",
        LANG="en_US.UTF-8",
    )
    if windows:
        # Keep the native Windows runtime but never forward a real user profile.
        for name in (
            "SystemRoot",
            "WINDIR",
            "ComSpec",
            "PATHEXT",
            "SystemDrive",
            "PROCESSOR_ARCHITECTURE",
            "PROCESSOR_ARCHITEW6432",
            "NUMBER_OF_PROCESSORS",
            "ProgramFiles",
            "ProgramFiles(x86)",
            "ProgramW6432",
            "OS",
        ):
            if name in os.environ:
                env[name] = os.environ[name]
        env.update(
            USERPROFILE=env["HOME"],
            APPDATA=str(root / "home/Roaming"),
            LOCALAPPDATA=str(root / "home/Local"),
            TEMP=env["TMPDIR"],
            TMP=env["TMPDIR"],
            PYTHONUTF8="1",
        )
    return env


async def check_fixture(root):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable,
        args=["-I", "-B", str(root / "state/fixture_server.py")],
        cwd=str(root / "work"),
        env=offline_env(root),
    )
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()
        if [tool.name for tool in (await session.list_tools()).tools] != [
            "fixture_lookup"
        ]:
            raise RuntimeError("Unexpected fixture tool list")


def unlink_readonly(func, path, error):
    """Retry only Windows read-only files in the disposable replay directory."""
    if (
        os.name != "nt"
        or func is not os.unlink
        or getattr(error, "winerror", None) != 5
    ):
        raise error
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or not (
        info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY
    ):
        raise error
    os.chmod(path, stat.S_IWRITE)
    func(path)


def fixture(root, server):
    # A parent plugin manifest can namespace every skill, even with fresh CODEX_HOME.
    if any((p / ".codex-plugin/plugin.json").is_file() for p in (root, *root.parents)):
        raise RuntimeError("Use a temporary directory outside the plugin for replay")
    for folder in ("home", "state", "work", "tmp"):
        path = root / folder
        if path.exists():
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=unlink_readonly)
            else:
                shutil.rmtree(
                    path, onerror=lambda f, p, exc: unlink_readonly(f, p, exc[1])
                )
        path.mkdir()
    for name in ("Local", "Roaming"):
        (root / "home" / name).mkdir()
    skill = root / "state" / "skills" / "fixture-check"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: fixture-check\ndescription: Verify the offline image fixture.\n---\nInspect the supplied image."
    )
    # A runner-provided MCP tool must survive unchanged in every arm.
    tool = root / "state" / "fixture_server.py"
    tool.write_text("""from pathlib import Path
import sys
stage = Path(__file__).with_suffix(".status")
stage.write_text("started")
def failed(kind, value, tb):
    stage.write_text("exception: " + kind.__name__)
    sys.__excepthook__(kind, value, tb)
sys.excepthook = failed
from mcp.server.fastmcp import FastMCP
mcp = FastMCP("fixture")
@mcp.tool()
def fixture_lookup() -> str:
    return "offline"
stage.write_text("serving")
mcp.run()
""")
    server.bodies = []
    server.image = root / "work" / "fixture.png"
    server.image.write_bytes(base64.b64decode(PNG))
    (root / "work/schema.json").write_text(
        json.dumps(
            dict(
                type="object",
                properties={"result": {"type": "string"}},
                required=["result"],
                additionalProperties=False,
            )
        )
    )
    forwarded = (
        [
            "SystemRoot",
            "WINDIR",
            "ComSpec",
            "PATHEXT",
            "SystemDrive",
            "TEMP",
            "TMP",
            "APPDATA",
            "LOCALAPPDATA",
            "USERPROFILE",
            "PYTHONUTF8",
        ]
        if os.name == "nt"
        else []
    )
    (root / "state/config.toml").write_text(f"""model_provider="offline"
model="gpt-5.4"
model_reasoning_effort="high"
approval_policy="never"
web_search="disabled"
developer_instructions="Use only the provided fixture."
[model_providers.offline]
name="Offline fixture"
base_url="http://127.0.0.1:{server.server_port}/v1"
wire_api="responses"
requires_openai_auth=false
request_max_retries=0
stream_max_retries=0
[mcp_servers.fixture]
command={json.dumps(sys.executable)}
args=["-I", "-B", {json.dumps(str(tool))}]
required=true
env_vars={json.dumps(forwarded)}
[analytics]
enabled=false
[feedback]
enabled=false
""")
    return root / "work"


def original_runner(root, server):
    """The child receives only synthetic settings. No account, real provider or auth."""
    cwd = root / "work"
    cmd = [
        shutil.which("codex"),
        "exec",
        "--skip-git-repo-check",
        "--json",
        "-s",
        "read-only",
        "-i",
        "fixture.png",
        "--output-schema",
        "schema.json",
        "-",
    ]
    env = offline_env(root)
    prompt = "Inspect the provided fixture."
    launch = dict(
        argv=cmd,
        env=env,
        cwd=str(cwd),
        input=prompt,
        files={
            str(x.relative_to(root)): hashlib.sha256(x.read_bytes()).hexdigest()
            for d in ["work", "state", "home"]
            for x in (root / d).rglob("*")
            if x.is_file()
        },
    )
    proc = subprocess.run(
        cmd,
        input=prompt,
        cwd=cwd,
        env=env,
        timeout=90,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    )
    if proc.returncode or len(server.bodies) != 2:
        status = root / "state/fixture_server.status"
        stage = status.read_text() if status.is_file() else "not started"
        reason = next(
            (
                item
                for item in (
                    "handshaking",
                    "timed out",
                    "Access is denied",
                    "not found",
                    "failed to initialize",
                )
                if item in proc.stderr
            ),
            "unknown",
        )
        raise AssertionError(
            f"Offline CLI failed ({proc.returncode}), captured {len(server.bodies)} requests, fixture={stage}, reason={reason}"
        )
    (trace,) = (root / "state/sessions").rglob("*.jsonl")
    # Compare selected fields from the native trace independently of the HTTP bodies.
    rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    launch["trace"] = [
        {
            k: r["payload"].get(k)
            for k in (
                "model",
                "effort",
                "service_tier",
                "sandbox_policy",
                "approval_policy",
                "cwd",
            )
        }
        for r in rows
        if r["type"] == "turn_context"
    ]
    launch["base"] = [
        r["payload"].get("base_instructions")
        for r in rows
        if r["type"] == "session_meta"
    ]
    launch["tools"] = [
        r["payload"].get("tools")
        for r in rows
        if r["type"] == "response_item"
        and r["payload"].get("type") == "additional_tools"
    ]
    return launch, copy.deepcopy(server.bodies), trace


class Equivalence(unittest.TestCase):
    def test_windows_runtime_isolated(self):
        root = Path("sandbox")
        with patch.dict(
            os.environ,
            {
                "SystemRoot": "Windows",
                "APPDATA": "external",
                "USERPROFILE": "external",
                "CODEX_HOME": "external",
                "OPENAI_API_KEY": "dummy",
                "OPENAI_BASE_URL": "external",
            },
        ):
            env = offline_env(root, True)
        self.assertEqual(env["SystemRoot"], "Windows")
        for name in (
            "HOME",
            "CODEX_HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "TMP",
            "TEMP",
        ):
            self.assertTrue(Path(env[name]).is_relative_to(root))
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("OPENAI_BASE_URL", env)
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "file")

    def test_reset_with_readonly_git_pack(self):
        with tempfile.TemporaryDirectory() as tmp, replay_server() as server:
            root = Path(tmp).resolve()
            fixture(root, server)
            pack = root / "state/.tmp/plugins-clone-test/.git/objects/pack"
            pack.mkdir(parents=True)
            for suffix in ("idx", "pack"):
                file = pack / f"pack-test.{suffix}"
                file.write_bytes(b"fixture")
                file.chmod(stat.S_IREAD)
            fixture(root, server)
            self.assertFalse(pack.exists())
            self.assertTrue((root / "state/config.toml").is_file())
            self.assertEqual(server.bodies, [])

    def test_cleanup_propagates_unrelated_errors(self):
        error = PermissionError("fixture locked")
        error.winerror = 32
        with self.assertRaises(PermissionError) as raised:
            unlink_readonly(os.unlink, "unused", error)
        self.assertIs(raised.exception, error)

    def test_reject_plugin_ancestor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".codex-plugin").mkdir()
            (root / ".codex-plugin/plugin.json").write_text("{}")
            with self.assertRaisesRegex(RuntimeError, "outside the plugin"):
                fixture(root / "nested", None)

    def test_shutdown_on_baseline_failure(self):
        with self.assertRaisesRegex(RuntimeError, "baseline failed"):
            with replay_server() as server:
                raise RuntimeError("baseline failed")
        self.assertEqual(server.socket.fileno(), -1)

    def test_fixture_handshake(self):
        with tempfile.TemporaryDirectory() as tmp, replay_server() as server:
            root = Path(tmp).resolve()
            fixture(root, server)
            asyncio.run(asyncio.wait_for(check_fixture(root), timeout=35))
            self.assertEqual(server.bodies, [])

    def test_sensitive_changes(self):
        initial = dict(
            model="a",
            instructions="d",
            input=[
                {"type": "message", "content": [{"text": "hi"}, {"image_url": "a"}]},
                {"type": "function_call_output", "output": "ok"},
            ],
            tools=[],
            tool_choice="auto",
            reasoning={"effort": "high"},
            service_tier="default",
            text={"format": "json"},
            context_window=100,
        )
        for field in initial:
            changed = copy.deepcopy(initial)
            del changed[field]
            self.assertEqual(
                differences(normalize([initial]), normalize([changed])),
                ["$[0]." + field],
            )
        for edit in [
            lambda r: r["tools"].append({"name": "monitor"}),
            lambda r: r["input"][0]["content"][1].update(image_url="b"),
            lambda r: r["input"][1].update(output="changed"),
            lambda r: r["input"][0]["content"][0].update(text="private/tmp/other"),
        ]:
            changed = copy.deepcopy(initial)
            edit(changed)
            self.assertNotEqual(sha(normalize([initial])), sha(normalize([changed])))

    @unittest.skipUnless(
        os.environ.get("MT_OFFLINE_CLI_TEST") == "1",
        "opt in to local Codex executable with loopback replay",
    )
    def test_cli(self):
        with tempfile.TemporaryDirectory() as tmp, replay_server() as server:
            root = Path(tmp).resolve()
            fixture(root, server)
            print("Starting baseline replay", flush=True)
            original, raw, _ = original_runner(root, server)
            print("Baseline requests", len(raw), flush=True)
            self.assertTrue(original["trace"])
            self.assertEqual(original["trace"][0]["effort"], "high")
            self.assertTrue("fixture-check" in json.dumps(raw[0]["input"]))
            self.assertTrue(
                "Use only the provided fixture." in json.dumps(raw[0]["input"])
            )
            self.assertTrue("format" in raw[0].get("text", {}))
            caller_cwd = Path.cwd()
            caller_settings = {
                k: os.getenv(k) for k in ("HOME", "CODEX_HOME", "PATH", "TMPDIR")
            }
            expected = normalize(raw)
            self.assertEqual(raw[0]["model"], "gpt-5.4")
            self.assertTrue(
                any(
                    p["type"] == "input_image"
                    for x in raw[0]["input"]
                    for p in x.get("content", [])
                )
            )
            self.assertTrue(any(t.get("name") == "view_image" for t in raw[0]["tools"]))
            for body in raw:
                for name in ("modeltrace-monitor", "modeltrace_monitor"):
                    self.assertFalse(
                        name in json.dumps(body).lower(),
                        "Monitor appeared in the baseline",
                    )
            self.assertTrue("fixture_lookup" in json.dumps(raw[0]))
            response = raw[1]["input"][-1]
            self.assertEqual(response["type"], "function_call_output")
            self.assertEqual(response["output"][0]["type"], "input_image")
            print(
                "Offline CLI",
                subprocess.check_output(
                    [shutil.which("codex"), "--version"], text=True
                ).strip(),
                "native SHA-256",
                sha(expected),
                "fields",
                sorted(raw[0]),
            )
            import monitor as m

            from concurrent.futures import ThreadPoolExecutor

            fixture(root, server)
            fake = root / "harbor.py"
            fake.write_text("import sys; sys.stdin.readline()")
            ready = threading.Event()

            # Only the observer sees the PID. The harness receives no Monitor settings.
            with (
                patch.object(m, "DATA", root / "monitor"),
                subprocess.Popen(
                    [sys.executable, str(fake), "run"], stdin=subprocess.PIPE
                ) as proc,
                ThreadPoolExecutor(1) as executor,
            ):
                m.initialize()
                observer = executor.submit(
                    m.watch_job,
                    proc.pid,
                    m.identify(proc.pid),
                    ["gpt-5.4"],
                    "high",
                    "offline",
                    "fixture",
                    lambda *args: ready.set(),
                    root / "state/sessions",
                )
                try:
                    self.assertTrue(ready.wait(5))
                    print("Starting observer replay", flush=True)
                    config, bodies, trace = original_runner(root, server)
                    print("Observer requests", len(bodies), flush=True)
                    before = hashlib.sha256(trace.read_bytes()).digest()
                finally:
                    proc.stdin.close()
                    proc.wait(timeout=5)
                key = observer.result(timeout=10)
                self.assertEqual(before, hashlib.sha256(trace.read_bytes()).digest())
                with m.db(True) as c:
                    self.assertEqual(
                        c.execute(
                            "SELECT count(*) FROM jobs WHERE experiment=? AND kind='observed'",
                            (key,),
                        ).fetchone()[0],
                        1,
                    )
            self.assertEqual(Path.cwd(), caller_cwd)
            self.assertTrue(all(os.getenv(k) == v for k, v in caller_settings.items()))
            actual = normalize(bodies)
            diff = differences(expected, actual)
            print("observer SHA-256", sha(actual), "differences", diff)
            self.assertEqual(differences(original, config), [])
            self.assertEqual(diff, [])
            self.assertEqual(sha(actual), sha(expected))
