"""Pure log reader. No storage, scheduler, Codex or MCP initialization."""

from datetime import datetime
import hashlib
import json
import re


def monitor_tool(tool):
    """Inspect structured identifiers only, never task text or tool arguments."""
    return isinstance(tool, dict) and any(
        re.search(
            r"(?:^|__)modeltrace[-_]monitor(?:__|$)", str(tool.get(key, "")), re.I
        )
        for key in ("name", "namespace", "server")
    )


def passive(path):
    info = {"tools": 0, "errors": 0}
    digest = hashlib.sha256()
    seen = False
    times = []
    totals = {}
    keys = (
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
        "total_tokens",
    )

    def usage(obj):
        return {
            k: obj[k]
            for k in keys
            if isinstance(obj, dict) and type(obj.get(k)) is int and 0 <= obj[k] < 2**53
        }

    def label(v):
        return (
            v
            if isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9._-]{1,96}", v)
            else None
        )

    with open(path, "rb") as stream:
        for line in stream:
            digest.update(line)
            line = line.decode("utf-8-sig", errors="replace")
            try:
                event = json.loads(line)
            except ValueError:
                info["malformed"] = info.get("malformed", 0) + 1
                continue
            if not isinstance(event, dict):
                info["malformed"] = info.get("malformed", 0) + 1
                continue
            if event.get("type") in (
                "turn_context",
                "thread.started",
                "turn.completed",
                "turn.failed",
                "session_meta",
                "item.completed",
                "error",
                "response_item",
                "event_msg",
            ):
                seen = True
                try:
                    stamp = datetime.fromisoformat(event["timestamp"])
                    if stamp.tzinfo and 1970 <= stamp.year < 9999:
                        times.append(stamp.timestamp())
                except (KeyError, TypeError, ValueError, OverflowError, OSError):
                    pass
            p = event.get("payload") or {}
            if not isinstance(p, dict):
                info["malformed"] = info.get("malformed", 0) + 1
                continue
            item = event.get("item")
            if p.get("type") == "additional_tools":
                tools = p.get("tools") or []
                if isinstance(tools, list) and any(map(monitor_tool, tools)):
                    info["monitor_tool_visible"] = True
            elif p.get("type") in (
                "function_call",
                "custom_tool_call",
                "mcp_tool_call",
            ):
                if monitor_tool(p):
                    info["monitor_tool_visible"] = True
            elif p.get("type") in ("mcp_tool_call_begin", "mcp_tool_call_end"):
                if monitor_tool(p.get("invocation")):
                    info["monitor_tool_visible"] = True
            if (
                event.get("type") in ("item.started", "item.completed")
                and isinstance(item, dict)
                and item.get("type") == "mcp_tool_call"
                and monitor_tool(item)
            ):
                info["monitor_tool_visible"] = True
                seen = True
            if event.get("type") == "turn_context":
                info.update(
                    observed_model=label(p.get("model")),
                    observed_effort=label(p.get("effort")),
                    tier=label(p.get("service_tier")),
                )
            if p.get("type") == "token_count" and p.get("info"):
                info["usage"] = usage(p["info"].get("total_token_usage")) or info.get(
                    "usage", {}
                )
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
            if event.get("type") == "turn.completed":
                for key, value in usage(event.get("usage")).items():
                    totals[key] = totals.get(key, 0) + value
    if totals and not info.get("usage"):
        info["usage"] = totals
    if times:
        info["observed_start"] = min(times)
        if len(times) > 1:
            info["observed_end"] = max(times)
            info["rollout_duration_s"] = round(max(times) - min(times), 3)
    if not seen:
        raise ValueError(
            "Malformed log" if info.get("malformed") else "No recognized Codex events"
        )
    info["trace_sha256"] = digest.hexdigest()
    return info
