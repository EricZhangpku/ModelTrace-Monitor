"""Exercise the real ASGI application with synthetic data, no scheduler or model calls."""

import json, os, sys, tempfile, time, threading, socket, csv
from pathlib import Path
from browser_session import browser_page, capture
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
tmp = tempfile.TemporaryDirectory()
os.environ["MT_HOME"] = tmp.name
import bridge as b
import monitor as m

m.initialize()
experiment = m.begin(321, time.time(), ["gpt-test"], "xhigh", "mock", "合成实验")
first = "fingerprint-0"
with m.db() as c:
    c.execute("UPDATE runs SET note=? WHERE id=?", (m.SHORT_RUN_NOTE, experiment))
    for kind, n in (("fingerprint", 641), ("observed", 49)):
        for i in range(n):
            result = (
                dict(verdict="match", top="gpt-test", probability=0.8, unknown=0.01)
                if n == 641
                else dict(tools=1, rollout_duration_s=5)
            )
            if kind == "observed" and i == 0:
                result.update(monitor_tool_visible=True, task_id="flagged.jsonl")
            t = time.time() - 3600 * (n - i)
            c.execute(
                "INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"{kind}-{i}",
                    experiment,
                    "合成实验",
                    "gpt-test",
                    "xhigh",
                    kind,
                    "periodic",
                    "done",
                    "test",
                    t,
                    t,
                    t + 30,
                    json.dumps(result),
                ),
            )

sock = socket.create_server(("127.0.0.1", 0))
b.url = f"http://127.0.0.1:{sock.getsockname()[1]}/"
server = uvicorn.Server(uvicorn.Config(b.app, log_level="error"))
thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
thread.start()
try:
    with browser_page(1366, 900) as page:
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(b.link())
        page.wait_for_selector(".row")
        assert not page.evaluate("location.hash")
        assert page.locator("#coverage").is_visible()
        assert page.locator("#usage").is_visible()

        assert page.is_visible("#contextAlert")
        assert page.inner_text("#alertCount") == "1"
        assert "未发现异常" not in page.inner_text("h1")
        page.click("#alertLogs")
        page.wait_for_selector('#total:text("1 条记录")')
        assert page.input_value("#filter") == "context_alert"
        assert page.input_value("#experiment") == experiment
        assert "检出 Monitor 工具" in page.inner_text("#events")
        assert "flagged.jsonl" in page.inner_text("#events")
        page.click("#overviewTab")
        page.click('[data-bank="previous"]')
        page.wait_for_selector('#models:has-text("没有可复算")')
        page.click('[data-bank=""]')
        page.wait_for_selector('#models:has-text("80.00%")')
        page.click(".row")
        page.click('[data-history="fingerprint"]')
        page.wait_for_selector('#total:text("641 条记录")')
        page.wait_for_selector("#chart circle")
        assert page.input_value("#filter") == "fingerprint"
        assert page.inner_text("#total") == "641 条记录"
        page.click("#overhead summary")
        page.wait_for_selector("#costs b")
        for metric in (
            "检测轮次",
            "采样尝试",
            "检测用时",
        ):
            assert metric in page.inner_text("#costs")
        page.click("#overhead summary")
        page.click("#last")
        page.wait_for_selector("text=" + first)
        with page.expect_download() as dl:
            page.click("#csv")
        with dl.value.path().open(encoding="utf-8-sig", newline="") as f:
            assert len(list(csv.DictReader(f))) == 641
        page.select_option("#filter", "observed")
        page.wait_for_selector('#total:text("49 条记录")')
        with page.expect_download() as dl:
            page.click("#json")
        assert len(json.loads(dl.value.path().read_bytes())) == 49
        page.click("#experimentTab")
        page.wait_for_selector('#archiveList:has-text("已跳过末轮指纹")')
        assert "答题上下文需复核" in page.inner_text("#archiveList")
        assert page.locator("textarea").count() == 0
        page.click("[data-action=overview]")
        page.wait_for_selector("text=返回最新批次")
        page.click("#experimentTab")
        page.click("[data-action=history]")
        page.wait_for_selector('#total:text("690 条记录")')
        assert page.input_value("#experiment") == experiment
        page.wait_for_selector("#chart circle")
        capture(page, ".check/history.png")

        def assert_batch_label():
            label = page.locator("#batchText")
            assert (
                label.inner_text()
                == page.locator("#experiment option:checked").inner_text()
            )
            assert label.evaluate(
                "e => e.scrollWidth <= e.clientWidth && e.scrollHeight <= e.clientHeight"
            )

        assert_batch_label()
        assert experiment[:6] in page.inner_text("#batchText")
        for width in [1024, 768, 390, 320]:
            page.set_viewport_size(dict(width=width, height=840))
            assert page.evaluate("document.body.scrollWidth<=innerWidth"), width
            assert_batch_label()
        capture(page, ".check/history-mobile.png")
        page.locator("#experiment option:checked").evaluate(
            "o => o.textContent = '很长的批次名称'.repeat(12) + ' · 23:59:59 · abc123'"
        )
        page.dispatch_event("#experiment", "change")
        assert_batch_label()
        page.click("#clear")
        assert page.inner_text("#batchText") == "全部实验"
        page.select_option("#experiment", experiment)
        assert_batch_label()
        page.select_option("#filter", "observed")
        page.wait_for_selector("#total:text('49 条记录')")
        assert not errors, errors
        print(
            "History UI, chart, navigation, CSV/JSON, read-only runs and responsive layout passed"
        )
finally:
    server.should_exit = True
    thread.join(5)
