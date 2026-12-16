<p align="center">
  <img src="github-banner.svg" width="900" alt="ModelTrace Monitor">
</p>

# ModelTrace Monitor

**English** · [简体中文](README.zh-CN.md)

**Model behavior monitoring and concurrency control for Codex benchmarks** · v0.1.0

[Methods](#methods) · [Scheduling and overhead](#scheduling) · [Limitations](#validation) · [Setup and integration](#integration) · [Operations](#operations)

## Overview

ModelTrace Monitor builds on [xqy2006/ModelTrace](https://github.com/xqy2006/ModelTrace), which provides the number selection prompts, reference fingerprints, and attribution algorithm. This project adds scheduled sampling, rollout log analysis, repeated testing on a fixed set of questions, shared concurrency limits, and a browser dashboard.

During a long benchmark run, task difficulty, execution settings, and service conditions can all change. A drop in scores alone cannot distinguish these effects. ModelTrace Monitor aligns three observations by model configuration and timestamp. Client logs document execution settings, behavioral fingerprints capture patterns in model outputs, and repeated questions measure performance on identical inputs.

The plugin can run tasks directly or coordinate an existing benchmark runner. Projects that subscribe to the same model ID and reasoning effort share probe results.

## Architecture

A **rollout** is one independent attempt at a benchmark task. The scheduler allocates one concurrency slot per job. The monitor samples each distinct **model ID and reasoning effort** pair. A probe captures behavior at the time of sampling, so several rollouts may share the same observation.

```mermaid
flowchart LR
    A["Agent / CLI"] -->|Register models or submit tasks| Q["SQLite job queue"]
    B["External runner"] -->|Request a slot| Q
    Q --> S["Scheduler"]
    S -->|Mode A| C["Managed rollout"]
    S -->|Mode B| D["External rollout"]
    S --> P["Fingerprint and fixed-question probes"]
    C --> L["Log parser"]
    D -->|If JSONL is available| L
    L --> R["Monitoring records"]
    P --> R
    R --> W["Read-only dashboard"]
```

| Component | Implementation | Responsibilities |
| --- | --- | --- |
| Interfaces | [bridge.py](bridge.py) | Expose registration, submission, and status queries through the Model Context Protocol (MCP) and CLI. Serve read-only dashboard data. |
| Scheduler | [monitor.py](monitor.py) | Manage subscriptions, queues, concurrency slots, heartbeats, and log parsing. |
| Execution engine | [engine.py](engine.py) | Create temporary environments, invoke Codex CLI, collect samples, and score responses. |
| Attribution | [fingerprint.py](vendor/fingerprint.py) · [v6_portable.py](vendor/v6_portable.py) | Generate number selection prompts, estimate candidate probabilities, and determine attribution. |
| Dashboard | [index.html](index.html) | Summarize model status, fingerprint history, fixed-question scores, and job details. |

The browser polls the monitoring service every five seconds. MCP tools return registration counts, job IDs, queue statistics, or the dashboard URL on request. Scheduled probes and browser refreshes run independently of the main conversation. Probe answers and historical records stay out of the conversation unless explicitly retrieved.

<a id="methods"></a>

## Monitoring methods

| Source | Schedule | Measurements | Additional CLI processes |
| --- | --- | --- | --- |
| Rollout logs | After each rollout | Client settings, elapsed time, token usage, tool events, and errors | None |
| Behavioral fingerprints | On registration, then hourly | Attribution decision, top candidate probability, and unknown-source probability | 3 per round |
| Fixed questions | On registration, then every 3 hours | Per-question outcomes and total score | 3 per round |

### Rollout logs and metric definitions

The parser accepts native Codex session JSONL and event streams from `codex exec --json`. Their event schemas differ. Record the log source when comparing runs.

| Metric | Measurement | Interpretation |
| --- | --- | --- |
| Model and reasoning settings | `model`, `effort`, and `service_tier` from the last `turn_context` event | These are client observations. A missing tier leaves the speed setting unconfirmed. |
| Elapsed time | Job completion time minus the time the scheduler granted a slot | Includes process startup and runner overhead. Excludes queue time. |
| Token usage | Last available `total_token_usage` or `usage` field | Aggregation can differ across log formats. Inspect the raw events for multi-turn runs. |
| Tool calls | Recognized function calls or completed command, MCP, search, and file change events | Counts events. Missing events can also produce a zero count. |
| Errors | Error and failure events, including recognized rate-limit signals | A single incident may produce multiple events. |

In Mode B, the monitor retains the task ID, scheduling status, and elapsed time even when no log is supplied. The external runner retains the original trajectories and benchmark scores.

### Behavioral fingerprints and attribution

Each round uses [ModelTrace](vendor/fingerprint.py) to generate three prompts, each executed in a separate process. Each prompt requests a sequence of integers between 1 and 355 inclusive. The three target lengths are sampled without replacement from 308 through 342. For a target length $n$ and a parsed count $k$, each response must satisfy

$$
k \geq \max\left(80,\left\lceil 0.55n \right\rceil\right).
$$

If any response falls below this threshold, the round fails with `short_sample`. A tool call detected during an active probe causes the round to fail with `tool_assisted`. Neither failure counts as a fingerprint mismatch.

Version 0.1.0 uses the default attribution parameters and [reference bank](vendor/data/unified_bank.json) from [ModelTrace commit 09a0ae5](https://github.com/xqy2006/ModelTrace/tree/09a0ae5009d943aa6cb5dd3c914b83b7e70826ac), distributed under the [upstream MIT license](vendor/LICENSE). This snapshot contains number selection statistics for 22 model IDs. The algorithm compares the three new responses against these reference profiles.

`prediction` identifies the highest-ranked candidate. `accepted_model` identifies the candidate the algorithm accepts. The algorithm can return a top candidate while declining to make an attribution.

| Order | Condition | Recorded value | Action |
| --- | --- | --- | --- |
| 1 | The registered model ID is absent from the reference bank. | `unlisted` | Retain candidate information and mark the result as inconclusive. |
| 2 | The ID is present, but the algorithm accepts no candidate. | `unknown` | Mark the result as inconclusive. |
| 3 | The accepted ID matches the registered ID. | `match` | Continue routine sampling. |
| 4 | The algorithm accepts a different ID. | `mismatch` | Wait at least 60 seconds before retesting. Run at most two additional rounds if mismatches persist. |

The monitor compares full model IDs. Aliases, version suffixes, and reference bank coverage can affect the decision. Candidate probabilities describe how the algorithm attributes the sample. They cannot establish how the service routed an individual rollout.

### Fixed questions and scoring

Three questions cover integer arithmetic, Python code comprehension, and ordering constraints. Each runs in a separate process and requests only the answer. The scorer strips leading and trailing whitespace, then awards one point for an exact string match. It records each outcome and a total from 0 to 3.

Repeating identical questions controls for differences in item difficulty between observations. The three questions cover a narrow range of skills, and formatting differences can cost points. Assessing domain-specific performance requires the original responses, independent benchmark scores, and comparable repeated trials.

<a id="scheduling"></a>

## Scheduling and overhead

### Concurrency control

The scheduler checks capacity and claims a job in a single SQLite write transaction. Defaults allow **4 concurrent jobs globally**, **2 per model ID**, and **1 active probe round across all configurations**. Probes and rollouts share the global capacity. The scheduler starts at most one job per iteration, then waits one second.

Due probes take priority. For a new configuration with no prior observations, regular jobs wait until the first fingerprint and fixed-question rounds have each completed or failed. A fingerprint mismatch triggers a retest. A recognized rate-limit signal pauses dispatch while running jobs continue.

Jobs send a heartbeat every 15 seconds. The scheduler marks a job as lost after more than 120 seconds without a heartbeat. The underlying process may still be running, so check its status before resuming dispatch. Concurrency limits apply only to jobs sharing the scheduling database. They do not constrain independent clients or individual network requests within a CLI process.

### Estimated sampling overhead

Let $M$ denote the number of distinct model configurations. Initial sampling includes one fingerprint round and one fixed-question round per configuration. Each subsequent three-hour period includes three fingerprint rounds and one fixed-question round. Assuming all rounds complete without retries or scheduling delays, the expected process counts are

$$
C_{\mathrm{initial}} = 6M, \qquad
C_{\mathrm{3h}} = (3\times3 + 1\times3)M = 12M.
$$

| Configurations | Initial sampling | Each subsequent 3-hour period | Subsequent hourly average |
| ---: | ---: | ---: | ---: |
| 1 | 6 | 12 | 4 |
| 7 | 42 | 84 | 28 |

These figures count **Codex CLI process launches**. A process may make multiple service requests. Measure token consumption and subscription usage separately. A mismatch can add up to six launches across two retests. The scheduler measures the next interval from the start of the previous round. Retries, queueing, pauses, and system sleep can shift the schedule. Use recorded timestamps in analyses.

## Dashboard and review workflow

![Dashboard showing seven simulated model configurations](preview.png)

*Figure 1. The dashboard displays simulated model names, job counts, and measurements. The current interface is in Simplified Chinese.*

In Figure 1, `demo-beta` has two consecutive fingerprint mismatches and a fixed-question score that fell from 3 to 2. Either observation independently triggers review. `demo-gamma` still scores 3, but the fingerprint algorithm declined attribution, so its status is inconclusive.

The overview prioritizes configurations that need review, including fingerprint mismatches, scores below 3, failed probes, and recent job anomalies. In the absence of those conditions, missing samples, inconclusive attribution, and stale results appear as pending confirmation. Fingerprints become stale after two hours and fixed-question scores after six hours.

Each history strip shows up to 24 fingerprint rounds, newest on the right. Each colored cell represents one round, including retests, so adjacent cells can span unequal intervals. Select a model to inspect candidate probabilities, the last five fixed-question scores, and related jobs. The job history shows up to 150 records and supports filtering by model, job type, and status.

When reviewing a change, check the logged model ID, reasoning effort, and errors first. Compare probe timestamps, attribution decisions, and individual question outcomes against benchmark scores from the same period. The dashboard keeps these observations separate so each can be examined on its own.

<a id="validation"></a>

## Scope and limitations

Fingerprinting and repeated questions help identify periods that warrant investigation. Probes run in independent sessions and cannot identify the backend model that served each concurrent task. For comparisons across batches, hold the Codex CLI version, model ID, reasoning effort, service tier, runner version, and reference bank version constant. Retain the actual sampling timestamps.

[Functional tests](tests/test_local.py) and [browser tests](tests/dashboard.py) cover scheduling, log parsing, scoring, and dashboard interactions with simulated inputs. False positive and false negative rates for live attribution and the effect of probing on benchmark throughput remain unmeasured.

<a id="integration"></a>

## Setup and integration

### Requirements and startup

The project targets macOS and requires Python 3.11 or later, uv, and an authenticated Codex CLI. Run these commands from the repository root.

```sh
uv sync --frozen
sh install.sh
uv run python bridge.py serve
```

Skip `sh install.sh` if you only need the CLI or Python interface. After plugin installation, start a new Codex session to load it. Keep the service running and use `uv run python bridge.py open` in another terminal to open the dashboard. Closing the browser leaves scheduling active.

Managed rollouts and active probes use separate working directories and temporary `CODEX_HOME` directories. The runner copies the existing `auth.json` file for authentication. Environments that rely exclusively on the system keychain or custom authentication require separate compatibility checks.

### Register a project

**Registration schedules active probes for new configurations as soon as the scheduler is running. These probes consume quota.** Registration alone does not submit benchmark rollouts. Replace `model-a` and `model-b` with valid model IDs.

```sh
uv run python bridge.py start paper model-a model-b
```

Agents can call `start(project="paper", models=["model-a", "model-b"], effort="xhigh")` over MCP. Each call replaces the project's entire model list. Removing a model or changing its reasoning effort cancels queued jobs for the affected configuration in that project. The default reasoning effort is `xhigh`.

> **Example agent instruction**  
> Register model-a and model-b for project paper with xhigh reasoning effort. Start scheduled probes and use Mode B to integrate the existing runner. Do not submit benchmark tasks yet. Return only the number of registered models and the dashboard URL.

### Mode A · Managed rollouts

Use Mode A for tasks that require only a text prompt. The following command submits one rollout.

```sh
echo 'Calculate 23 × 17. Return only the integer.' | uv run python bridge.py submit paper model-a
```

The equivalent MCP call is `submit(project="paper", model="model-a", prompt="Calculate 23 × 17. Return only the integer.")`. It returns a job ID. The runner stores the answer, prompt, event stream, and error log under that ID. Successful runs also retain the working directory.

### Mode B · External runner

Use Mode B if your benchmark already handles data loading, sandboxing, and scoring. Add the repository root to the runner's Python module search path. Acquire one slot around each single-task execution.

```python
from monitor import acquire_slot

with acquire_slot("paper", "model-a", "case-001", trace="case-001.jsonl") as job_id:
    run_one_case()  # Replace with your runner's single-task function.
```

Each parallel task requests its own slot. The default wait timeout is one hour. The function must wait for child processes to exit and raise an exception on failure. Pass the unique JSONL file for the task as `trace`. The monitor parses it when the context exits. Omit `trace` to record scheduling information alone.

The external runner controls model settings, sandbox permissions, and scoring. If probes and external tasks use different service endpoints or runtime settings, record both configurations and account for those differences when interpreting results.

<a id="operations"></a>

## Operations

### Scheduler commands

```sh
uv run python bridge.py status             # Count jobs by status
uv run python bridge.py open               # Open the dashboard in the default browser
uv run python bridge.py limits 2 1 pause   # Set global and per-model limits to 2 and 1, then pause dispatch
uv run python bridge.py limits 2 1 resume  # Resume with those limits
uv run python bridge.py stop paper         # Unsubscribe the project and cancel its queued jobs
```

Agents can call `status()`, `dashboard()`, and `stop(project="paper")`. Unsubscribing leaves running jobs active. Once the last project unsubscribes from a configuration, the scheduler stops scheduling new probes for it.

### Data management

The scheduler, MCP service, and external runner must share a data directory. Set `MT_HOME` to override its location. Run records may contain private prompts, answers, and trajectories. Store them outside the public repository and restrict access from benchmark sandboxes.
