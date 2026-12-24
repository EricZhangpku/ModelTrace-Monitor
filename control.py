"""Local watcher lifecycle. No control signal is ever sent to Harbor."""

import contextlib
import signal
import sqlite3
import threading
import time
from pathlib import Path

import psutil

import monitor as m


def status(request=None):
    with m.db(True) as c:
        if request:
            row = c.execute("SELECT * FROM launches WHERE id=?", (request,)).fetchone()
        else:
            row = c.execute(
                "SELECT * FROM launches ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        if not row:
            if request:
                return dict(stage="not_found", request=request)
            previous = c.execute(
                "SELECT * FROM runs ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            return m.current(previous) if previous else dict(stage="idle")
        request = row["id"]
        run = c.execute("SELECT * FROM runs WHERE request=?", (request,)).fetchone()
        alerts = m.context_alerts(c, run["id"]) if run else 0
    state = dict(request=request, pid=row["pid"], monitor_pid=row["owner"])
    if run:
        state.update(
            run_id=run["id"], stage=m.current(run)["stage"], context_alerts=alerts
        )
        if row["error"]:
            state["reason"] = row["error"]
    elif row["error"]:
        state.update(
            stage="cancelled" if row["error"] == "cancelled" else "failed",
            reason=row["error"],
        )
    elif not row["owner"]:
        state.update(
            stage="starting" if time.time() - row["created"] < 30 else "interrupted"
        )
    else:
        try:
            state.update(
                stage="starting"
                if m.alive(row["owner"], row["born"])
                else "interrupted"
            )
        except (psutil.Error, OSError):
            state.update(stage="unconfirmed")
    return state


def cancel(request=None):
    with m.db() as c:
        c.execute("BEGIN IMMEDIATE")
        if not request:
            row = c.execute("""SELECT l.id FROM launches l LEFT JOIN runs r ON r.request=l.id
                WHERE r.closed IS NULL AND l.error IS NULL AND l.cancelled=0
                ORDER BY r.id IS NULL,l.rowid DESC LIMIT 1""").fetchone()
            if not row:
                return dict(cancel_requested=False)
            request = row["id"]
        count = c.execute(
            """UPDATE launches SET cancelled=1 WHERE id=? AND error IS NULL
            AND NOT EXISTS(SELECT 1 FROM runs WHERE request=? AND closed IS NOT NULL)""",
            (request, request),
        ).rowcount
    return dict(request=request, cancel_requested=bool(count))


class Control:
    def __init__(self, request, outcome=None):
        self.request = request
        self.path = Path(outcome) if outcome else None
        self.stop = threading.Event()
        self.finished = threading.Event()
        self.reason = "cancelled"
        if self.path and (self.path.exists() or not self.path.parent.is_dir()):
            raise ValueError(
                "Choose a new outcome file in an existing private directory"
            )

    def outcome(self):
        if self.path is None:
            return "automatic"
        try:
            if self.path.is_symlink() or not self.path.is_file():
                return "invalid" if self.path.exists() else "waiting"
            with self.path.open("rb") as f:
                value = f.read(64).strip()
        except OSError:
            return "invalid"
        if value in (b"0", b"success"):
            return "success"
        return "cancelled" if value else "waiting"

    def refresh(self):
        if self.stop.is_set():
            return
        try:
            with m.db(True) as c:
                row = c.execute(
                    "SELECT cancelled FROM launches WHERE id=?", (self.request,)
                ).fetchone()
            if not row or row[0] or self.outcome() in ("invalid", "cancelled"):
                self.stop.set()
        except (OSError, sqlite3.Error):
            self.reason = "control_unavailable"
            self.stop.set()

    def poll(self):
        while not self.finished.wait(0.25):
            self.refresh()
            if self.stop.is_set():
                return

    def check(self):
        if self.stop.is_set():
            raise m.Cancelled(self.reason)

    def confirm_exit(self, timeout=30):
        self.refresh()
        self.check()
        if not self.path:
            return
        deadline = time.monotonic() + timeout
        while True:
            self.check()
            value = self.outcome()
            if value == "success":
                return
            if value != "waiting":
                raise m.Cancelled("cancelled")
            if time.monotonic() >= deadline:
                raise m.Cancelled("exit_unconfirmed")
            self.stop.wait(0.1)

    @contextlib.contextmanager
    def listen(self):
        previous = {}
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, lambda *_: self.stop.set())
        thread = threading.Thread(target=self.poll, daemon=True)
        thread.start()
        try:
            yield self
        finally:
            self.finished.set()
            thread.join(timeout=2)
            for sig, handler in previous.items():
                signal.signal(sig, handler)
