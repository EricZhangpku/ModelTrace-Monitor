import sys, webbrowser, fcntl, threading, json
from mcp.server.fastmcp import FastMCP
from fastapi import FastAPI
from fastapi.responses import FileResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
import monitor as m

tools = FastMCP("ModelTrace Monitor")
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "testserver"])
url = "http://127.0.0.1:8791/"


@tools.tool()
def start(project: str, models: list[str], effort: str = "xhigh") -> dict:
    """Only on authorization for paid probes. Replace project's complete list. No rollout submitted."""
    return dict(count=len(m.register(project, models, effort)), dashboard=url)


@tools.tool()
def submit(project: str, model: str, prompt: str) -> str:
    """Mode A. Queue one authorized text rollout, returning only its ID."""
    return m.submit(project, model, prompt)


@tools.tool()
def stop(project: str) -> str:
    """Cancel queued jobs and unsubscribe. Running jobs will finish."""
    m.stop(project)
    return "unsubscribed"


@tools.tool()
def dashboard() -> str:
    """Open the separate browser dashboard. Never fetch it into chat."""
    webbrowser.open(url)
    return url


@tools.tool()
def status() -> dict:
    """Return queue counts only."""
    with m.db() as c:
        return dict(c.execute("select status,count(*) from jobs group by status"))


@app.get("/")
def page():
    return FileResponse(m.ROOT / "index.html")


@app.get("/icon.svg")
def icon():
    return FileResponse(m.ROOT / "icon.svg")


@app.get("/state")
def state():
    with m.db() as c:
        settings = dict(c.execute("select * from settings").fetchone())
        targets = [dict(t) for t in c.execute("select * from targets order by model")]
        rows = [
            dict(t)
            for t in c.execute(
                """select id,project,model,effort,kind,status,start,end,result,retry,due from jobs where status IN ('running','queued') OR rowid IN (select rowid from jobs where status!='cancelled' order by end desc limit 200) OR rowid IN (select rowid from jobs where project='' and status in ('done','failed') order by end desc limit 500) order by coalesce(end,start,due) desc"""
            )
        ]
    for r in rows:
        r["result"] = json.loads(r["result"] or "{}")
    return dict(settings=settings, targets=targets, jobs=rows)


def configure(capacity: int, per_model: int, paused: bool):
    if not 1 <= per_model <= capacity <= 64:
        raise ValueError("require 1 <= per_model <= capacity <= 64")
    with m.db() as c:
        c.execute(
            "update settings set capacity=?,per_model=?,paused=?",
            (capacity, per_model, int(paused)),
        )


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        tools.run()
    elif a == ["serve"]:
        import uvicorn, engine, socket

        lock = (m.DATA / "server.lock").open("w")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sock = socket.create_server(("127.0.0.1", 8791))
        threading.Thread(target=engine.loop, daemon=True).start()
        uvicorn.Server(uvicorn.Config(app, access_log=False)).run(sockets=[sock])
    elif a[0] == "start":
        print(start(a[1], a[2:]))
    elif a[0] == "submit":
        print(submit(a[1], a[2], sys.stdin.read()))
    elif a[0] == "limits" and a[3] in ["pause", "resume"]:
        configure(int(a[1]), int(a[2]), a[3] == "pause")
    elif a[0] == "stop":
        print(stop(a[1]))
    elif a == ["open"]:
        dashboard()
    elif a == ["status"]:
        print(status())
    else:
        sys.exit(
            "serve | start PROJECT MODEL... | submit PROJECT MODEL < prompt | limits GLOBAL PER_MODEL pause|resume | stop PROJECT | open | status"
        )
