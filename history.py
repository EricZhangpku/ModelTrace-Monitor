"""Read-only history queries and streaming export. Exclude the contents of Harbor traces."""

import csv
import io
import json
import math
import sqlite3
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

import monitor as m

routes = APIRouter()
columns = "j.*"
order = " ORDER BY coalesce(j.start,j.due) DESC,j.rowid DESC"


def filters(
    experiment: str = "",
    project: str = "",
    model: str = "",
    effort: str = "",
    kind: str = "",
    status: str = "",
    worker: str = "",
    q: str = "",
    since: float | None = None,
    until: float | None = None,
    snapshot: int = Query(0, ge=0, le=9223372036854775807),
):
    clauses = ["j.kind IN ('fingerprint','observed')"]
    args = []
    if kind == "context_alert":
        clauses.append(m.CONTEXT_ALERT)
        kind = ""
    for field, value in [
        ("model", model),
        ("effort", effort),
        ("kind", kind),
        ("status", status),
        ("worker", worker),
    ]:
        if value:
            clauses.append("j." + field + "=?")
            args.append(value)
    if project:
        clauses.append("j.project=?")
        args.append(project)
    if experiment:
        clauses.append("j.experiment=?")
        args.append(experiment)
    if q:
        clauses.append(
            """(instr(j.id,?)>0 OR instr(json_extract(j.result,'$.task_id'),?)>0)"""
        )
        args.extend([q, q])
    if any(t is not None and not math.isfinite(t) for t in [since, until]) or (
        since is not None and until is not None and until <= since
    ):
        raise HTTPException(422, "Invalid time range")
    for op, t in [(">=", since), ("<", until)]:
        if t is not None:
            clauses.append("coalesce(j.start,j.due)" + op + "?")
            args.append(t)
    if not snapshot:
        with m.db(True) as c:
            snapshot = c.execute("SELECT coalesce(max(rowid),0) FROM jobs").fetchone()[
                0
            ]
    clauses.append("j.rowid<=?")
    args.append(snapshot)
    return " FROM jobs j WHERE " + " AND ".join(clauses), args


def record(row):
    r = dict(row)
    r["result"] = json.loads(r["result"] or "{}")
    r["duration_s"] = (
        round(r["end"] - r["start"], 3) if r["end"] and r["start"] else None
    )
    return r


def public_record(row):
    r = record(row)
    r["result"].pop("samples", None)
    return r


@routes.get("/catalog")
def catalog():
    with m.db(True) as c:
        return dict(
            experiments=[
                m.current(r)
                for r in c.execute(f"""SELECT r.*,count(j.id) AS total,
                count(CASE WHEN {m.CONTEXT_ALERT} THEN 1 END) AS context_alerts
                FROM runs r LEFT JOIN jobs j ON j.experiment=r.id AND j.kind IN ('fingerprint','observed') GROUP BY r.id ORDER BY r.created DESC""")
            ],
            workers=[
                r[0]
                for r in c.execute(
                    "SELECT DISTINCT worker FROM jobs WHERE kind IN ('fingerprint','observed') AND worker IS NOT NULL ORDER BY worker"
                )
            ],
            configs=[
                dict(r)
                for r in c.execute(
                    "SELECT DISTINCT model,effort FROM jobs WHERE kind IN ('fingerprint','observed') ORDER BY model,effort"
                )
            ],
        )


@routes.get("/history")
def history(
    page: int = Query(1, ge=1),
    size: int = Query(150, ge=1, le=500),
    query=Depends(filters),
):
    sql, args = query
    with m.db(True) as c:
        total = c.execute("SELECT count(*)" + sql, args).fetchone()[0]
        page = min(page, max(1, (total + size - 1) // size))
        rows = c.execute(
            "SELECT " + columns + sql + order + " LIMIT ? OFFSET ?",
            [*args, size, (page - 1) * size],
        )
        return dict(
            total=total,
            page=page,
            snapshot=args[-1],
            jobs=[public_record(r) for r in rows],
        )


# Whitelist expressions rather than interpolating arbitrary JSON paths into SQL.
metrics = {
    "probability": ("json_extract(result,'$.probability')", "kind='fingerprint'"),
    "unknown": ("json_extract(result,'$.unknown')", "kind='fingerprint'"),
    "duration": (
        "json_extract(result,'$.rollout_duration_s')",
        "kind='observed'",
    ),
    "tools": (
        "json_extract(result,'$.tools')",
        "kind='observed'",
    ),
    "input": (
        "json_extract(result,'$.usage.input_tokens')",
        "kind='observed'",
    ),
    "output": (
        "json_extract(result,'$.usage.output_tokens')",
        "kind='observed'",
    ),
    "mismatch": (
        "json_extract(result,'$.verdict')='mismatch'",
        "kind='fingerprint' AND json_extract(result,'$.verdict') IN ('match','mismatch')",
    ),
}


@routes.get("/trend")
def trend(metric: str = "probability", query=Depends(filters)):
    if metric not in metrics:
        raise HTTPException(422, "Unknown metric")
    sql, args = query
    value, where = metrics[metric]
    bank = (
        "coalesce(json_extract(result,'$.bank_sha256'),'legacy')"
        if metric in ("probability", "unknown", "mismatch")
        else "NULL"
    )
    sql += f" AND ({where}) AND j.status='done' AND ({value}) IS NOT NULL"
    with m.db(True) as c:
        first, last = c.execute(
            "SELECT min(coalesce(start,due)),max(coalesce(start,due))" + sql, args
        ).fetchone()
        if first is None:
            return dict(points=[], width=0)
        width = max(1, math.ceil((last - first) / 100))
        points = [
            dict(r)
            for r in c.execute(
                f"""SELECT model,effort,{bank} AS bank,cast((coalesce(start,due)-?)/? as integer) as bucket,
            min(coalesce(start,due)) as t,max(coalesce(start,due)) as last,avg({value}) as value,count(*) as n"""
                + sql
                + " GROUP BY model,effort,bank,bucket ORDER BY model,effort,bank,bucket",
                [first, width, *args],
            )
        ]
        return dict(points=points, width=width)


fields = "id experiment project worker model effort kind phase status due start end duration_s rollout_duration_s trace_sha256 task_id observed_model observed_effort tier tools errors error rate_limit timing malformed verdict accepted top probability unknown modeltrace_commit bank_sha256 runner_up runner_up_probability reject_reason input_tokens cached_input_tokens output_tokens reasoning_output_tokens total_tokens monitor_tool_visible".split()


def cell(value):
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and (
        value.lstrip().startswith(("=", "+", "-", "@"))
        or value.startswith(("\t", "\r", "\n"))
    ):
        return "'" + value
    return value


def csv_row(row):
    result = row["result"]
    flat = {**row, **result, **(result.get("usage") or {})}
    for field in ["due", "start", "end"]:
        if flat[field] is not None:
            flat[field] = datetime.fromtimestamp(flat[field], timezone.utc).isoformat()
    return [cell(flat.get(k)) for k in fields]


def stream(fmt, query):
    sql, args = query
    if fmt == "csv":
        buf = io.StringIO(newline="")
        writer = csv.writer(buf)
        writer.writerow(fields)
        yield "\ufeff" + buf.getvalue()
    else:
        yield "["
    # StreamingResponse may resume this iterator on a different thread.
    c = sqlite3.connect(
        (m.DATA / m.DATABASE).as_uri() + "?mode=ro",
        uri=True,
        timeout=15,
        check_same_thread=False,
    )
    c.row_factory = sqlite3.Row
    try:
        cur = c.execute("SELECT " + columns + sql + order, args)
        first = True
        while rows := cur.fetchmany(256):
            if fmt == "csv":
                buf.seek(0)
                buf.truncate()
                writer.writerows(csv_row(record(r)) for r in rows)
                yield buf.getvalue()
            else:
                yield ("" if first else ",") + ",".join(
                    json.dumps(record(r), ensure_ascii=False) for r in rows
                )
                first = False
        if fmt == "json":
            yield "]"
    finally:
        c.close()


@routes.get("/export/{fmt}")
def export(fmt: str, query=Depends(filters)):
    if fmt not in ("csv", "json"):
        raise HTTPException(404)
    return StreamingResponse(
        stream(fmt, query),
        media_type="text/csv" if fmt == "csv" else "application/json",
        headers={
            "Content-Disposition": f'attachment; filename="modeltrace-{int(time.time())}.{fmt}"',
            "Cache-Control": "no-store",
        },
    )


def export_cli(argv):
    """Export without a running web service, including on headless nodes."""
    import argparse

    parser = argparse.ArgumentParser(prog="bridge.py export")
    parser.add_argument("format", choices=("csv", "json"))
    parser.add_argument("path", type=m.Path)
    for name in (
        "project",
        "experiment",
        "worker",
        "model",
        "effort",
        "kind",
        "status",
        "q",
    ):
        parser.add_argument("--" + name, default="")
    for name in ("since", "until"):
        parser.add_argument("--" + name, type=float, help="Unix seconds")
    args = vars(parser.parse_args(argv))
    path = args.pop("path")
    fmt = args.pop("format")
    try:
        query = filters(**args, snapshot=0)
    except HTTPException as exc:
        parser.error(exc.detail)
    try:
        with path.open("x", encoding="utf-8", newline="") as output:
            output.writelines(stream(fmt, query))
    except FileExistsError:
        parser.error("Choose a new file path to avoid overwriting an existing export.")


@routes.get("/overhead")
def overhead(query=Depends(filters)):
    sql, args = query
    with m.db(True) as c:
        return dict(
            c.execute(
                """SELECT count(*) rounds,coalesce(sum(status='failed'),0) failures,
            coalesce(sum(json_array_length(result,'$.samples')),0) calls,
            sum(end-start) duration_s,
            sum(json_extract(result,'$.usage.cached_input_tokens')) cached_input_tokens,
            sum(json_extract(result,'$.usage.reasoning_output_tokens')) reasoning_output_tokens,sum(json_extract(result,'$.usage.input_tokens')) input_tokens,
            sum(json_extract(result,'$.usage.output_tokens')) output_tokens"""
                + sql
                + " AND kind='fingerprint' AND end IS NOT NULL",
                args,
            ).fetchone()
        )
