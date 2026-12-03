#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

# Copy into ~/.shortcuts/Sync IG Archive.sh for one-tap home-screen syncing via Termux:Widget!
# Processes any Instagram links you sent to your bot over the last 24h, then exits cleanly to save battery.
REPO_DIR="${HOME}/instagram-to-telegram"
COOKIES_ARG=""

if [ -f "${HOME}/cookies.txt" ]; then
  COOKIES_ARG="--cookies ${HOME}/cookies.txt"
fi

cd "${REPO_DIR}"
# shellcheck disable=SC1091
source .venv/bin/activate
echo "Syncing queued Instagram links to Telegram..."
python -m igarchive bot --once ${COOKIES_ARG}
echo "All caught up!"
sleep 2
