"""From repo root: uv run --with playwright python tests/dashboard.py [--preview]. Requires Playwright Chromium."""

from browser_session import browser_page, capture
import time

with browser_page(1340, 810) as page:
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    jobs = []
    targets = []
    for i, model in enumerate(
        [
            "demo-alpha",
            "demo-beta",
            "demo-gamma",
            "demo-delta",
            "demo-epsilon",
            "demo-zeta",
            "demo-theta",
        ]
    ):
        t = dict(model=model, project="模拟数据", effort="xhigh")
        targets.append(t)
        for k in range(24):
            now = time.time() - 3600 * k - 300 * (i + 1)
            j = dict(
                t,
                kind="fingerprint",
                start=now - 79,
                end=now,
                status="done",
                id=f"sample-{i}-{k}",
                result=dict(
                    verdict="unknown"
                    if i == 2 and k < 3
                    else "mismatch"
                    if i == 1 and k < 2
                    else "match",
                    top="demo-alpha" if i == 1 and k < 2 else model,
                    probability=0.39 if i == 2 and k < 3 else 0.91,
                    unknown=0.52 if i == 2 and k < 3 else 0.03,
                ),
            )
            jobs.append(j)
    data = dict(
        demo=True,
        jobs=sorted(jobs, key=lambda j: -(j["end"] or j["due"])),
        targets=targets,
        run=dict(pid=321, created=time.time(), stage="watching"),
    )

    def route(r):
        if r.request.url.endswith("history.js"):
            r.fulfill(path="history.js", content_type="text/javascript")
        elif r.request.url.endswith("catalog"):
            r.fulfill(json=dict(configs=targets, experiments=[], workers=[]))
        elif "/history?" in r.request.url:
            r.fulfill(
                json=dict(
                    snapshot=10,
                    page=1,
                    total=8,
                    jobs=[
                        j
                        for j in jobs
                        if j["model"] == "demo-beta" and j["kind"] == "fingerprint"
                    ][:8],
                )
            )
        elif "/trend?" in r.request.url:
            r.fulfill(json=dict(points=[]))
        elif r.request.url.endswith("state"):
            r.fulfill(json=data)
        else:
            r.fulfill(
                path="icon.svg" if r.request.url.endswith("svg") else "index.html"
            )

    page.route("**/*", route)
    page.goto("http://127.0.0.1:8791/")
    page.wait_for_selector("#models i", timeout=3000)
    assert page.locator(".row").count() == 7
    assert "demo-beta" in page.locator("h1").inner_text()
    assert page.locator(".row").last.bounding_box()["y"] < 660
    import copy

    illustration = copy.deepcopy(data)
    illustration["targets"] = illustration["targets"][:3]
    illustration["jobs"] = [
        j
        for j in illustration["jobs"]
        if j["model"] in [t["model"] for t in illustration["targets"]]
    ]
    illustration["run"]["coverage"] = {}
    for i, t in enumerate(illustration["targets"]):
        illustration["run"]["coverage"][t["model"]] = {
            "fingerprint": dict(
                planned=8,
                missed=int(i == 2),
                completed=8 - int(i == 2),
                pending=0,
                baseline="complete",
            )
        }
        t["cost"] = dict(
            seconds=1080 + i * 150,
            calls=27 - 3 * int(i == 2),
            input=208000 + i * 1135,
            output=22100 + i * 843,
        )
    page.evaluate("render", illustration)
    assert "95.83%" in page.inner_text("#coverage")
    page.set_viewport_size(dict(width=1280, height=940))
    capture(page, "preview.png", full_page=True)
    page.set_viewport_size(dict(width=1340, height=810))
    page.evaluate("render", data)
    page.click("[data-mode=review]")
    assert page.locator(".row").count() == 1
    page.click(".row")
    assert "91.0%" in page.inner_text("#info")
    page.click("#more")
    page.wait_for_selector("#target option", state="attached")
    assert page.input_value("#target") == "demo-beta / xhigh"
    page.select_option("#filter", "fingerprint")
    page.wait_for_selector("#events .event")
    assert page.locator("#events .event").count() == 8
    page.click("#overviewTab")
    page.click("[data-mode=pending]")
    assert "demo-gamma" in page.inner_text("#models")
    page.click("[data-mode=all]")
    for width in [1024, 768, 390, 320]:
        page.set_viewport_size(dict(width=width, height=820))
        assert page.evaluate("document.body.scrollWidth<=innerWidth"), width
        page.click(".row.review")
        assert page.is_visible("#drawer")
        page.keyboard.press("Escape")
    page.evaluate("render({run:null,targets:[],jobs:[]})")
    assert "尚未登记" in page.inner_text("h1")
    data["targets"] = targets[:1]
    page.evaluate("next=>render(next)", data)
    assert "未发现异常" in page.inner_text("h1")
    assert not page.is_visible("#contextAlert")
    data["run"]["context_alerts"] = 2
    page.evaluate("render", data)
    assert page.is_visible("#contextAlert")
    assert "答题上下文需复核" in page.inner_text("h1")
    assert "未发现异常" not in page.inner_text("h1")
    assert page.evaluate("document.body.scrollWidth<=innerWidth")
    data["run"]["context_alerts"] = 0
    data["jobs"] = []
    page.evaluate("next=>render(next)", data)
    assert "待确认" in page.inner_text("h1")
    assert not page.is_visible("#contextAlert")
    assert not errors, errors
    print("Dashboard checks passed")
