#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
# start_broadcast_bot.sh — Start standalone admin-only broadcast_bot.py
# ─────────────────────────────────────────────────────────────────────────────

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

if [ -f "$SCRIPT_DIR/venv/bin/activate" ]; then
    source "$SCRIPT_DIR/venv/bin/activate"
    echo "[start] Activated venv: $VIRTUAL_ENV"
elif [ -f "$SCRIPT_DIR/.venv/bin/activate" ]; then
    source "$SCRIPT_DIR/.venv/bin/activate"
    echo "[start] Activated .venv: $VIRTUAL_ENV"
fi

PY="python"
if ! command -v python &>/dev/null && command -v python3 &>/dev/null; then
    PY="python3"
fi

echo "[start] Stopping any previous broadcast_bot.py instance..."
pkill -9 -f "broadcast_bot.py" 2>/dev/null || true
sleep 1

echo "[start] Starting standalone broadcast_bot.py with unbuffered output..."
export PYTHONUNBUFFERED=1
nohup $PY -u "$SCRIPT_DIR/broadcast_bot.py" >> "$SCRIPT_DIR/broadcast_nohup.out" 2>&1 &

BC_PID=$!
echo "[start] Broadcast bot started! PID = $BC_PID"
echo "[start] Logs: $SCRIPT_DIR/broadcast_nohup.out and $SCRIPT_DIR/broadcast_bot.log"
echo "------------------------------------------------------------"
sleep 3
tail -n 30 "$SCRIPT_DIR/broadcast_nohup.out"
