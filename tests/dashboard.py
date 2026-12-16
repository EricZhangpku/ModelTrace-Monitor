"""From repo root: uv run --with playwright python tests/dashboard.py [--preview]. Requires Playwright Chromium."""

from playwright.sync_api import sync_playwright
from pathlib import Path
import time, os, sys

with sync_playwright() as p:
    b = p.chromium.launch(executable_path=os.environ.get("BROWSER_BIN"))
    page = b.new_page(viewport={"width": 1340, "height": 810})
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
            if not k % 3:
                score = 2 if i == 1 and not k else 3
                jobs.append(
                    dict(
                        j,
                        kind="capability",
                        result=dict(score=score, hits=[True, True, score == 3]),
                    )
                )
    for i in range(8):
        jobs.append(
            dict(
                targets[i % 7],
                kind="external",
                start=time.time() - 30 if i < 3 else None,
                due=time.time(),
                end=None,
                status="running" if i < 3 else "queued",
                id="demo",
                result={},
            )
        )
    data = dict(
        demo=True,
        jobs=sorted(jobs, key=lambda j: -(j["end"] or j["due"])),
        targets=targets,
        settings=dict(capacity=4, per_model=2, paused=False),
    )

    def route(r):
        if r.request.url.endswith("state"):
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
    if "--preview" in sys.argv:
        page.screenshot(path="preview.png", clip=dict(x=0, y=0, width=1340, height=724))
    page.click("[data-mode=review]")
    assert page.locator(".row").count() == 1
    page.click(".row")
    assert "91.0%" in page.inner_text("#info")
    page.click("#more")
    assert page.input_value("#target") == "demo-beta / xhigh"
    page.select_option("#filter", "capability")
    assert page.locator(".event").count() == 8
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
    page.evaluate("render({settings:data.settings,targets:[],jobs:[]})")
    assert "尚未登记" in page.inner_text("h1")
    data["settings"]["paused"] = True
    page.evaluate("next=>render(next)", data)
    assert "暂停" in page.inner_text("h1")
    data["settings"]["paused"] = False
    data["targets"] = targets[:1]
    page.evaluate("next=>render(next)", data)
    assert "未发现异常" in page.inner_text("h1")
    data["jobs"] = []
    page.evaluate("next=>render(next)", data)
    assert "待确认" in page.inner_text("h1")
    assert not errors, errors
    print("Dashboard checks passed")
    b.close()
