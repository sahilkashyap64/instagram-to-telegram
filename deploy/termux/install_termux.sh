#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

# Installs igarchive natively inside Android Termux (F-Droid / GitHub release).
echo "[1/4] Installing Termux system packages (Python, Git, FFmpeg, Pillow, tmux)..."
pkg update -y && pkg upgrade -y
pkg install -y python git ffmpeg python-pillow tmux

REPO_DIR="${HOME}/instagram-to-telegram"
if [ ! -d "${REPO_DIR}" ]; then
  echo "[2/4] Cloning instagram-to-telegram..."
  git clone https://github.com/sahilkashyap64/instagram-to-telegram.git "${REPO_DIR}"
else
  echo "[2/4] Updating existing repo at ${REPO_DIR}..."
  git -C "${REPO_DIR}" pull --ff-only
fi

cd "${REPO_DIR}"

echo "[3/4] Creating Python virtualenv (reusing Termux prebuilt Pillow)..."
python -m venv --system-site-packages .venv
# shellcheck disable=SC1091
source .venv/bin/activate
pip install --upgrade pip
pip install --no-build-isolation -e .

echo "[4/4] Preparing .env template..."
if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
fi

echo ""
echo "Done! Next steps:"
echo "  1. Edit ${REPO_DIR}/.env and set IGARCHIVE_BOT_TOKEN=..."
echo "  2. Run: source ${REPO_DIR}/.venv/bin/activate && python -m igarchive setup"
echo "     (or copy your existing config.json & archive.db into ~/.local/share/igarchive/)"
echo "  3. Start 24/7 in tmux: bash ${REPO_DIR}/deploy/termux/start_bot_tmux.sh"
