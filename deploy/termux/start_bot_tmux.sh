#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

REPO_DIR="${HOME}/instagram-to-telegram"
SESSION="igarchive-bot"
COOKIES_ARG=""

if [ -f "${HOME}/cookies.txt" ]; then
  COOKIES_ARG="--cookies ${HOME}/cookies.txt"
fi

# Keep CPU awake while screen is off (release later with `termux-wake-unlock`)
if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock
fi

if tmux has-session -t "${SESSION}" 2>/dev/null; then
  echo "Session '${SESSION}' is already running. Attaching (Ctrl+B then D to detach)..."
  exec tmux attach -t "${SESSION}"
fi

echo "Starting igarchive bot in detached tmux session '${SESSION}'..."
tmux new-session -d -s "${SESSION}" \
  "cd '${REPO_DIR}' && source .venv/bin/activate && python -m igarchive bot ${COOKIES_ARG}; echo 'Bot exited. Press Enter.'; read"

echo "Running! View logs anytime with: tmux attach -t ${SESSION}"
