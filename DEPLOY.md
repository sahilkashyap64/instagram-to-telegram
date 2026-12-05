# Deployment & Multi-Friend Hosting Guide

Run `igarchive bot` 24/7 without keeping your laptop open, and optionally share one hosted bot with an allowlist of friends (each with their own private Telegram forum group).

> **Important Instagram IP Note:** Instagram frequently blocks or challenges requests coming from cloud datacenter IPs (AWS, DigitalOcean, Hetzner, Railway, Oracle Cloud), even with valid cookies. Running on a **home residential IP** (Android phone, Raspberry Pi, mini PC, Mac, or a VPS routed through a home **Tailscale Exit Node**) is dramatically more reliable.

---

## Table of Contents
1. [Option 1 — Android Phone via Termux ($0/mo, Residential IP)](#option-1--android-phone-via-termux-0mo-residential-ip)
2. [Option 2 — Home Server / Raspberry Pi via Docker Compose ($0/mo, Residential IP)](#option-2--home-server--raspberry-pi-via-docker-compose-0mo-residential-ip)
3. [Option 3 — Cloud VPS + Home Tailscale Exit Node](#option-3--cloud-vps--home-tailscale-exit-node)
4. [Option 4 — macOS Auto-Start Background Service (`launchd`)](#option-4--macos-auto-start-background-service-launchd)
5. [Multi-Friend Mode (Allowlisted Friends with Isolated Private Groups)](#multi-friend-mode-allowlisted-friends-with-isolated-private-groups)

---

## Option 1 — Android Phone via Termux ($0/mo, Residential IP)

Works great on either a **spare old Android phone** (24/7 on home Wi-Fi) or your **current daily phone** (using the one-tap `--once` widget so battery impact is near zero!).

### 1. Install Termux (F-Droid / GitHub ONLY)
1. Install Termux from **[F-Droid](https://f-droid.org/packages/com.termux/)** or **[GitHub Releases](https://github.com/termux/termux-app/releases)** *(pick the `arm64-v8a` APK)*. Do **not** install the outdated Google Play Store version.
2. *(Optional, great for a daily phone)* Also install **[Termux:Widget](https://f-droid.org/packages/com.termux.widget/)** from F-Droid.

### 2. Run the Automated Installer inside Termux
```bash
curl -fsSL https://raw.githubusercontent.com/sahilkashyap64/instagram-to-telegram/main/deploy/termux/install_termux.sh | bash
```

### 3. Save Your Bot Token & Bind Your Private Telegram Group
```bash
printf 'IGARCHIVE_BOT_TOKEN=PASTE_YOUR_BOT_TOKEN_HERE\n' > ~/instagram-to-telegram/.env
chmod 600 ~/instagram-to-telegram/.env

cd ~/instagram-to-telegram
source .venv/bin/activate
python -m igarchive setup
```
- When prompted to reuse the token from `dotenv`, press **Enter (`y`)**, send the one-time `/igarchive_setup_...` command inside your private Telegram forum group, press **Enter** in Termux, and confirm **`y`**.
- *(Or copy an existing `~/.local/share/igarchive/{config.json,archive.db}` from your computer.)*
- *(Optional for authenticated Instagram posts)* Save your Netscape `cookies.txt` to Android Downloads, then copy it into Termux (the scripts detect `~/cookies.txt` automatically):
  ```bash
  termux-setup-storage
  cp ~/storage/downloads/cookies.txt ~/cookies.txt
  chmod 600 ~/cookies.txt
  ```

### 4. Choose 24/7 Mode OR One-Tap Battery-Saver Mode

**A. One-Tap Home-Screen Sync (best for your daily phone):**
Telegram buffers incoming bot messages for **24 hours**. Share links to your bot all day, then tap a home-screen widget once to archive everything:
```bash
mkdir -p ~/.shortcuts
cp ~/instagram-to-telegram/deploy/termux/widget_sync.sh "$HOME/.shortcuts/Sync IG Archive.sh"
chmod +x "$HOME/.shortcuts/Sync IG Archive.sh"
```
Add the **Termux:Widget** shortcut to your Android home screen and tap **Sync IG Archive** whenever you want to sync.

**B. 24/7 Always-On (best for a spare phone):**
```bash
bash ~/instagram-to-telegram/deploy/termux/start_bot_tmux.sh
```
This acquires `termux-wake-lock` and runs `igarchive bot` in a detached `tmux` session (`tmux attach -t igarchive-bot` to view logs; `Ctrl+B` then `D` to detach).

### 5. Beat Android Background Killers & Protect Your Battery
- **Android 14+ Phantom Process Killer:** Enable **Developer Options → Disable child process restrictions** (prevents Android from killing `ffmpeg` / `gallery-dl` with `signal 9`).
- **Android 12–13:** Run once via ADB from your computer:
  ```bash
  adb shell settings put global activity_manager_constants max_phantom_processes 2147483647
  ```
- **OEM Battery Settings:** Set **Settings → Apps → Termux → Battery → Unrestricted** and check [dontkillmyapp.com](https://dontkillmyapp.com/) for your phone brand.
- **BotFather Group Privacy:** For pasting raw links directly into Topics, make sure you ran `/setprivacy` → `Disable` for your bot in `@BotFather`.
- **Battery safety for 24/7 spare phones:** Enable an **80% charge limit** (or use a cheap smart plug on a timer) so a continuously plugged-in battery does not swell.

---

## Option 2 — Home Server / Raspberry Pi via Docker Compose ($0/mo, Residential IP)

1. Install [Docker Engine & Compose](https://docs.docker.com/engine/install/).
2. Clone the repo and prepare `./data` + `.env`:
   ```bash
   git clone https://github.com/sahilkashyap64/instagram-to-telegram.git
   cd instagram-to-telegram
   mkdir -p data
   cp .env.example .env
   chmod 600 .env
   # Add IGARCHIVE_BOT_TOKEN=... inside .env
   ```
3. Either copy your existing `~/.local/share/igarchive/{config.json,archive.db}` into `./data/`, or run the setup wizard inside Docker:
   ```bash
   docker compose run --rm igarchive-bot setup
   ```
4. Start the always-on worker (no inbound ports needed):
   ```bash
   docker compose up -d --build
   docker compose logs -f
   ```

---

## Option 3 — Cloud VPS + Home Tailscale Exit Node

If you host `docker-compose.yml` on a cheap VPS (Hetzner, DigitalOcean, Oracle Cloud Always-Free ARM VM, Railway, Fly.io) and Instagram blocks the datacenter IP, route outbound traffic through a home Raspberry Pi / mini PC using **[Tailscale](https://tailscale.com/)**:

1. **On your home Raspberry Pi / Linux box:**
   ```bash
   curl -fsSL https://tailscale.com/install.sh | sh
   echo 'net.ipv4.ip_forward=1' | sudo tee -a /etc/sysctl.d/99-tailscale.conf
   echo 'net.ipv6.conf.all.forwarding=1' | sudo tee -a /etc/sysctl.d/99-tailscale.conf
   sudo sysctl -p /etc/sysctl.d/99-tailscale.conf
   sudo tailscale up --advertise-exit-node
   ```
   Approve the exit node in [Tailscale Admin Console](https://login.tailscale.com/admin/machines).
2. **On your VPS:**
   ```bash
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up --exit-node=<HOME_NODE_NAME> --exit-node-allow-lan-access=true
   ```
3. Run `docker compose up -d --build` on the VPS — downloads now exit through your clean home residential IP.

---

## Option 4 — macOS Auto-Start Background Service (`launchd`)

If you want `igarchive bot` to start automatically when you log into your Mac:

```bash
cd ~/Projects/instagram-to-telegram
bash deploy/macos/install_launchd.sh
```

Review the generated `~/Library/LaunchAgents/com.igarchive.bot.plist` (uncomment the `--cookies` lines if desired), then enable it explicitly:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.igarchive.bot.plist
```

Stop & unload anytime:
```bash
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.igarchive.bot.plist
```

---

## Multi-Friend Mode (Allowlisted Friends with Isolated Private Groups)

You can safely let a small circle of friends share **one** hosted `igarchive` bot while keeping every friend's Telegram group, topics, search results, and job queue **strictly isolated**.

### Security & Privacy Rules
- **Allowlist only:** Strangers cannot interact with your bot — only Telegram `user_id`s explicitly approved by the owner.
- **No sharing Instagram passwords/cookies:** Friends **never** upload their Instagram `cookies.txt` or credentials to your bot. Multi-friend live saving is intended for **public** Instagram posts/Reels/carousels; for bulk exporting a friend's private Saved Collections, they should run `igarchive` locally on their own computer.
- **Strict isolation:** Each friend binds their own **private** Telegram forum supergroup. One friend can never see another friend's collections, captions, or group, and cannot craft callbacks targeting another user's jobs.

### How to Add a Friend
1. Ask your friend for their numeric Telegram User ID (they can message `@userinfobot`).
2. Allowlist them using **any** of these three methods:
   - **In Telegram (owner only):** `/addfriend 123456789`
   - **Via CLI:** `python -m igarchive friends add 123456789`
   - **Via `.env` / CLI flag:** `IGARCHIVE_ALLOWED_USER_IDS=123456789,987654321` or `python -m igarchive bot --allow-user 123456789`
3. Your friend DMs your bot **`/bind`** → creates their own private Telegram group with Topics enabled, adds your bot as Admin (**Manage Topics**), and sends the one-time `/bind_ig_xxxxxxxx` command inside it.
4. Once bound, they can use Workflows A, B, and C, `/collections`, `/newcollection`, `/recent`, `/search`, `/status`, `/retry`, and `/cancel` — completely isolated to their own private group!

### Managing Friends (Owner Only)
- `/friends` or `python -m igarchive friends list` — view allowlisted users & bound groups
- `/removefriend <user_id>` or `python -m igarchive friends remove <user_id>` — immediately revoke access
