"""Local CLI, controller-only MCP interface and read-only dashboard."""

import argparse
import datetime as dt
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path

import psutil
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from filelock import FileLock, Timeout
from starlette.middleware.trustedhost import TrustedHostMiddleware

import control
import engine
import history
import monitor as m

port = int(os.getenv("MT_PORT", "8791"))
if not 1 <= port <= 65535:
    raise ValueError("Invalid MT_PORT")
url = f"http://127.0.0.1:{port}/"
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"]
)
access = secrets.token_urlsafe(32)


def link():
    return url + "#" + access


@app.middleware("http")
async def local_only(request: Request, call_next):
    if request.url.path not in ("/", "/history.js", "/icon.svg"):
        provided = request.headers.get("authorization", "")
        if request.method == "POST" and request.url.path in (
            "/export/json",
            "/export/csv",
        ):
            if (
                request.headers.get("content-type")
                == "application/x-www-form-urlencoded"
            ):
                from urllib.parse import parse_qs

                if (
                    not request.headers.get("content-length", "").isdigit()
                    or len(request.headers["content-length"]) > 3
                    or int(request.headers["content-length"]) >= 256
                ):
                    return Response(status_code=401)
                body = await request.body()
                if len(body) < 256:
                    provided = (
                        "Bearer "
                        + parse_qs(body.decode(errors="ignore")).get("access", [""])[0]
                    )
        if not secrets.compare_digest(provided.encode(), ("Bearer " + access).encode()):
            return Response(status_code=401)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    return response


app.include_router(history.routes)
app.add_api_route("/export/{fmt}", history.export, methods=["POST"])


@app.get("/")
def page():
    return FileResponse(m.ROOT / "index.html")


@app.get("/history.js")
def script():
    return FileResponse(m.ROOT / "history.js")


@app.get("/icon.svg")
def icon():
    return FileResponse(m.ROOT / "icon.svg")


@app.get("/state")
def state(experiment: str = "", bank: str = ""):
    if bank and bank not in engine.BANKS:
        raise HTTPException(422, "Unknown reference bank")
    with m.db(True) as c:
        row = (
            c.execute("SELECT * FROM runs WHERE id=?", (experiment,))
            if experiment
            else c.execute("SELECT * FROM runs ORDER BY rowid DESC LIMIT 1")
        ).fetchone()
        if not row:
            return dict(run=None, targets=[], jobs=[])
        run = m.current(row)
        run["coverage"] = m.coverage(c, run)
        run["context_alerts"] = m.context_alerts(c, run["id"])
        run["imports"] = json.loads(run.get("imports") or "null")
        costs = {
            r["model"]: dict(r)
            for r in c.execute(
                """SELECT model,sum(json_array_length(result,'$.samples')) calls,
              sum(end-start) seconds,sum(json_extract(result,'$.usage.input_tokens')) input,
              sum(json_extract(result,'$.usage.output_tokens')) output,
              sum(json_extract(result,'$.usage.cached_input_tokens')) cached,
              sum(json_extract(result,'$.usage.reasoning_output_tokens')) reasoning
              FROM jobs WHERE experiment=? AND kind='fingerprint' AND end IS NOT NULL GROUP BY model""",
                (row["id"],),
            )
        }
        targets = [
            dict(
                model=name,
                project=row["project"],
                effort=row["effort"],
                cost=costs.get(name),
            )
            for name in json.loads(row["models"])
        ]
        jobs = [
            dict(r)
            for r in c.execute(
                """WITH recent AS (
            SELECT *,row_number() OVER (PARTITION BY kind,model ORDER BY start DESC,rowid DESC) AS position
            FROM jobs WHERE experiment=? AND kind='fingerprint')
            SELECT * FROM recent WHERE position<=25
            ORDER BY start DESC""",
                (row["id"],),
            )
        ]
    compared = set()
    for j in jobs:
        j["result"] = json.loads(j["result"] or "{}")
        samples = j["result"].pop("samples", None)
        if (
            bank
            and j["kind"] == "fingerprint"
            and j["end"] is not None
            and j["model"] not in compared
        ):
            compared.add(j["model"])
            if j["status"] == "done":
                try:
                    answers = tuple(
                        (x["answer"], x["expected_count"]) for x in samples or []
                    )
                    replay = engine.replay(j["model"], answers, bank)
                except (KeyError, ValueError, TypeError):
                    replay = None
                j["result"] = (
                    {**replay, "replayed": True}
                    if replay
                    else {"verdict": "unknown", "replay_unavailable": True}
                )
    return dict(run=run, targets=targets, jobs=jobs)


def serve(background=False):
    import uvicorn

    sock = socket.create_server(("127.0.0.1", port))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    path = m.DATA / f"dashboard-{port}.url"
    path.unlink(missing_ok=True)
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
    ) as handle:
        handle.write(link())
    print(
        "Dashboard ready. Use modeltrace open in another terminal. Private link file",
        str(path),
        flush=True,
    )
    if not background:
        try:
            server.run(sockets=[sock])
        finally:
            path.unlink(missing_ok=True)
        return
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True
    )
    thread.start()
    return server, thread


def select():
    options = m.candidates()
    for i, entry in enumerate(options, 1):
        when = dt.datetime.fromtimestamp(entry["born"]).isoformat(timespec="seconds")
        print(f"[{i}] Harbor PID {entry['pid']} · {when}")
    answer = input("选择序号或输入 PID（请先启动 Harbor）> ").strip()
    n = int(answer)
    if 1 <= n <= len(options):
        return options[n - 1]["pid"], options[n - 1]["born"]
    return n, None


def start(args, ctl):
    supplied = args.models
    names = m.models([n for x in supplied for n in re.split(r"[,，\s]+", x) if n])
    pid, born = args.pid, args.born
    born = m.identify(pid, born)
    ref = engine.image_id()
    probe = engine.Probe(ref, args.effort)
    probe.control = ctl
    ctl.check()
    version = probe.container("check").strip()
    if version != engine.CLI_VERSION:
        raise m.StopMonitoring("Could not verify the probe client version")
    probe.preflight(names)
    ctl.check()
    print(f"Harbor PID {pid} · {version} · {len(names)} models", flush=True)
    server = None
    try:
        if not args.no_web:
            server = serve(True)
            if args.open:
                webbrowser.open(link())
        key = m.watch_job(
            pid,
            born,
            names,
            args.effort,
            ref,
            args.name or f"Harbor {pid}",
            probe,
            args.logs,
            version,
            request=ctl.request,
            control=ctl,
        )
        result = control.status(ctl.request)
        if result.get("context_alerts"):
            print(
                f"WARNING: Monitor tools appear in {result['context_alerts']} trial log(s). "
                "Review the trial plugin and MCP configuration.",
                file=sys.stderr,
            )
        print(result["stage"], "Report", m.DATA / (key + ".html"), flush=True)
        if result["stage"] == "partial":
            raise SystemExit(2)
    finally:
        if server:
            server[0].should_exit = True
            server[1].join(timeout=3)
            (m.DATA / f"dashboard-{port}.url").unlink(missing_ok=True)


def mcp():
    from mcp.server.fastmcp import FastMCP

    tools = FastMCP("ModelTrace Monitor")

    @tools.tool()
    def harbor_runs() -> list:
        """List local Harbor run PIDs and creation times, without arguments."""
        return m.candidates()

    @tools.tool()
    def watch(
        models: list[str],
        pid: int,
        born: float,
        effort: str = "xhigh",
        name: str = "",
        no_web: bool = False,
        outcome_file: str = "",
    ) -> dict:
        """After user approval for real probes, follow one live Harbor PID from harbor_runs. Never changes Harbor."""
        names = m.models(models)
        m.identify(pid, born)
        if effort not in EFFORTS:
            raise ValueError("Invalid effort")
        m.DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = (
            {"start_new_session": True}
            if os.name != "nt"
            else {
                "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.DETACHED_PROCESS
            }
        )
        m.initialize()
        request = uuid.uuid4().hex
        with m.db() as c:
            c.execute(
                "INSERT INTO launches(id,created,pid) VALUES(?,?,?)",
                (request, time.time(), pid),
            )
        with (m.DATA / "watch.log").open("ab") as log:
            child = subprocess.Popen(
                [
                    sys.executable,
                    str(m.ROOT / "bridge.py"),
                    "start",
                    "--request",
                    request,
                    *(["--no-web"] if no_web else []),
                    *(
                        ["--outcome-file", str(Path(outcome_file).resolve())]
                        if outcome_file
                        else []
                    ),
                    "--pid",
                    str(pid),
                    "--born",
                    str(born),
                    "--effort",
                    effort,
                    "--name",
                    name,
                    "--models",
                    *names,
                ],
                cwd=m.ROOT,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                **flags,
            )
        deadline = time.monotonic() + 3
        while True:
            result = control.status(request)
            if result["stage"] != "starting" or time.monotonic() >= deadline:
                break
            if child.poll() is not None:
                with m.db() as c:
                    c.execute(
                        "UPDATE launches SET error=coalesce(error,'startup_failed') WHERE id=? AND NOT EXISTS(SELECT 1 FROM runs WHERE request=?)",
                        (request, request),
                    )
                result = control.status(request)
                break
            time.sleep(0.1)
        return dict(
            result,
            log=str(log.name),
            dashboard_file=None if no_web else str(m.DATA / f"dashboard-{port}.url"),
        )

    @tools.tool()
    def status(request: str = "") -> dict:
        """Pass the watch request ID to confirm its state. Starting is not ready."""
        m.initialize()
        return control.status(request)

    @tools.tool()
    def cancel(request: str) -> dict:
        """Cancel this Monitor before manually stopping Harbor. Never signals Harbor."""
        m.initialize()
        return control.cancel(request)

    tools.run()


EFFORTS = ("low", "medium", "high", "xhigh", "max")


def main():
    if len(sys.argv) == 1:
        return mcp()
    if sys.argv[1] == "export":
        return history.export_cli(sys.argv[2:])
    parser = argparse.ArgumentParser(
        prog="modeltrace", epilog="Use export csv|json PATH for offline exports."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "login", "check", "list", "serve", "open"):
        commands.add_parser(name)
    for command in ("cancel", "status"):
        commands.add_parser(command).add_argument("--request")
    watch = commands.add_parser(
        "start", help="Start Harbor first, then select a running local job."
    )
    watch.add_argument("--models", nargs="+")
    watch.add_argument("--pid", type=int)
    watch.add_argument("--born", type=float, help=argparse.SUPPRESS)
    watch.add_argument("--name")
    watch.add_argument("--effort", choices=EFFORTS, default="xhigh")
    watch.add_argument(
        "--logs", type=Path, help="Read Codex JSONL files only after Harbor exits"
    )
    watch.add_argument("--no-web", action="store_true")
    watch.add_argument("--open", action="store_true")
    watch.add_argument("--outcome-file", type=Path)
    watch.add_argument("--request", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.command == "list":
        print(json.dumps(m.candidates()))
        return
    if args.command == "build":
        return engine.build()
    if args.command == "open":
        address = (m.DATA / f"dashboard-{port}.url").read_text().strip()
        if not address.startswith(url + "#"):
            raise ValueError("Invalid dashboard address")
        webbrowser.open(address)
        return
    if args.command in ("serve", "status", "cancel"):
        m.initialize()
        if args.command == "serve":
            return serve()
        print(
            json.dumps(
                (control.cancel if args.command == "cancel" else control.status)(
                    args.request
                ),
                ensure_ascii=False,
            )
        )
        return
    m.DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    profile = engine.profile_root()
    lock = FileLock(str(m.DATA / "watch.lock"), timeout=0)
    vault = FileLock(str(profile / "probe-login.lock"), timeout=0)
    if args.command == "start":
        if not args.models:
            args.models = [input("请输入 GPT 模型 ID，多个用逗号分隔 > ")]
        if args.pid is None:
            args.pid, args.born = select()
        m.initialize()
        request = args.request or uuid.uuid4().hex
        if args.request:
            proc = psutil.Process()
            with m.db() as c:
                if not c.execute(
                    "UPDATE launches SET owner=?,born=? WHERE id=? AND pid=? AND owner IS NULL",
                    (proc.pid, proc.create_time(), request, args.pid),
                ).rowcount:
                    raise ValueError("Invalid launch request")
        else:
            m.launch(args.pid, request)
        print("Monitor request", request, flush=True)
        try:
            with (
                lock,
                vault,
                control.Control(request, args.outcome_file).listen() as ctl,
            ):
                return start(args, ctl)
        except Exception as exc:
            reason = (
                str(exc)
                if isinstance(exc, m.StopMonitoring)
                else ("busy" if isinstance(exc, Timeout) else type(exc).__name__)
            )
            with m.db() as c:
                c.execute("UPDATE launches SET error=? WHERE id=?", (reason, request))
            raise
    with lock, vault:
        client = engine.Probe(engine.image_id(), "xhigh")
        if args.command == "login":
            client.container("login")
        version = client.container("check").strip()
        if version != engine.CLI_VERSION:
            raise m.StopMonitoring("Unexpected Codex CLI version. Rebuild the image.")
        print(version, "· ChatGPT")


if __name__ == "__main__":
    try:
        main()
    except m.Cancelled as exc:
        print("Monitor stopped", exc)
        sys.exit(130)
    except Timeout:
        sys.exit("Monitor already active for this profile.")
    except (
        ValueError,
        psutil.Error,
        OSError,
        sqlite3.Error,
        subprocess.SubprocessError,
        m.ProbeError,
        RuntimeError,
    ) as exc:
        sys.exit(str(exc))
