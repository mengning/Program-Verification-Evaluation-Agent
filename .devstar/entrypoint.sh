#!/bin/sh
set -eu
repo="${AGENT_REPO_PATH:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)}"
state="${VE_STATE_DIR:-$repo/.state}"
runtime="${VE_RUNTIME_DIR:-/tmp/verification-runtime}"
mkdir -p "$state" "$runtime"
chmod 700 "$state" "$runtime"
export VE_STATE_DIR="$state"
export PYTHONPATH="$repo"
export PYTHONUNBUFFERED=1
cd "$repo"
if [ -s "$runtime/worker.pid" ]; then
    pid=$(cat "$runtime/worker.pid")
    if [ -r "/proc/$pid/cmdline" ] && tr '\000' '\n' < "/proc/$pid/cmdline" | grep -Fxq verification.runtime; then
        exit 0
    fi
fi
nohup python3 -m verification.runtime >> "$runtime/runtime.log" 2>&1 </dev/null &
printf '%s\n' "$!" > "$runtime/worker.pid"
