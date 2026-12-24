<p align="center">
  <img src="github-banner.svg" width="900" alt="ModelTrace Monitor">
</p>

# ModelTrace Monitor

[English](README.md) · **简体中文** · v0.2.0

**在持续数小时甚至数天的 Harbor 评测（rollout）中，ModelTrace Monitor 通过行为指纹监测 GPT 模型中途切换或身份不符的迹象。** 如果实际答题的模型与指定模型不同，研究者就可能把成绩归给错误的模型。若模型在评测中途发生切换，一个总分就可能混合多个模型的答题结果。这两种情况都会降低模型间比较的可信度，也让实验更难复现。

Monitor 通过独立采样，将回答的行为指纹与指定模型的参考指纹进行比对。你可以在仪表盘上查看何时首次出现不匹配、之后是否持续，以及漏测了多少次，再对照 Harbor 的任务时间线，找出需要复核的题目。仅凭指纹不匹配，无法确定某道题实际由哪个模型作答。

**先启动 Harbor，再另开终端启动 Monitor。** Monitor 在启动时和此后每小时独立采样，每次都使用全新的 Docker 容器。答题容器无需安装插件，原有的提示词、工具、计时和评分流程保持不变。采样会消耗订阅额度，也可能与评测共用网络和机器资源。

[ModelTrace](https://github.com/xqy2006/ModelTrace/tree/9dfc8ae9e6a162b5a7f27e088bf7db7e2ecca6ab) 提供数字选择题、归因算法和[指纹参考库](vendor/data/unified_bank.json)，沿用[上游 MIT 许可](vendor/LICENSE)。本项目负责跟踪 Harbor 进程、在独立容器中采样和展示结果。

![仪表盘示例，使用模拟数据](preview.png)

## 第一次使用

准备 Python 3.11 或更高版本、uv 和能运行 Linux 容器的 Docker。选择能看到 `harbor run` 或 `harbor job run` 主进程的环境。Harbor 在 WSL 中运行时，请使用同一 WSL 发行版。在集群上，请使用运行 Harbor 主进程的节点。

使用过旧版的用户请先看[升级说明](#升级说明)。只用命令行时，无须安装 MCP 插件。希望让 Agent 操作时，请先完成第 1 步，再按[主控 Agent](#主控-agent) 的说明配置。

### 1. 在评测前构建镜像并登录

进入 Monitor 源码目录，确认 Docker 连接的是可信环境，再运行以下命令。Windows PowerShell 用户请将文中所有 `./modeltrace` 换成 `.\modeltrace.cmd`。各平台也可以用 `uv run --frozen python bridge.py` 代替 `./modeltrace`。

```sh
./modeltrace build
./modeltrace login
./modeltrace check
```

按提示完成 [Codex 设备登录](https://developers.openai.com/codex/auth/)，选择**与 Harbor 评测相同的 ChatGPT 账号**。如果终端显示 `codex-cli 0.177.3 · ChatGPT`，说明监测端的登录类型和客户端版本检查通过。Monitor 不读取 Harbor 的凭据，两个账号是否一致需要你确认。

### 2. 先运行 Harbor，再启动监测

按原来的方式启动 Harbor。另开终端，进入 Monitor 目录，运行以下命令打开仪表盘。

```sh
./modeltrace start --open
```

输入模型 ID，多个模型用逗号分隔。根据启动时间选择主进程，或输入进程号（PID）。保持监测终端开启，记下它打印的 `Monitor request` 编号。仪表盘显示「首轮检测」后，监测已经开始。共享节点可用 `--no-web` 替代 `--open`。

也可以先运行 `./modeltrace list` 查看候选进程，再用一条命令指定进程和模型。请把示例中的 PID 和模型换成实际值。

```sh
./modeltrace start --pid 12345 --models gpt-5.6-sol gpt-6-astra --name study-01 --effort xhigh
```

**需要中途取消时，先在 Monitor 窗口按 Ctrl+C，再停止 Harbor。** 只关掉 Harbor，Monitor 会把进程消失当作正常退出，可能额外消耗一轮额度。[脚本和主控 Agent 的取消方式见下文](#如何取消监测)。

### 3. 查看结果

点击「监测概览」中的模型，查看最近 24 次指纹。先看首轮是否完整、定时检测是否漏测，再看归因。首选候选是算法排名第一的模型。只有通过判定条件，算法才会接受它。

| 仪表盘结果 | 含义 |
| --- | --- |
| 匹配 | 算法接受了你指定的模型 |
| 不匹配 | 算法接受了另一个模型。建议对照相邻时段和原始记录复核 |
| 无法归因 | 没有候选通过判定条件，即使首选候选的概率很高 |
| 指纹库未收录 | 参考库中没有你指定的模型，无法据此判定是否匹配 |

指纹只反映采样时的回答特征。仅凭它无法确认服务端是否切换了模型、整个账号是否受到影响，或模型解决科研问题的能力是否变化。

监测结束后，本次仪表盘服务会关闭。终端会显示 HTML 报告的路径。要重看历史批次，在一个终端运行 `./modeltrace serve`，再在另一个终端运行 `./modeltrace open`。仪表盘默认只监听本机 `127.0.0.1:8791`，每次启动都会生成新的私有链接，请勿转发。

## 采样时间与费用

每轮检测中，Monitor 为每个模型采样 3 次，每次在新容器里运行一次 Codex CLI，再根据 3 份回答做一次归因。测完 7 个模型要启动 21 次 Codex CLI。服务端收到的请求数和实际消耗的额度不能直接从启动次数推算。

| 时机 | Monitor 的操作 |
| --- | --- |
| 启动检查通过 | 立即开始首轮采样 |
| 从首轮开始，每满 1 小时 | 逐个检测模型。上一轮没测完时，下一轮调整起点，不补发过期检测 |
| Harbor 正常退出，已确认主进程运行超过 30 分钟 | 加测一轮指纹 |
| Harbor 运行不超过 30 分钟，或无法确认已超过 30 分钟 | 跳过末轮 |
| Monitor 收到取消通知 | 尝试停止当前采样，跳过余下检测。服务端已接收的请求仍可能消耗额度 |

例如，Harbor 已运行 25 分钟时才启动 Monitor，10 分钟后 Harbor 正常退出。此时尚未到第一次定时检测，但 Harbor 共运行了 35 分钟，仍会加测末轮。正常退出时，Monitor 允许当前一次采样结束，取消尚未开始的首轮和定时采样，并标出在 Harbor 退出前开始、退出后才结束的采样。

**定时覆盖率 = 按时完成次数 ÷（按时完成次数 + 漏测次数）。** 每个模型单独计数。完整采样后即使无法归因也算已测。跳过、失败、超时或未完成的到期检测算漏测。首轮、末轮和正在检测的轮次不计入分母。旧批次缺少计划数据时显示「暂无记录」。

Monitor 一次只测一个模型。如果某个模型采样时已经到了下一小时，下一轮优先从这个模型开始。如果首个模型就用完了整小时，下一轮从它的下一个模型开始。轮换能减少同一批模型反复漏测的情况。若一轮经常超过一小时，建议减少同批模型数。每个用户主目录同时只能运行一个监测进程。

## 如何取消监测

- **从另一个终端取消**，运行 `./modeltrace cancel --request REQUEST_ID`，再用 `./modeltrace status --request REQUEST_ID` 确认状态为 `cancelled`。将 `REQUEST_ID` 换成启动时打印的编号。只有一项监测时也可运行 `./modeltrace cancel`。取消 Monitor 不会停止 Harbor。
- **由主控 Agent 取消**，调用 `cancel(request=...)`，再用 `status(request=...)` 确认结果。请先确认监测已取消，再按原流程停止 Harbor。
- **由集群或脚本通知**，启动 Monitor 时加 `--outcome-file PATH`。选用答题目录以外的私有目录，每批指定一个尚不存在的文件。让作业脚本在退出时向该文件写入 `0` 或 `success` 表示成功，写入非零退出码或 `cancelled` 表示取消。主进程退出后等待 30 秒仍未收到结果，Monitor 会取消监测并跳过末轮。

<details>
<summary>Bash 作业脚本示例</summary>

把以下代码放在已有作业脚本中，紧接着运行原有的 Harbor 命令，让脚本用该命令的退出码结束。启动 Monitor 时将脚本打印的完整路径传给 `--outcome-file`。

```sh
result_dir=$(mktemp -d) || exit 1
result="$result_dir/harbor.exit"
printf '%s\n' "$result"
trap 'rc=$?; printf "%s\n" "$rc" > "$result.tmp" && mv "$result.tmp" "$result"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# 在这里运行原有的 Harbor 命令
```

也可以向 Monitor 发送 SIGTERM 请求取消。强制杀死 Monitor 可能导致容器未清理或报告未写出。

</details>

## 历史查询和导出

在「监测批次」选择一次评测，在「历史查询」按模型、时间、状态等条件筛选。每页显示 150 条，导出包含符合条件的所有记录。

命令行中的 `request` 用于查状态和取消，`run_id` 用于按批次导出。请把 `REQUEST_ID` 换成启动时打印的编号，将查询结果中的完整 `run_id` 填入 `RUN_ID`。下例中的 CSV 包含所有批次的指纹，JSON 只包含指定批次的记录。每次导出请使用新文件名。

```sh
./modeltrace status --request REQUEST_ID
./modeltrace export csv checks.csv --kind fingerprint
./modeltrace export json results.json --experiment RUN_ID
```

默认目录 `~/.modeltrace-monitor/` 保存 `watch.sqlite` 和每批的 `RUN_ID.html`、`RUN_ID.json`。批次报告包含覆盖率，导出的 JSON 是逐条记录。两种 JSON 都可能包含指纹回答，请妥善保管。监测命令退出码为 `0` 表示监测完成，`2` 表示有缺测或日志导入不完整，`130` 表示已取消。实验成绩请查看 Harbor。

**对比参考库。** 新版参考库收录 23 个模型，分别列出 GPT-6.2 Astra 和 GPT-6.3 Astra。[旧版参考库](vendor/data/legacy.json)来自 [ModelTrace 09a0ae5](https://github.com/xqy2006/ModelTrace/tree/09a0ae5009d943aa6cb5dd3c914b83b7e70826ac)，收录 22 个模型。切换参考库时，仪表盘用当前算法在本机复算各模型最近一轮已结束的检测，前提是该轮成功且回答齐全。复算不调用模型，也不覆盖原始记录。历史趋势按参考库校验值分开绘制。JSON 中保留上游版本、校验值和归因条件。

**可选的答题日志统计。** 默认不读取答题日志。启动时加 `--logs DIR`，Monitor 会在正常退出并处理完末轮后读取指定目录中的 Codex JSONL。请只放本批日志，同一题的多份文件会分别计数。记录包含相对路径、文件摘要、可见配置、token 用量、工具和错误次数、日志覆盖的时间跨度，不保存正式题目和回答。报告列出损坏或无法读取的文件数。

**答题上下文需复核。** 导入的日志中出现 Monitor 工具定义或调用记录时，概览会显示告警。点击「查看相关日志」可定位文件，也可以在「历史查询」里选择「上下文告警」。批次页、HTML 报告和命令行状态会显示涉及的日志份数。CSV 和 JSON 中的 `monitor_tool_visible` 标记对应记录。请检查答题环境中的插件和 MCP 配置。没有导入日志或日志未记录工具时，无法据此排除工具已加载的可能。

## 常见问题

| 现象 | 处理方法 |
| --- | --- |
| 找不到 Harbor | 确认正在同一环境运行 Harbor 主进程。聊天编号、SSH 窗口、提交脚本和单题进程都不能代替主进程 PID |
| `starting` 或 `failed` | 用请求编号查询 `status`，检查 `reason`。`starting` 表示仍在准备。模型不可用、推理强度不支持、额度不足或无法确认额度时，监测会停止 |
| 网页打不开 | 确认没有使用 `--no-web`。运行 `./modeltrace open` 重新打开面板。端口冲突时，给启动和打开面板的终端设置同一个 `MT_PORT` |
| 切换 `MT_HOME` 后仍是原账号 | `MT_HOME` 只切换记录目录。切换监测账号请先停止监测，再运行 `./modeltrace login` |

`--effort` 只设置监测端的推理强度，默认值为 `xhigh`。Monitor 不请求优先服务。若客户端报告默认档位为 `priority` 或 `fast`，监测会停止。登录失败时不会改用 API Key。

**多人共用机器时**，每位研究者应使用独立的系统账号、私有主目录和记录目录。首次登录生成的 `~/.modeltrace-monitor/login-id-v2` 与系统用户和主目录共同决定 Docker 登录卷名。请保留这个文件。同一账号和主目录下的会话共用登录卷。Docker 管理员可以访问数据卷，需要严格隔离时请使用独立的 Docker 服务或虚拟机。

## 升级说明

1. 停止旧版 Monitor。在独立于答题目录的 Monitor 源码目录运行 `uv run --frozen python install.py --check-upgrade`。它只检查默认和当前用户级 Codex 配置中的 Monitor 插件和 MCP 注册，不修改配置。`start` 不会自动执行这项检查。
2. 如有旧注册，先在答题配置中禁用对应项，复查后新建答题会话。另行核对项目配置和运行器提供的工具。请将答题目录和临时目录放在插件目录之外。上级目录的插件配置也可能改变技能名称。
3. 重新构建镜像并登录。新版不挂载或迁移旧共享卷 `modeltrace-gpt-login-v1`，保留旧登录数据、插件目录和 `monitor.sqlite`。新版仪表盘读取 `watch.sqlite`。如果本机标识文件丢失，请重新登录。

## 主控 Agent

需要主控 Agent 代为监测时，先安装 Codex CLI，再运行 `uv run --frozen python install.py`。只在独立的主控会话中使用安装程序打印的 `CODEX_HOME`，不要传给答题进程。可以把下面这段话发给主控 Agent，替换其中的模型 ID。

> 用 `harbor_runs()` 列出正在运行的 Harbor 主进程。若有多个候选，先让我选择。确认我允许消耗订阅额度后，调用 `watch(models=["gpt-5.6-sol"], pid=..., born=...)`，原样传入选中进程的 PID 和创建时间。保存返回的 `request`，用 `status(request=...)` 确认本批进入首轮检测或后续运行阶段。汇报批次编号、状态和上下文告警数，不要把面板链接或监测信息写入答题会话。

共享节点可传 `no_web=True`，使用作业退出文件时可传 `outcome_file=...`。

## 离线测试

预先准备好依赖。以下测试使用模拟数据，无须真实账号。浏览器测试可用 `BROWSER_BIN` 指定已安装的 Chromium 浏览器或 Edge，否则脚本会尝试安装 Chromium。

```sh
uv run --frozen python -m unittest discover -s tests -v
uv run --frozen --with playwright python tests/run_browser.py
```

安装 Codex CLI 后，设置 `MT_OFFLINE_CLI_TEST=1` 再运行第一条命令，可比较有无监测时发往本机模拟服务的两轮请求。持续集成使用 Python 3.13 和 Codex CLI 0.177.3。该测试验证客户端构造的请求，无法判断线上路由或额度变化。已有监测镜像时，可用 `uv run --frozen python tests/offline_container.py` 验证断网容器中的短任务和长任务。

## 许可

本项目采用 [MIT 许可](LICENSE)，版权归 EricZhangpku 所有。随附的 ModelTrace 代码和参考数据保留[上游 MIT 许可及版权声明](vendor/LICENSE)。
