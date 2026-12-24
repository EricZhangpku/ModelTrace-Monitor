@echo off
uv run --frozen --project "%~dp0." python "%~dp0bridge.py" %*
