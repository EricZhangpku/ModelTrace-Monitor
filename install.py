"""Install the Codex plugin without requiring a POSIX shell."""

import argparse
import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FILES = (
    "LICENSE",
    ".agents/plugins/marketplace.json",
    ".codex-plugin/plugin.json",
    ".mcp.json",
    "bridge.py",
    "control.py",
    "probe/preflight.js",
    "monitor.py",
    "probe/entry.sh",
    "probe/.dockerignore",
    "probe/Dockerfile",
    "passive.py",
    "engine.py",
    "history.py",
    "index.html",
    "history.js",
    "icon.svg",
    "pyproject.toml",
    "uv.lock",
    "vendor/fingerprint.py",
    "vendor/v6_portable.py",
    "vendor/LICENSE",
    "vendor/data/unified_bank.json",
    "vendor/data/legacy.json",
)


def find_uv():
    candidates = [
        os.getenv("UV"),
        shutil.which("uv"),
        Path.home() / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv"),
    ]
    for value in candidates:
        if not value:
            continue
        path = Path(value).expanduser()
        if not path.is_absolute() or not path.is_file():
            continue
        try:
            result = subprocess.run(
                [str(path), "--version"], capture_output=True, timeout=10
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0 and result.stdout.startswith(b"uv "):
            return path
    raise SystemExit(
        "Cannot run uv. Install uv and reopen your terminal, or set UV to its absolute executable path."
    )


def stage(dest, uv=None):
    for rel in FILES:
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if rel == ".mcp.json" and uv:
            config = json.loads((ROOT / rel).read_text(encoding="utf-8"))
            config["mcpServers"]["modeltrace-monitor"]["command"] = str(uv)
            target.write_text(json.dumps(config, indent=2), encoding="utf-8")
        else:
            shutil.copy2(ROOT / rel, target)


def control_env():
    # Only the controller sees the plugin. Never modify the caller's Codex home.
    controller = (Path.home() / ".modeltrace-monitor" / "controller").resolve()
    default = (Path.home() / ".codex").resolve()
    current = Path(os.environ.get("CODEX_HOME", default)).expanduser().resolve()
    if controller in (default, current):
        raise SystemExit("Run the installer outside the controller and runner homes.")
    controller.mkdir(mode=0o700, parents=True, exist_ok=True)
    return dict(os.environ, CODEX_HOME=str(controller))


def check_upgrade():
    """Check only user-level plugin registrations. Never rewrite runner settings."""
    default = (Path.home() / ".codex").resolve()
    controller = (Path.home() / ".modeltrace-monitor/controller").resolve()
    active = Path(os.environ.get("CODEX_HOME", default)).expanduser().resolve()
    for home in {default, active} - {controller}:
        try:
            with (home / "config.toml").open("rb") as stream:
                cfg = tomllib.load(stream)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            raise SystemExit(
                "Cannot verify Codex config.toml. Review it before upgrading."
            ) from None
        for section in ("plugins", "mcp_servers"):
            entries = cfg.get(section, {})
            if not isinstance(entries, dict):
                raise SystemExit("Cannot verify plugin settings in config.toml.")
            for name, entry in entries.items():
                if (
                    name.partition("@")[0].lower().replace("_", "-")
                    != "modeltrace-monitor"
                ):
                    continue
                if isinstance(entry, dict) and entry.get("enabled") is False:
                    continue
                raise SystemExit(
                    "Monitor registration found outside the controller. Disable it in the answering profile, then rerun --check-upgrade."
                )
    if (Path.home() / ".modeltrace-monitor/marketplace").exists():
        print("Old marketplace directory found. It will be left untouched.")
    print("No active Monitor registration found in the checked user configs.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check-upgrade",
        action="store_true",
        help="Inspect user configs without installing or modifying anything",
    )
    args = parser.parse_args()
    check_upgrade()
    if args.check_upgrade:
        return
    codex = shutil.which("codex")
    if not codex:
        raise SystemExit("Install Codex CLI and add it to PATH.")
    dest = Path.home() / ".modeltrace-monitor" / "controller-marketplace-v2"
    env = control_env()
    stage(dest, find_uv())
    subprocess.run(
        [codex, "plugin", "marketplace", "add", str(dest)], check=True, env=env
    )
    subprocess.run(
        [codex, "plugin", "add", "modeltrace-monitor@modeltrace-local"],
        check=True,
        env=env,
    )
    print("Controller CODEX_HOME:", env["CODEX_HOME"])


if __name__ == "__main__":
    main()
