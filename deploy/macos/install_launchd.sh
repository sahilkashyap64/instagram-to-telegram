#!/usr/bin/env bash
set -euo pipefail

# Generates ~/Library/LaunchAgents/com.igarchive.bot.plist without enabling it automatically.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
TEMPLATE="${SCRIPT_DIR}/com.igarchive.bot.plist.example"
DEST_DIR="${HOME}/Library/LaunchAgents"
DEST_PLIST="${DEST_DIR}/com.igarchive.bot.plist"
LOG_DIR="${HOME}/.local/share/igarchive/logs"

mkdir -p "${DEST_DIR}" "${LOG_DIR}"

sed \
  -e "s|__REPO_DIR__|${REPO_DIR}|g" \
  -e "s|__HOME__|${HOME}|g" \
  "${TEMPLATE}" > "${DEST_PLIST}"

echo "Wrote LaunchAgent plist to: ${DEST_PLIST}"
echo ""
echo "Review the plist (especially optional --cookies lines), then enable it with:"
echo "  launchctl bootstrap gui/\$(id -u) ${DEST_PLIST}"
echo ""
echo "To stop and disable later:"
echo "  launchctl bootout gui/\$(id -u) ${DEST_PLIST}"
echo ""
echo "Logs:"
echo "  tail -f ${LOG_DIR}/bot.stdout.log ${LOG_DIR}/bot.stderr.log"
