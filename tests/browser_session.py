"""Isolated browser for the dashboard suites and a standalone launch check."""

import base64
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import sync_playwright


@contextmanager
def browser_page(width, height):
    # Let Playwright supply --user-data-dir exactly once, including on Edge.
    with tempfile.TemporaryDirectory(prefix="mt-edge-") as tmp, sync_playwright() as pw:
        profile = Path(tmp).resolve() / "profile"
        profile.mkdir()
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            executable_path=os.environ.get("BROWSER_BIN"),
            headless=True,
            viewport={"width": width, "height": height},
            args=[
                "--no-first-run",
                "--no-default-browser-check",
                *(["--disable-gpu"] if sys.platform == "win32" else []),
            ],
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("about:blank")
            page.set_content("<title>Offline browser check</title>")
            assert page.title() == "Offline browser check"
            print("PASS blank page in dedicated temporary profile", flush=True)
            yield page
        finally:
            ctx.close()


def validate_png(page, image):
    """Decode in the test browser and reject empty or uniform frames."""
    ok = page.evaluate(
        """async encoded => {
        const bytes = Uint8Array.from(atob(encoded), c => c.charCodeAt(0))
        const frame = await createImageBitmap(new Blob([bytes], {type:'image/png'}))
        const canvas = document.createElement('canvas')
        canvas.width=frame.width
        canvas.height=frame.height
        const ctx=canvas.getContext('2d', {willReadFrequently:true})
        ctx.drawImage(frame,0,0)
        frame.close()
        const pixels=ctx.getImageData(0,0,canvas.width,canvas.height).data
        let visible=0, min=765, max=0
        for(let i=0;i<pixels.length;i+=4){
            if(pixels[i+3] < 128)continue
            const intensity=pixels[i]+pixels[i+1]+pixels[i+2]
            min=Math.min(min,intensity)
            max=Math.max(max,intensity)
            visible++
        }
        return visible > pixels.length/8 && max-min > 60
    }""",
        base64.b64encode(image).decode("ascii"),
    )
    if not ok:
        raise AssertionError("Invalid screenshot: transparent or blank frame")


def capture(page, name, *, full_page=False):
    image = page.screenshot(type="png", full_page=full_page)
    try:
        validate_png(page, image)
    except Exception:
        if "--preview" in sys.argv:
            failed = Path(".check") / ("failed-" + Path(name).name)
            failed.parent.mkdir(exist_ok=True)
            failed.write_bytes(image)
        raise
    if "--preview" in sys.argv:
        dest = Path(name)
        dest.parent.mkdir(exist_ok=True)
        dest.write_bytes(image)
    print("Validated screenshot", Path(name).name, flush=True)


if __name__ == "__main__":
    with browser_page(800, 600):
        pass
