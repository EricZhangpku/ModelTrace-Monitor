"""Watch a local Harbor job. Never launch, signal, attach to or reconfigure it."""

import contextlib
import datetime as dt
import html
import json
import math
import os
import re
import socket
import sqlite3
import threading
import time
import uuid
from pathlib import Path

import psutil

from passive import passive

ROOT = Path(__file__).resolve().parent
DATA = (
    Path(os.getenv("MT_HOME", Path.home() / ".modeltrace-monitor"))
    .expanduser()
    .resolve()
)
DATABASE = "watch.sqlite"

SHORT_RUN_SECONDS = 30 * 60
SHORT_RUN_NOTE = "short_run_no_final_fingerprint"


def models(values):
    names = list(dict.fromkeys(values))
    if not names or not all(
        re.fullmatch(r"gpt-[a-z0-9][a-z0-9._-]{0,90}", n) for n in names
    ):
        raise ValueError("Enter GPT model IDs, e.g. gpt-5.6-sol")
    return names


def is_harbor(proc):
    # Match on the executable and subcommand only. Never persist or print argv.
    name = Path(proc.name()).stem.lower()
    if name != "harbor" and not name.startswith(("python", "pypy")):
        return False
    args = proc.cmdline()[:5]
    if name != "harbor":
        if args[1:3] == ["-m", "harbor"]:
            args = args[2:]
        elif len(args) > 1 and Path(args[1]).stem.lower() in (
            "harbor",
            "harbor-script",
        ):
            args = args[1:]
        else:
            return False
    return args[1:2] == ["run"] or args[1:3] == ["job", "run"]


def identify(pid, born=None):
    if pid <= 0:
        raise ValueError("Expected a positive Harbor PID")
    proc = psutil.Process(pid)
    start = proc.create_time()
    if (
        (born is not None and start != born)
        or not is_harbor(proc)
        or not alive(pid, start)
    ):
        raise ValueError("Select the live Harbor run process, not a shell or a trial")
    return start


def candidates():
    found = {}
    for proc in psutil.process_iter():
        try:
            if is_harbor(proc):
                found[proc.pid] = proc.create_time()
        except (psutil.Error, OSError):
            continue
    # Windows console launchers can forward to a Python child.
    return [{"pid": pid, "born": start} for pid, start in sorted(found.items())]


def alive(pid, born):
    try:
        proc = psutil.Process(pid)
        return proc.create_time() == born and proc.status() not in (
            psutil.STATUS_ZOMBIE,
            psutil.STATUS_DEAD,
        )
    except psutil.NoSuchProcess:
        return False


class Watch:
    def __init__(self, pid, born):
        self.pid, self.born = pid, born
        self.ended = threading.Event()
        self.cancel = threading.Event()
        self.error = None
        self.exited_at = None
        self.past_cutoff = False
        self.exit_clock = None

    def poll(self):
        try:
            cutoff = self.born + SHORT_RUN_SECONDS
            while True:
                # Check at the boundary, even when the one-second polls are offset.
                # A delayed exit observation alone cannot justify another paid probe.
                now = time.time()
                if not alive(self.pid, self.born):
                    self.exited_at = now
                    self.exit_clock = time.monotonic()
                    break
                if now > cutoff:
                    self.past_cutoff = True
                delay = 1 if self.past_cutoff else min(1, max(0.001, cutoff - now))
                if self.cancel.wait(delay):
                    return
        except Exception as exc:
            self.error = type(exc).__name__
        self.ended.set()

    def before_sample(self):
        if not self.done() and not alive(self.pid, self.born):
            self.ended.wait(1.2)
            if not self.ended.is_set():
                raise StopMonitoring("watcher_unavailable")
        return self.done()

    def done(self):
        if self.error:
            raise RuntimeError("Lost permission or process visibility: " + self.error)
        return self.ended.is_set()


@contextlib.contextmanager
def db(readonly=False):
    path = DATA / DATABASE
    if not readonly:
        DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.closing(
        sqlite3.connect(
            path.as_uri() + ("?mode=ro" if readonly else ""), uri=True, timeout=10
        )
    ) as c:
        c.row_factory = sqlite3.Row
        with c:
            yield c


def initialize():
    with db() as c:
        c.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS runs(
          id TEXT PRIMARY KEY, project TEXT, created REAL, closed REAL, pid INTEGER,
          born REAL, models TEXT, effort TEXT, image TEXT, stage TEXT, exited REAL, note TEXT DEFAULT '', cli TEXT);
        CREATE TABLE IF NOT EXISTS jobs(
          id TEXT PRIMARY KEY, experiment TEXT, project TEXT, model TEXT, effort TEXT,
          kind TEXT, phase TEXT, status TEXT, worker TEXT, due REAL, start REAL, end REAL, result TEXT);
        CREATE INDEX IF NOT EXISTS history_run ON jobs(experiment,kind,model,end);
        """)

        # Older watch.sqlite files have no scheduling or ownership metadata.
        c.execute("BEGIN IMMEDIATE")
        existing = {r[1] for r in c.execute("PRAGMA table_info(runs)")}
        for column in (
            "owner INTEGER",
            "owner_born REAL",
            "request TEXT",
            "ticks INTEGER",
            "imports TEXT",
        ):
            if column.split()[0] not in existing:
                c.execute("ALTER TABLE runs ADD COLUMN " + column)
        c.execute("""CREATE TABLE IF NOT EXISTS launches(
            id TEXT PRIMARY KEY, created REAL, pid INTEGER, owner INTEGER, born REAL,
            error TEXT, cancelled INTEGER DEFAULT 0)""")


def launch(pid, request):
    proc = psutil.Process()
    with db() as c:
        c.execute(
            "INSERT INTO launches(id,created,pid,owner,born) VALUES (?,?,?,?,?)",
            (request, time.time(), pid, proc.pid, proc.create_time()),
        )


def current(row):
    run = dict(row)
    if not run["closed"] and run.get("owner"):
        try:
            if not alive(run["owner"], run["owner_born"]):
                run["stage"] = "interrupted"
        except (psutil.Error, OSError):
            run["stage"] = "unconfirmed"
    elif not run["closed"] and not run.get("owner"):
        run["stage"] = "unconfirmed"
    return run


CONTEXT_ALERT = (
    "j.kind='observed' AND json_extract(j.result,'$.monitor_tool_visible')=1"
)


def context_alerts(c, key):
    """Count flagged trial logs, including those imported by previous versions."""
    return c.execute(
        f"SELECT count(*) FROM jobs j WHERE j.experiment=? AND {CONTEXT_ALERT}",
        (key,),
    ).fetchone()[0]


def coverage(c, run):
    """Periodic checks only. An exit on the boundary replaces that tick."""
    if run.get("ticks") is None:
        return None
    active = not run["closed"] and run["stage"] in ("initial", "periodic", "watching")
    periods = run["ticks"]
    if active:
        periods = max(periods, int((time.time() - run["created"]) // 3600))
    settled = set()
    stats = {}
    for model in json.loads(run["models"]):
        stats[model] = {
            "fingerprint": dict(
                planned=periods,
                completed=0,
                pending=0,
                missed=0,
                baseline="pending" if active else "missing",
            )
        }
    for row in c.execute(
        """SELECT model,kind,phase,status,due,json_extract(result,'$.timing') timing
        FROM jobs WHERE experiment=? AND phase IN ('initial','periodic')""",
        (run["id"],),
    ):
        item = stats.get(row["model"], {}).get(row["kind"])
        if item is None:
            continue
        ok = row["status"] == "done" and row["timing"] not in (
            "crossed_exit",
            "after_exit",
            "late",
        )
        if row["phase"] == "initial":
            item["baseline"] = (
                "complete"
                if ok
                else ("pending" if active and row["status"] == "running" else "missing")
            )
        else:
            if ok:
                item["completed"] += 1
            if (
                row["status"] != "running"
                and round((row["due"] - run["created"]) / 3600) == periods
            ):
                settled.add(row["model"])
    for name, checks in stats.items():
        for item in checks.values():
            n = item["completed"]
            item["planned"] = max(item["planned"], n)
            remaining = item["planned"] - n
            if (
                active
                and run["stage"] == "periodic"
                and name not in settled
                and remaining
            ):
                item["pending"] = 1
            item["missed"] = remaining - item["pending"]
    return stats


def begin(pid, born, names, effort, image, project, cli=None, request=None):
    key = uuid.uuid4().hex
    with db() as c:
        # The caller holds Monitor's single-instance lock.
        c.execute(
            "UPDATE runs SET stage='interrupted',closed=? WHERE closed IS NULL",
            (time.time(),),
        )
        c.execute(
            "UPDATE jobs SET status='interrupted',end=? WHERE status='running' AND kind='fingerprint'",
            (time.time(),),
        )
        c.execute(
            "INSERT INTO runs(id,project,created,pid,born,models,effort,image,stage,cli) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                key,
                project,
                time.time(),
                pid,
                born,
                json.dumps(names),
                effort,
                image,
                "initial",
                cli,
            ),
        )
        proc = psutil.Process()
        c.execute(
            "UPDATE runs SET owner=?,owner_born=?,request=? WHERE id=?",
            (proc.pid, proc.create_time(), request, key),
        )
    return key


def record(key, model, kind, phase, due, action):
    token = uuid.uuid4().hex
    with db() as c:
        c.execute(
            """INSERT INTO jobs SELECT ?,id,project,?,effort,?,?, 'running',?,?,?,NULL,NULL
                     FROM runs WHERE id=?""",
            (token, model, kind, phase, socket.gethostname(), due, time.time(), key),
        )
    result = {}
    status = "interrupted"
    try:
        action(result)
        status = "done"
    except Exception as exc:
        status = (
            "cancelled"
            if isinstance(exc, Cancelled)
            or isinstance(exc, ProbeError)
            and str(exc) in ("rollout_ended", "expired_window")
            else "failed"
        )
        result["error"] = (
            str(exc) if isinstance(exc, ProbeError) else type(exc).__name__
        )
        if isinstance(exc, StopMonitoring):
            raise
    finally:
        with db() as c:
            c.execute(
                "UPDATE jobs SET end=?,status=?,result=? WHERE id=?",
                (time.time(), status, json.dumps(result), token),
            )


class ProbeError(RuntimeError):
    pass


class StopMonitoring(ProbeError):
    """Stop on authentication, infrastructure or subscription failures."""


class Cancelled(StopMonitoring):
    """The operator stopped this observation. Never schedule an exit round."""


def series(key, names, watch, probe, clock=time.monotonic, *, control=None):
    anchor = clock()
    epoch = time.time()

    def guard():
        if control:
            control.check()

    def elapsed():
        end = getattr(watch, "exit_clock", None)
        return max(0, (end if end is not None else clock()) - anchor)

    def periods():
        value = elapsed() / 3600
        return max(0, math.ceil(value) - 1 if watch.done() else int(value))

    # Only periodic checks rotate. Keep the user's list and both endpoint rounds intact.
    cursor = 0

    def batch(phase, due, tick=0):
        nonlocal cursor
        guard()
        with db() as c:
            c.execute(
                "UPDATE runs SET stage=?,exited=?,ticks=? WHERE id=?",
                (phase, watch.exited_at, periods(), key),
            )

        def stopped():
            guard()
            if phase == "final":
                return False
            if getattr(watch, "before_sample", watch.done)():
                return True
            if phase == "periodic" and elapsed() >= (tick + 1) * 3600:
                raise ProbeError("expired_window")
            return False

        def measure(result):
            try:
                probe(name, "fingerprint", result, stopped)
                guard()
            finally:
                for sample in result.get("samples", []):
                    if "started" not in sample:
                        continue
                    start = sample["started"]
                    exit_time = watch.exited_at
                    sample["timing"] = (
                        "during"
                        if exit_time is None
                        or start + sample.get("duration_s", 0) < exit_time
                        else "after_exit"
                        if start >= exit_time
                        else "crossed_exit"
                    )
                result["timing"] = (
                    "after_exit"
                    if phase == "final"
                    else "crossed_exit"
                    if watch.exited_at is not None
                    else "late"
                    if phase == "periodic" and elapsed() >= (tick + 1) * 3600
                    else "during"
                )

        first = cursor if phase == "periodic" else 0
        for offset in range(len(names)):
            index = (first + offset) % len(names)
            name = names[index]
            guard()
            if phase != "final" and watch.done():
                return
            if phase == "periodic" and elapsed() >= (tick + 1) * 3600:
                return
            record(key, name, "fingerprint", phase, due, measure)
            if phase == "periodic":
                # Give a truncated check a fresh window next time. A single slow
                # first check must never monopolize every subsequent window.
                late = elapsed() >= (tick + 1) * 3600
                cursor = index if late and offset else (index + 1) % len(names)
                if late:
                    return

    batch("initial", epoch)
    previous = 0
    while not watch.done():
        guard()
        with db() as c:
            c.execute(
                "UPDATE runs SET stage='watching',ticks=? WHERE id=?", (periods(), key)
            )
        tick = max(previous + 1, int(elapsed() // 3600))
        while not watch.done():
            delay = 3600 * tick - elapsed()
            if delay <= 0:
                break
            watch.ended.wait(min(delay, 1) if control else delay)
            guard()
        if watch.done():
            break
        if elapsed() < 3600 * tick:
            continue
        previous = max(tick, int(elapsed() // 3600))
        if elapsed() - 3600 * previous <= 60:
            batch(
                "periodic",
                epoch + 3600 * previous,
                previous,
            )
    guard()
    if control and control.path:
        with db() as c:
            c.execute(
                "UPDATE runs SET stage='confirming',ticks=?,exited=? WHERE id=?",
                (periods(), watch.exited_at, key),
            )
        control.confirm_exit()
    elif control:
        control.refresh()
    guard()
    if watch.past_cutoff:
        batch("final", watch.exited_at)
    else:
        with db() as c:
            c.execute(
                "UPDATE runs SET note=?,stage='final',ticks=?,exited=? WHERE id=?",
                (SHORT_RUN_NOTE, periods(), watch.exited_at, key),
            )


def import_logs(key, folder, control=None):
    # Called only after confirmed process exit. Do not follow symlinks or devices.
    root = Path(folder)
    if (
        getattr(root, "is_junction", lambda: False)()
        or root.is_symlink()
        or not root.is_dir()
    ):
        raise ValueError("Expected a local log directory")
    counts = dict(found=0, imported=0, damaged=0, unreadable=0, unrelated=0)

    def failed(exc):
        counts["unreadable"] += 1

    for parent, dirs, files in os.walk(root, followlinks=False, onerror=failed):
        dirs[:] = [
            d
            for d in dirs
            if not (Path(parent) / d).is_symlink()
            and not getattr(Path(parent) / d, "is_junction", lambda: False)()
        ]
        for name in files:
            path = Path(parent) / name
            if path.suffix != ".jsonl" or path.is_symlink() or not path.is_file():
                continue
            if control:
                control.check()
            counts["found"] += 1
            try:
                stats = passive(path)
            except OSError:
                counts["unreadable"] += 1
                continue
            except (ValueError, TypeError, AttributeError, RecursionError) as exc:
                counts[
                    "unrelated"
                    if str(exc) == "No recognized Codex events"
                    else "damaged"
                ] += 1
                continue
            if stats.get("malformed"):
                counts["damaged"] += 1
            else:
                counts["imported"] += 1
            stats["task_id"] = path.relative_to(root).as_posix()
            # Keep recorded log times separate from the cost of importing files.
            stamp = stats.get("observed_start", time.time())
            with db() as c:
                c.execute(
                    """INSERT INTO jobs SELECT ?,id,project,?,?,'observed','postrun',?,?,?,?,?,?
                    FROM runs WHERE id=?""",
                    (
                        uuid.uuid4().hex,
                        stats.get("observed_model") or "unknown",
                        stats.get("observed_effort") or "unknown",
                        "partial" if stats.get("malformed") else "done",
                        socket.gethostname(),
                        stamp,
                        stamp,
                        stats.get("observed_end"),
                        json.dumps(stats),
                        key,
                    ),
                )

    return counts


def report(key):
    with db(True) as c:
        run = dict(c.execute("SELECT * FROM runs WHERE id=?", (key,)).fetchone())
        rows = [
            dict(r)
            for r in c.execute(
                "SELECT * FROM jobs WHERE experiment=? AND kind IN ('fingerprint','observed') ORDER BY rowid",
                (key,),
            )
        ]
        run["coverage"] = coverage(c, run)
        run["context_alerts"] = context_alerts(c, key)
    run["models"] = json.loads(run["models"])
    run["imports"] = json.loads(run.get("imports") or "null")
    body = []
    for row in rows:
        r = row["result"] = json.loads(row["result"] or "{}")
        outcome = r.get("verdict") or r.get("error") or row["status"]
        if row["kind"] == "observed" and r.get("monitor_tool_visible"):
            outcome += " · 检出 Monitor 工具 · " + r.get("task_id", row["id"])
        stamp = dt.datetime.fromtimestamp(row["start"], dt.timezone.utc).isoformat(
            timespec="seconds"
        )
        cells = [
            stamp,
            row["phase"],
            row["model"],
            row["kind"],
            outcome,
            r.get("timing", "—"),
        ]
        body.append(
            "<tr>"
            + "".join("<td>" + html.escape(str(x)) + "</td>" for x in cells)
            + "</tr>"
        )
    (DATA / (key + ".json")).write_text(
        json.dumps(dict(run=run, jobs=rows), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    page = """<!doctype html><meta charset=utf-8><title>ModelTrace Monitor</title>
    <style>body{font:16px system-ui;color:#193241;max-width:1080px;margin:5% auto}table{width:100%;text-align:left;border-collapse:collapse}td,th{padding:12px;border-bottom:1px solid #ddd}th{color:#087563}</style>
    <h1>ModelTrace Monitor</h1>"""
    page += f"<p>{html.escape(run['project'])} · PID {run['pid']} · {run['stage']}</p>"
    if run["context_alerts"]:
        page += (
            f'<p role="alert" style="color:#a63118"><b>答题上下文需复核</b> · '
            f"{run['context_alerts']} 份答题日志出现 Monitor 工具。请检查答题环境中的插件和 MCP 配置。</p>"
        )
    if SHORT_RUN_NOTE in run["note"]:
        page += "<p>未观察到 Harbor 运行超过 30 分钟，已跳过末轮指纹。</p>"
    if run["imports"]:
        page += "<p>日志导入 " + html.escape(json.dumps(run["imports"])) + "</p>"
    for name, checks in (run["coverage"] or {}).items():
        for kind, obj in checks.items():
            n = obj["planned"]
            ratio = (
                f"{obj['completed']}/{n} ({obj['completed'] / n:.1%})"
                if n
                else "尚未到期"
            )
            page += f"<p>{html.escape(name)} · {kind} · 首轮 {obj['baseline']} · 定时覆盖 {ratio} · 漏测 {obj['missed']} 次</p>"
    page += "<p>检测结果仅代表采样时刻。进程退出不代表实验成功。</p><table><tr><th>UTC</th><th>阶段</th><th>模型</th><th>检测</th><th>结果</th><th>采样时段</th></tr>"
    (DATA / (key + ".html")).write_text(
        page + "".join(body) + "</table>", encoding="utf-8"
    )


def watch_job(
    pid,
    born,
    names,
    effort,
    image,
    project,
    probe,
    logs=None,
    cli=None,
    *,
    request=None,
    control=None,
):
    if not alive(pid, born):
        raise ValueError("Harbor exited before monitoring began")
    watch = Watch(pid, born)
    key = begin(pid, born, names, effort, image, project, cli, request)
    thread = threading.Thread(target=watch.poll, daemon=True)
    thread.start()
    state = "interrupted"
    try:
        series(key, names, watch, probe, control=control)
        if control:
            control.check()
        if logs is not None:
            try:
                summary = import_logs(key, logs, control)
                with db() as c:
                    c.execute(
                        "UPDATE runs SET imports=? WHERE id=?",
                        (json.dumps(summary), key),
                    )
                if (
                    summary["damaged"]
                    or summary["unreadable"]
                    or not summary["imported"]
                ):
                    raise ValueError("incomplete log import")
            except (ValueError, OSError):
                with db() as c:
                    c.execute(
                        "UPDATE runs SET note=trim(note || ' log_import_failed') WHERE id=?",
                        (key,),
                    )
        with db(True) as c:
            missing = c.execute(
                "SELECT count(*) FROM jobs WHERE experiment=? AND status NOT IN ('done','cancelled')",
                (key,),
            ).fetchone()[0]
            note = c.execute("SELECT note FROM runs WHERE id=?", (key,)).fetchone()[0]
            checks = coverage(
                c, dict(c.execute("SELECT * FROM runs WHERE id=?", (key,)).fetchone())
            )
        gaps = any(
            item["missed"] or item["baseline"] != "complete"
            for group in (checks or {}).values()
            for item in group.values()
        )
        state = (
            "partial" if gaps or missing or "log_import_failed" in note else "complete"
        )
    except Cancelled:
        state = "cancelled"
        raise
    finally:
        watch.cancel.set()
        thread.join(timeout=2)
        with db() as c:
            c.execute(
                "UPDATE runs SET closed=?,stage=?,exited=? WHERE id=?",
                (time.time(), state, watch.exited_at, key),
            )
        report(key)
    return key
