"""Run both browser suites with a supplied Chromium executable or Playwright Chromium."""

import os
import subprocess
import sys
from pathlib import Path


def prepare():
    binary = os.environ.get("BROWSER_BIN")
    if binary:
        path = Path(binary).expanduser().absolute()
        if not path.is_file() or not os.access(path, os.X_OK):
            raise SystemExit(f"BROWSER_BIN is not an executable file: {path}")
        os.environ["BROWSER_BIN"] = str(path)
        print("Browser:", path.name, flush=True)
    else:
        subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"], check=True
        )


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parents[1])
    prepare()
    for name in ("dashboard", "browser_history"):
        subprocess.run([sys.executable, f"tests/{name}.py"], check=True)
