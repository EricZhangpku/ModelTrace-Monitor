#!/bin/sh
# This profile belongs exclusively to the monitor. Never mount a runner home.
set -eu
umask 077
export HOME=/home/node CODEX_HOME=/home/node/.codex
mkdir -p "$CODEX_HOME" /tmp/work
cd /tmp/work
if [ "$1" = login ]; then
    codex login --device-auth
else
    test -f /vault/auth.json || exit 41
    cp /vault/auth.json "$CODEX_HOME/auth.json"
fi
# Only the trusted client handles this profile. No credential enters stdout.
case "$(codex login status 2>&1)" in
    *"Logged in using ChatGPT"*) ;;
    *) exit 41 ;;
esac
save_login() {
    if [ -s "$CODEX_HOME/auth.json" ]; then
        cp "$CODEX_HOME/auth.json" /vault/auth.new
        mv -f /vault/auth.new /vault/auth.json
    fi
}
case "$1" in
    login) save_login ;;
    check) codex --version ;;
    sample)
        trap save_login EXIT
        codex exec --ephemeral --ignore-user-config --ignore-rules \
          --skip-git-repo-check --json --model "$2" --sandbox read-only \
          --disable shell_tool --disable unified_exec --disable multi_agent \
          --disable memories -c 'model_provider="openai"' -c 'web_search="disabled"' \
          -c "model_reasoning_effort=\"$3\"" - ;;
    *) exit 42 ;;
esac
