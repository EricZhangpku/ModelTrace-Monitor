"""Local, single-account scheduling and runner SDK."""

import contextlib, json, os, re, sqlite3, threading, time, uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = (
    Path(os.getenv("MT_HOME", Path.home() / ".modeltrace-monitor"))
    .expanduser()
    .resolve()
)
DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
PERIOD = {"fingerprint": 3600, "capability": 10800}


def uid():
    return uuid.uuid4().hex


@contextlib.contextmanager
def db():
    con = sqlite3.connect(DATA / "monitor.sqlite", timeout=15)
    con.row_factory = sqlite3.Row
    try:
        with con:
            con.execute("BEGIN IMMEDIATE")
            yield con
    finally:
        con.close()


with db() as c:
    c.executescript("""
    CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY, capacity INTEGER, per_model INTEGER, paused INTEGER);
    INSERT OR IGNORE INTO settings VALUES(1,4,2,0);
    CREATE TABLE IF NOT EXISTS projects(name TEXT PRIMARY KEY, active INTEGER);
    CREATE TABLE IF NOT EXISTS targets(project TEXT,model TEXT,effort TEXT,PRIMARY KEY(project,model));
    CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, project TEXT, model TEXT, effort TEXT, kind TEXT, due REAL, status TEXT, start REAL, end REAL, heartbeat REAL, payload TEXT, result TEXT, retry INTEGER DEFAULT 0);
    CREATE INDEX IF NOT EXISTS ready ON jobs(status,due);
    """)


def queue(c, project, model, effort, kind, payload=None, retry=0, due=None):
    key = uid()
    c.execute(
        "INSERT INTO jobs(id,project,model,effort,kind,due,status,payload,retry) VALUES(?,?,?,?,?,?,'queued',?,?)",
        (
            key,
            project,
            model,
            effort,
            kind,
            due or time.time(),
            json.dumps(payload),
            retry,
        ),
    )
    return key


def register(project, models, effort="xhigh"):
    if (
        not isinstance(models, list)
        or not models
        or not project.strip()
        or not all(re.fullmatch(r"[a-zA-Z0-9][\w.:-]{0,95}", x) for x in models)
    ):
        raise ValueError("Invalid project or models")
    if effort not in ("low", "medium", "high", "xhigh", "max"):
        raise ValueError("Invalid effort")
    with db() as c:
        c.execute("INSERT OR REPLACE INTO projects VALUES(?,1)", (project,))
        old = dict(
            c.execute("SELECT model,effort FROM targets WHERE project=?", (project,))
        )
        for m, e in old.items():
            if m not in models or e != effort:
                c.execute(
                    "DELETE FROM targets WHERE project=? AND model=?", (project, m)
                )
                c.execute(
                    "UPDATE jobs SET status='cancelled' WHERE project=? AND model=? AND status='queued'",
                    (project, m),
                )
        for m in set(models):
            c.execute(
                "INSERT OR REPLACE INTO targets VALUES(?,?,?)", (project, m, effort)
            )
            if (
                old.get(m) != effort
                and not c.execute(
                    "SELECT 1 FROM targets WHERE model=? AND effort=? AND project!=?",
                    (m, effort, project),
                ).fetchone()
            ):
                for kind in PERIOD:
                    # A fresh registration probes immediately, coalescing queued samples.
                    if not c.execute(
                        "SELECT 1 FROM jobs WHERE model=? AND effort=? AND kind=? AND status IN ('queued','running')",
                        (m, effort, kind),
                    ).fetchone():
                        queue(c, "", m, effort, kind)
        schedule(c)
    return list(dict.fromkeys(models))


def stop(project):
    with db() as c:
        c.execute("UPDATE projects SET active=0 WHERE name=?", (project,))
        c.execute("DELETE FROM targets WHERE project=?", (project,))
        c.execute(
            "UPDATE jobs SET status='cancelled' WHERE project=? AND status='queued'",
            (project,),
        )
        schedule(c)


def schedule(c):
    now = time.time()
    c.execute(
        "UPDATE jobs SET status='lost',end=? WHERE status='running' AND heartbeat<?",
        (now, now - 120),
    )
    c.execute(
        "UPDATE jobs SET status='cancelled' WHERE project='' AND status='queued' AND NOT EXISTS(SELECT 1 FROM targets t WHERE t.model=jobs.model AND t.effort=jobs.effort)"
    )
    for m, e in c.execute("SELECT DISTINCT model,effort FROM targets").fetchall():
        for kind, period in PERIOD.items():
            row = c.execute(
                "SELECT status,start FROM jobs WHERE model=? AND effort=? AND kind=? AND status!='cancelled' ORDER BY rowid DESC LIMIT 1",
                (m, e, kind),
            ).fetchone()
            if not row or (
                row["status"] not in ("running", "queued")
                and now - row["start"] >= period
            ):
                queue(c, "", m, e, kind)


def submit(project, model, prompt=None):
    with db() as c:
        target = c.execute(
            "SELECT effort FROM targets WHERE project=? AND model=?", (project, model)
        ).fetchone()
        if not target:
            raise ValueError("Register this project and model first")
        return queue(
            c,
            project,
            model,
            target[0],
            "external" if prompt is None else "rollout",
            prompt,
        )


def claim():
    with db() as c:
        schedule(c)
        _, limit, per, paused = c.execute("SELECT * FROM settings").fetchone()
        busy = c.execute(
            "SELECT model,kind FROM jobs WHERE status='running'"
        ).fetchall()
        if paused or len(busy) >= limit:
            return
        for j in c.execute(
            "SELECT * FROM jobs WHERE status='queued' AND due<=? ORDER BY project='' DESC,due,rowid",
            (time.time(),),
        ):
            if sum(b["model"] == j["model"] for b in busy) >= per:
                continue
            if j["kind"] in PERIOD:
                if any(b["kind"] in PERIOD for b in busy):
                    continue
            elif c.execute(
                "SELECT 1 FROM jobs WHERE model=? AND effort=? AND project='' AND status IN ('queued','running') AND NOT EXISTS(SELECT 1 FROM jobs h WHERE h.model=jobs.model AND h.effort=jobs.effort AND h.kind=jobs.kind AND h.status in ('done','failed'))",
                (j["model"], j["effort"]),
            ).fetchone():
                continue
            now = time.time()
            c.execute(
                "UPDATE jobs SET status='running',start=?,heartbeat=? WHERE id=?",
                (now, now, j["id"]),
            )
            return dict(j)


def finish(key, result, failed=False):
    with db() as c:
        j = c.execute(
            "SELECT * FROM jobs WHERE id=? AND status='running'", (key,)
        ).fetchone()
        if not j:
            return
        c.execute(
            "UPDATE jobs SET end=?,status=?,result=? WHERE id=?",
            (time.time(), "failed" if failed else "done", json.dumps(result), key),
        )
        if result.get("rate_limit"):
            c.execute("UPDATE settings SET paused=1")
        if (
            j["kind"] == "fingerprint"
            and result.get("verdict") == "mismatch"
            and j["retry"] < 2
        ):
            queue(
                c,
                "",
                j["model"],
                j["effort"],
                j["kind"],
                retry=j["retry"] + 1,
                due=time.time() + 60,
            )


def heartbeat(key):
    with db() as c:
        c.execute(
            "UPDATE jobs SET heartbeat=? WHERE id=? AND status='running'",
            (time.time(), key),
        )


def get(key):
    with db() as c:
        row = dict(c.execute("SELECT * FROM jobs WHERE id=?", (key,)).fetchone())
    row.pop("payload")
    row["result"] = json.loads(row["result"] or "{}")
    return row


@contextlib.contextmanager
def pulse(key):
    done = threading.Event()

    def tick():
        while not done.wait(15):
            heartbeat(key)

    threading.Thread(target=tick, daemon=True).start()
    try:
        yield
    finally:
        done.set()


def passive(path):
    info = {"tools": 0, "errors": 0}
    with open(path) as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            p = event.get("payload") or {}
            if event.get("type") == "turn_context":
                info.update(
                    observed_model=p.get("model"),
                    observed_effort=p.get("effort"),
                    tier=p.get("service_tier"),
                )
            if p.get("type") == "token_count" and p.get("info"):
                info["usage"] = p["info"].get("total_token_usage")
            if p.get("type") in ("function_call", "custom_tool_call"):
                info["tools"] += 1
            if event.get("type") == "item.completed" and event.get("item", {}).get(
                "type"
            ) in ("command_execution", "mcp_tool_call", "web_search", "file_change"):
                info["tools"] += 1
            if (
                event.get("type") in ("error", "turn.failed")
                or p.get("type") == "error"
            ):
                info["errors"] += 1
                if re.search(r"\b429\b|rate.limit|usage.limit", line, re.I):
                    info["rate_limit"] = True
            if event.get("usage"):
                info["usage"] = event["usage"]
    return info


@contextlib.contextmanager
def acquire_slot(project, model, task_id, trace=None, timeout=3600):
    key = submit(project, model)
    deadline = time.monotonic() + timeout
    try:
        while get(key)["status"] == "queued":
            if time.monotonic() > deadline:
                raise TimeoutError("slot timeout")
            time.sleep(0.4)
        if get(key)["status"] != "running":
            raise RuntimeError("lease unavailable")
        with pulse(key):
            yield key
        result = passive(trace) if trace else {}
        finish(key, dict(result, task_id=task_id))
    except BaseException as exc:
        with db() as c:
            c.execute(
                "UPDATE jobs SET status='cancelled' WHERE id=? AND status='queued'",
                (key,),
            )
        diagnostic = {}
        if trace and Path(trace).is_file():
            with contextlib.suppress(Exception):
                diagnostic = passive(trace)
        finish(key, dict(diagnostic, error=type(exc).__name__, task_id=task_id), True)
        raise
