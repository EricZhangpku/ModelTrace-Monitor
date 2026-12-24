<p align="center">
  <img src="github-banner.svg" width="900" alt="ModelTrace Monitor">
</p>

# ModelTrace Monitor

**English** · [简体中文](README.zh-CN.md) · v0.2.0

**ModelTrace Monitor uses behavioral fingerprints to flag possible GPT model switches and identity mismatches during long Harbor rollouts.** If a different model handles the tasks, researchers may attribute the score to the wrong model. If the model changes mid-run, a single score may combine results from several models. Either case weakens the reliability of model comparisons and makes the experiment harder to reproduce.

Monitor collects independent samples and compares their fingerprints with the reference for each requested model. The dashboard shows when mismatches first appeared, whether they persisted, and how many checks were missed. Use the timestamps to identify which Harbor tasks warrant review. A fingerprint mismatch alone cannot establish which model handled a specific task.

**Start Harbor first, then launch Monitor in a separate terminal.** Monitor samples each model at startup and hourly, using a fresh Docker container for every sample. Trial containers need no plugin. Harbor retains control of prompts, tools, timing and scoring. Probes consume subscription quota and may share network and host resources with the evaluation.

[ModelTrace](https://github.com/xqy2006/ModelTrace/tree/9dfc8ae9e6a162b5a7f27e088bf7db7e2ecca6ab) provides the number-selection challenges, attribution algorithm and [reference bank](vendor/data/unified_bank.json) under its [MIT license](vendor/LICENSE). This project adds Harbor process tracking, disposable sampling containers and reporting.

![Dashboard with synthetic data](preview.png)

## First run

Use Python 3.11+, uv and Docker with Linux containers. Run Monitor where it can see the main `harbor run` or `harbor job run` process. For WSL, use the same distribution as Harbor. On a cluster, use the node running the main Harbor process.

If you used an earlier version, read [Upgrading](#upgrading) first. The command line works without installing the MCP plugin. To delegate monitoring to an agent, complete step 1 and follow [Controller integration](#controller-integration).

### 1. Build the image and sign in before the evaluation

Open the Monitor source directory and verify that Docker is connected to a trusted engine. In Windows PowerShell, replace `./modeltrace` with `.\modeltrace.cmd` throughout this guide. On any platform, `uv run --frozen python bridge.py` is an equivalent entry point.

```sh
./modeltrace build
./modeltrace login
./modeltrace check
```

Complete the [Codex device login](https://developers.openai.com/codex/auth/) with the **same ChatGPT account you use for Harbor**. Look for `codex-cli 0.177.3 · ChatGPT`. This confirms the probe client's version and login type. Monitor never reads Harbor's credentials, so you need to verify that the accounts match.

### 2. Start Harbor, then start Monitor

Launch Harbor as usual. Open a second terminal in the Monitor directory and run the following command to open the dashboard.

```sh
./modeltrace start --open
```

Enter comma-separated model IDs. Select the main process by its start time or enter its process ID (PID). Keep this terminal open and save the `Monitor request` ID it prints. The dashboard currently uses Simplified Chinese. `首轮检测` means the first round has started. On shared nodes, use `--no-web` in place of `--open`.

For a noninteractive start, run `./modeltrace list` to find the PID. Replace the example PID and model IDs below with your own.

```sh
./modeltrace start --pid 12345 --models gpt-5.6-sol gpt-6-astra --name study-01 --effort xhigh
```

**To cancel early, press Ctrl+C in Monitor's terminal before stopping Harbor.** If you stop only Harbor, Monitor treats the disappearing process as a normal exit and may spend quota on a final round. See [Cancelling a watch](#cancelling-a-watch) for scripts and controllers.

### 3. Read the results

Select a model in the overview (`监测概览`) to see its latest 24 fingerprints. Check for missing initial or hourly measurements before interpreting the verdict. The leading candidate ranks first among the references. The algorithm accepts it only if it passes the decision thresholds.

| Dashboard verdict | Interpretation |
| --- | --- |
| Match · 匹配 | The algorithm accepted the requested model. |
| Mismatch · 不匹配 | The algorithm accepted a different model. Review adjacent samples and the original records. |
| Inconclusive · 无法归因 | No candidate passed the checks, even if the leading probability was high. |
| Unlisted · 指纹库未收录 | The bank has no entry for the requested model, so a match cannot be assessed. |

Fingerprints describe behavior at the time of sampling. They cannot establish a backend model switch, an account-wide change or a change in scientific task performance on their own.

When monitoring ends, the dashboard server shuts down. The terminal prints the HTML report path. To review past runs, start `./modeltrace serve` in one terminal and run `./modeltrace open` in another. The dashboard listens on loopback at `127.0.0.1:8791` by default. Each server generates a new access link. Keep it private.

## Schedule and cost

For each model, Monitor runs three samples in sequence, each in a fresh container with its own Codex CLI process. It combines the three responses into one attribution. A full round for seven models takes 21 sampling CLI invocations. Service requests and quota usage can differ from that count.

| Event | Action |
| --- | --- |
| Startup checks pass | Begin the first round immediately. |
| Each hour from the start of the first round | Check models in sequence. Rotate the starting point after an unfinished round. Missed rounds are never replayed. |
| Normal exit after more than 30 minutes of confirmed Harbor runtime | Run one final round. |
| Harbor ran for at most 30 minutes or the cutoff could not be confirmed | Skip the final round. |
| Monitor receives a cancellation | Attempt to stop the active sample and skip remaining checks. Work already accepted by the provider may still consume quota. |

For example, suppose Monitor starts 25 minutes into a Harbor run and Harbor exits normally 10 minutes later. No hourly check is due yet. Harbor ran for 35 minutes, so Monitor still performs the final round. On normal exit, Monitor lets the active sample finish, drops pending initial and hourly samples, and labels samples that span the exit.

**Hourly coverage = on-time completions ÷ (on-time completions + missed checks).** Each model has its own count. A full sample set counts even if attribution is inconclusive. Skipped, failed, late and incomplete checks count as missed. Initial, final and in-progress checks are excluded. Older runs without scheduling data have no coverage estimate.

Monitor checks one model at a time. If a check reaches the next hourly boundary, that model goes first in the next scheduled round. If the first model alone uses the entire hour, the next model goes first instead. Rotation helps distribute missed checks. Reduce the model list if rounds regularly exceed one hour. Only one watcher can use a given user profile at a time.

## Cancelling a watch

- **From another terminal**, run `./modeltrace cancel --request REQUEST_ID`, then confirm `cancelled` with `./modeltrace status --request REQUEST_ID`. Substitute the ID printed at startup. With a single active watcher, `./modeltrace cancel` also works. Cancelling Monitor leaves Harbor running.
- **From a controller**, call `cancel(request=...)` and confirm the result with `status(request=...)` before stopping Harbor through your usual workflow.
- **From a cluster or script**, pass `--outcome-file PATH` to Monitor. Choose a new file in an existing private directory outside the trial workspace for each job. Have the job script write `0` or `success` for success and a nonzero exit code or `cancelled` for cancellation. If the result fails to arrive within 30 seconds of process exit, Monitor cancels the watch and skips the final round.

<details>
<summary>Example for a Bash job script</summary>

Place this snippet in the job script immediately before the original Harbor command. Let the script exit with that command's status. Pass the printed path to Monitor with `--outcome-file`.

```sh
result_dir=$(mktemp -d) || exit 1
result="$result_dir/harbor.exit"
printf '%s\n' "$result"
trap 'rc=$?; printf "%s\n" "$rc" > "$result.tmp" && mv "$result.tmp" "$result"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# Run the original Harbor command here.
```

Sending SIGTERM to Monitor also requests cancellation. A forced kill can prevent cleanup and reporting.

</details>

## History and exports

Select a run in `监测批次`. Use `历史查询` to filter by model, time, status and more. Each page shows 150 records. Exports include every matching record.

Use the `request` ID for status and cancellation and the `run_id` for exports. Run the first command with your request ID, then substitute the full `run_id` from its output in the third command. The second command exports fingerprints across all runs. Choose a new filename for each export.

```sh
./modeltrace status --request REQUEST_ID
./modeltrace export csv checks.csv --kind fingerprint
./modeltrace export json results.json --experiment RUN_ID
```

The default directory `~/.modeltrace-monitor/` holds `watch.sqlite`, `RUN_ID.html` and `RUN_ID.json`. The run report includes coverage. The JSON export contains individual records. Both JSON files may contain fingerprint responses. Keep them private. Monitor exits with `0` for completion, `2` for missing checks or incomplete log imports, and `130` for cancellation. Use Harbor's records to determine evaluation success.

**Compare reference banks.** The current bank lists 23 models, including separate entries for GPT-6.2 Astra and GPT-6.3 Astra. The [previous bank](vendor/data/legacy.json) from [ModelTrace 09a0ae5](https://github.com/xqy2006/ModelTrace/tree/09a0ae5009d943aa6cb5dd3c914b83b7e70826ac) lists 22. Switching banks locally rescores each model's latest finished check if it succeeded and all responses are available. Rescoring uses the current algorithm, makes no model calls and preserves the original results. Trend lines are separate for each bank checksum. JSON records include the upstream revision, checksum and attribution criteria.

**Optional trial log summaries.** Monitor ignores trial logs by default. Pass `--logs DIR` at startup to read Codex JSONL files after normal exit and any final checks. Use a directory dedicated to this run. Multiple files for one trial count separately. Monitor stores relative paths, file digests, visible settings, token usage, tool and error counts, and observed time spans. Trial prompts and answers are excluded. Reports count unreadable and damaged files.

**Trial context warning.** If imported logs contain Monitor tool definitions or calls, the overview displays an alert. Click `查看相关日志` to locate the files or select `上下文告警` in history. The run list, HTML report and CLI status show the number of flagged logs. CSV and JSON mark individual records with `monitor_tool_visible`. Review the trial plugin and MCP settings. Missing logs or incomplete tool records cannot rule out a loaded tool.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Harbor is missing from the list | Verify that the main process is running in the same environment. Chat IDs, SSH windows, submission scripts and individual trial PIDs cannot identify the entire job. |
| `starting` or `failed` | Check `status` with the request ID and inspect `reason`. `starting` means preparation is in progress. Unavailable models, unsupported reasoning effort, exhausted quota or an inconclusive quota check stop monitoring. |
| Dashboard unavailable | Check for `--no-web`. Run `./modeltrace open` for the current link. For a port conflict, set the same `MT_PORT` in both terminals before starting and opening the dashboard. |
| Changing `MT_HOME` kept the same login | `MT_HOME` selects the records directory only. To switch accounts, stop monitoring and run `./modeltrace login` again. |

`--effort` sets the reasoning effort for probes only and defaults to `xhigh`. Probes do not request priority service. Monitor stops if the client reports a default tier of `priority` or `fast`. There is no API key fallback.

**On shared computers**, give each researcher a separate OS account, private home and private records directory. Monitor derives the Docker login volume name from the OS user, home directory and a random ID created on first login. Keep `~/.modeltrace-monitor/login-id-v2` in place. Sessions with the same user and home share a login. Docker administrators can access the volumes. Use separate Docker engines or VMs for stronger isolation.

## Upgrading

1. Stop the previous Monitor. Run `uv run --frozen python install.py --check-upgrade` from the Monitor checkout outside the trial workspace. It inspects default and current user-level Codex configurations for active Monitor plugin and MCP registrations without editing them. The `start` command does not run this check automatically.
2. Disable any old registration in the trial profile, repeat the check and start a fresh trial session. Review project configuration and runner-provided tools separately. Keep trial workspaces and temporary directories outside the plugin tree. A parent plugin manifest can affect skill names.
3. Rebuild the image and sign in again. This version never mounts or migrates the old shared volume `modeltrace-gpt-login-v1`. Previous login data, plugin directories and `monitor.sqlite` remain untouched. The dashboard reads `watch.sqlite`. If you lose the local ID file, sign in again.

## Controller integration

To use a controller agent, install Codex CLI and run `uv run --frozen python install.py`. Use the printed `CODEX_HOME` only in a separate controller session. Keep it out of the trial process. Adapt this instruction for the controller by replacing the example model ID.

> List live Harbor processes with `harbor_runs()`. If several are running, ask me to select one. Confirm my approval to spend subscription quota, then call `watch(models=["gpt-5.6-sol"], pid=..., born=...)` with the exact PID and creation time returned for the selected process. Save the returned `request` and use `status(request=...)` to confirm this run has reached the initial round or a later active stage. Report the run ID, state and context alert count. Keep private links and monitoring details out of trial sessions.

Use `no_web=True` on shared nodes and `outcome_file=...` for job outcome files.

## Offline tests

Prepare dependencies in advance. These tests use synthetic data and require no account. Set `BROWSER_BIN` to an installed Chromium browser or Edge. Otherwise the browser suite attempts to install Chromium.

```sh
uv run --frozen python -m unittest discover -s tests -v
uv run --frozen --with playwright python tests/run_browser.py
```

With Codex CLI installed, set `MT_OFFLINE_CLI_TEST=1` and repeat the first command to compare two requests to a local mock service with and without monitoring. CI uses Python 3.13 and Codex CLI 0.177.3. This checks client request construction. Live routing and quota effects remain outside its scope. With the probe image built, run `uv run --frozen python tests/offline_container.py` for short and long jobs in disconnected containers.

## License

[MIT](LICENSE) © 2026 EricZhangpku. Bundled ModelTrace code and reference data retain the [upstream MIT notice](vendor/LICENSE).
