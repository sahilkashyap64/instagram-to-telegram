# Instagram to Telegram Private Media Archive (`igarchive`)

A local-first Python CLI and personal Telegram bot that archives your **Instagram saved collections** into a **private Telegram supergroup with Forum Topics** — uploading the **actual photos, Reels (with audio), and mixed carousels** directly to Telegram so you can browse and play everything natively without opening Instagram.

- **No paid servers, no cloud database, no app-review wait.** Everything runs locally on macOS/Linux using Python 3.12+, SQLite, FFmpeg, and the official [Telegram Bot API](https://core.telegram.org/bots/api).
- **One Telegram Topic per Instagram Collection:** Creates and persists Forum Topic mappings (`createForumTopic`) in SQLite, preserving Unicode/emoji names and reusing existing topics across runs. Never falls back to `General`.
- **Native Media Playback:**
  - **Photos:** `sendPhoto` (automatically converts `.webp` / non-JPEG images into separate JPEG derivatives without overwriting originals; optional `--as-document` for uncompressed uploads).
  - **Reels & Videos:** `sendVideo` with `supports_streaming=true`, inspected via `ffprobe` to preserve audio, aspect ratio, duration, and orientation (never crops; lossless MP4 remux or separate H.264/AAC derivative when needed).
  - **Carousels (including mixed photo + video):** `sendMediaGroup` in exact original order (auto-batched in groups of 10).
- **Multi-Collection Deduplication & `file_id` Reuse:** Preserves membership across multiple collections and reuses Telegram's `file_id` so the same media file isn't uploaded twice.
- **Safe, Resumable & Auditable:** Defaults to `--dry-run`, rejects public groups, respects Telegram `429 retry_after`, marks ambiguous upload timeouts as `uncertain` instead of blindly duplicating messages, and checkpoints every step in SQLite.
- **Live On-Demand Saving Bot (`python -m igarchive bot`):** Share any Instagram Reel, photo, or carousel link directly from your phone into a Telegram Topic (auto-archives there), DM your bot (pick a collection via inline buttons), or quick-save to `Inbox`.

> **Rights & Personal Use Notice:** This is a personal archiving tool. Only download and archive media you own or have permission to copy. Do not use it to bypass private-account restrictions or platform rate limits.

---

## Table of Contents

- [Prerequisites](#prerequisites)
- [Installation (macOS / Linux)](#installation-macos--linux)
- [Step 1 — Create Your Telegram Bot & Private Forum Group](#step-1--create-your-telegram-bot--private-forum-group)
- [Step 2 — Run the Interactive Setup Wizard](#step-2--run-the-interactive-setup-wizard)
- [Step 3 — Download Your Instagram Saved Collections](#step-3--download-your-instagram-saved-collections)
- [Step 4 — Bulk Scan, Plan & Migrate](#step-4--bulk-scan-plan--migrate)
- [Step 5 — Live On-Demand Saving Bot](#step-5--live-on-demand-saving-bot)
- [Multi-Friend Mode & 24/7 Hosting (Android Termux, Raspberry Pi, Docker, VPS, macOS)](#multi-friend-mode--247-hosting)
- [Incremental Sync & CLI Reference](#incremental-sync--cli-reference)
- [Oversized Videos (>50 MB) & Local Bot API Server](#oversized-videos-50-mb--local-bot-api-server)
- [Privacy, Security & Backups](#privacy-security--backups)
- [Running Automated Tests](#running-automated-tests)
- [Research & Architecture Notes](#research--architecture-notes)

---

## Prerequisites

- **[Python 3.12+](https://www.python.org/downloads/)**
- **[uv](https://docs.astral.sh/uv/getting-started/installation/)** *(recommended)* or `pip`
- **[FFmpeg & FFprobe](https://ffmpeg.org/)** (macOS via [Homebrew](https://brew.sh/)):
  ```bash
  brew install ffmpeg
  ```
- A **[Telegram](https://telegram.org/)** account (Desktop and/or mobile)

---

## Installation (macOS / Linux)

```bash
git clone https://github.com/sahilkashyap64/instagram-to-telegram.git
cd instagram-to-telegram

uv venv --python 3.12
source .venv/bin/activate
uv pip install -e ".[dev]"
```

Verify the CLI and run the offline test suite:

```bash
python -m igarchive --help
pytest -v
```

---

## Step 1 — Create Your Telegram Bot & Private Forum Group

1. **Create a bot with [`@BotFather`](https://t.me/BotFather):**
   - Send `/newbot`, choose a name and username (e.g. `@my_ig_archive_bot`), and copy the bot token.
   - *(Optional — required for Workflow A of the live bot, pasting raw Instagram links directly inside Topics):* send `/setprivacy` to `@BotFather` → select your bot → choose **`Disable`**.
2. **Create your private archive group in Telegram:**
   - Create a **New Group** with just yourself and your bot. Keep it **Private** (do **not** assign a public `@username`).
   - Open **Group Info → Edit → Topics** and toggle **Topics ON** *(this upgrades the group to a private forum supergroup)*.
   - Open **Group Info → Administrators → Add Administrator → your bot**, enable **Manage Topics** (plus Post/Delete Messages), and save.

---

## Step 2 — Run the Interactive Setup Wizard

```bash
python -m igarchive setup
```

The wizard will:
1. Prompt for your bot token with hidden input and store it in **macOS Keychain** *(fallback: `IGARCHIVE_BOT_TOKEN` in a git-ignored `.env` file — see [`.env.example`](.env.example))*.
2. Validate the token via `getMe`.
3. Give you a unique one-time command (e.g. `/igarchive_setup_a1b2c3d4`) to send inside your private group's `# General` topic.
4. Discover the group via `getUpdates` (refusing to silently delete webhooks if `409 Conflict` occurs).
5. Verify `type == "supergroup"`, `is_forum == true`, **reject publicly discoverable groups**, verify administrator + `can_manage_topics`, and ask for explicit confirmation before writing `~/.local/share/igarchive/config.json`.

---

## Step 3 — Download Your Instagram Saved Collections

Downloading and uploading are intentionally decoupled so you can use whichever existing Instagram downloader works best for your account. `igarchive` includes import adapters for **all** of these layouts (and never modifies or deletes your original files):

| Tool | Best For | Link |
| :--- | :--- | :--- |
| **[gallery-dl](https://github.com/mikf/gallery-dl)** *(bundled in `.venv`)* | Downloading a specific Saved Collection URL (`/USER/saved/COLLECTION/ID/`) with photos, Reels with audio, carousels, and full JSON captions/creator metadata | [github.com/mikf/gallery-dl](https://github.com/mikf/gallery-dl) |
| **[insta-boards](https://github.com/nimblemo/insta-boards)** | Full & incremental CLI sync of all Saved Collections into `data/raw/<slug>/` with JSON metadata | [github.com/nimblemo/insta-boards](https://github.com/nimblemo/insta-boards) |
| **[InstaSaver](https://github.com/Jean-Baptiste-Castel/instasaver)** | Free macOS/Windows desktop app that mirrors every Saved Collection as folders (media-only) | [github.com/Jean-Baptiste-Castel/instasaver](https://github.com/Jean-Baptiste-Castel/instasaver) |
| **[Instaloader](https://github.com/instaloader/instaloader)** | Flat `:saved` feed or individual post shortcodes with `.json.xz` & `.txt` metadata | [github.com/instaloader/instaloader](https://github.com/instaloader/instaloader) |
| **Custom Archive Folder** | `instagram-archive/<Collection>/<post_001>/image.jpg + metadata.json` or plain folders without metadata | Built-in |

### Quick Example Using `gallery-dl` (Already Installed in `.venv`)
1. Export your Instagram session cookies in Netscape format (e.g. Chrome extension **[Get cookies.txt LOCALLY](https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc)**) to `~/Downloads/cookies.txt` (`chmod 600 ~/Downloads/cookies.txt`).
2. Open your target Saved Collection in a browser, copy its URL (`https://www.instagram.com/<username>/saved/<collection-slug>/<collection-id>/`), and run:

```bash
# Test with the first 15 media files (--range 1-15); remove --range for the full collection
gallery-dl \
  --cookies ~/Downloads/cookies.txt \
  --write-metadata \
  --range 1-15 \
  -D "~/Downloads/Migration Test" \
  -o "extractor.instagram.filename={post_shortcode}_{num:>02}.{extension}" \
  -o "extractor.instagram.videos=true" \
  -o "extractor.instagram.sleep-request=2.0-4.5" \
  "https://www.instagram.com/YOUR_USERNAME/saved/migration-test/COLLECTION_ID/"
```

---

## Step 4 — Bulk Scan, Plan & Migrate

```bash
# 1. Scan a single collection folder or a parent folder containing multiple collections
python -m igarchive scan --source "~/Downloads/Migration Test"

# 2. Inspect indexed collections and mapped Telegram topics
python -m igarchive collections

# 3. Preview what will be uploaded (read-only)
python -m igarchive plan --collection "Migration Test"

# 4. Dry-run (default behavior — sends zero Telegram messages)
python -m igarchive migrate --collection "Migration Test" --limit 11 --dry-run

# 5. Execute live migration (prompts for explicit confirmation before uploading)
python -m igarchive migrate --collection "Migration Test" --limit 11 --execute
```

To migrate **all** indexed collections at once:
```bash
python -m igarchive migrate --all --dry-run
python -m igarchive migrate --all --execute
```

### Optional Flags
- `--as-document` — upload photos uncompressed via `sendDocument`
- `--compress-oversized` — compress >50 MB videos into a separate FFmpeg derivative (originals stay untouched)
- `--delay 1.5` — adjust conservative pacing between posts (seconds)

### Mapping an Existing Topic Manually
Because the Telegram Bot API has no `listForumTopics` endpoint, `igarchive` tracks topic mappings in SQLite. To bind a collection to a topic you already created manually in Telegram:
```bash
python -m igarchive map-topic --collection "Migration Test" --thread-id 42
```

---

## Step 5 — Live On-Demand Saving Bot

Run the single-user bot locally via Telegram long polling (no public HTTP endpoint required):

```bash
python -m igarchive bot --cookies ~/Downloads/cookies.txt
```

Press `Ctrl+C` for graceful shutdown. Any interrupted jobs are persisted in SQLite (`bot_jobs`) and recovered automatically on restart (`downloading`/`processing` → `pending`; `uploading` → `needs_manual_verification`).

### Saving Workflows
- **Workflow A — Share directly into a Topic:** Paste an Instagram link into any mapped Topic inside your private group → the bot downloads and uploads the actual media right into that Topic. *(Requires `/setprivacy` → `Disable` in `@BotFather`.)*
- **Workflow B — Share to the bot in DM:** Send an Instagram link directly to your bot → pick an existing collection, **`📥 Save to Inbox`**, or **`➕ New collection`** via inline buttons → the bot archives the media and replies with a clickable Telegram link. Duplicate links let you copy into another collection reusing Telegram's `file_id`.
- **Workflow C — Quick save to Inbox:** Save links into `Inbox`, then tap **`📁 Organize into another collection`** later to copy them into a real collection Topic. Only after the copy is confirmed does the bot offer an optional **`🗑 Remove Inbox copy`** button (never auto-deletes).

### Bot Commands
| Command | Description |
| :--- | :--- |
| `/start`, `/help` | Overview and usage guide |
| `/collections` | List all collections and mapped Telegram topics |
| `/newcollection <name>` | Create a new collection and Telegram Forum Topic |
| `/recent` | Show 10 most recently archived posts with direct Telegram links |
| `/search <query>` | Search locally indexed captions, `@creators`, and shortcodes |
| `/status` | Show archive totals and bot job queue state |
| `/retry` | Re-queue eligible `failed` jobs (never auto-retries `needs_manual_verification`) |
| `/cancel [job_id]` | Cancel a `pending` or `awaiting_collection` job |
| `/bind` | Bind your own private Telegram forum supergroup (multi-friend mode) |
| `/addfriend`, `/removefriend`, `/friends` | *(Owner only)* Manage allowlisted friends |

---

## Multi-Friend Mode & 24/7 Hosting

Want to run the bot without your laptop or share it with a small group of allowlisted friends (each with their own private Telegram forum group)?

See the full **[Deployment & Multi-Friend Hosting Guide (`DEPLOY.md`)](DEPLOY.md)** for ready-to-run setups covering:
- **Android Phone via Termux** ([`deploy/termux/`](deploy/termux/)) — 24/7 `tmux` + wake-lock or one-tap **Termux:Widget** `--once` sync (\$0/mo, residential IP!)
- **Home Server / Raspberry Pi** ([`docker-compose.yml`](docker-compose.yml)) — `docker compose up -d`
- **Cloud VPS + Tailscale Exit Node** — avoid Instagram datacenter IP blocks
- **macOS Auto-Start (`launchd`)** ([`deploy/macos/`](deploy/macos/)) — opt-in background service
- **Multi-Friend Allowlist** (`python -m igarchive friends add/list/remove`, `/addfriend`, `/bind`) with strict per-user isolation and zero Instagram password/cookie sharing.

---

## Incremental Sync & CLI Reference

When you download newly saved Instagram posts later, just re-run `scan` and `migrate`:
- New posts and new collections are detected automatically.
- Existing topics are reused; already-uploaded assets are skipped (0 duplicates).
- Archived posts are **never deleted** from SQLite or Telegram if unsaved/deleted on Instagram.

```bash
python -m igarchive status                        # Config, topic count, upload counts, recent runs
python -m igarchive resume --execute              # Resume pending/incomplete uploads
python -m igarchive retry-failed --execute        # Retry eligible failed uploads
python -m igarchive report                        # List failed, uncertain, oversized & missing items
python -m igarchive export-manifest -o manifest.json  # Export full SQLite archive manifest to JSON
python -m igarchive friends list                  # List allowlisted multi-user bot friends
```

---

## Oversized Videos (>50 MB) & Local Bot API Server

- The hosted Telegram Bot API (`https://api.telegram.org`) enforces a **10 MB** limit on `sendPhoto` and a **50 MB** limit on `sendVideo` / `sendDocument`.
- Oversized videos are **skipped and reported by default** (pass `--compress-oversized` to encode a separate <50 MB derivative while keeping the original).
- To upload videos up to **2 GB** natively without compression, you can run the official open-source **[Local Telegram Bot API Server](https://github.com/tdlib/telegram-bot-api)** and bind `igarchive` to it with:
  ```bash
  python -m igarchive setup --api-base-url http://localhost:8081
  ```

---

## Privacy, Security & Backups

- **Single-user allowlist:** The live bot accepts messages and callback queries strictly from your configured `owner_user_id` and private archive `chat_id`. Non-Instagram URLs, SSRF targets, and shell metacharacters are rejected.
- **Secret handling:** Bot tokens are stored in macOS Keychain (or git-ignored `.env`) and redacted from logs and error messages.
- **Telegram cloud-chat caveat:** Telegram supergroups are cloud-encrypted (client–server), **not** end-to-end encrypted. Do not store highly sensitive material that requires E2E encryption.
- **Backups:** Do not treat Telegram as your sole permanent archive. Keep your local originals, export manifests with `python -m igarchive export-manifest`, and periodically export your group via **Telegram Desktop → Group Info → ⋮ → Export chat history** (with Photos & Video files checked).

---

## Running Automated Tests

All tests run 100% offline using synthetic Pillow/FFmpeg media fixtures, temporary SQLite databases, in-memory Keychain doubles, and mocked Telegram HTTP responses:

```bash
pytest -v
```

---

## Research & Architecture Notes

See **[RESEARCH.md](RESEARCH.md)** for the full Phase 0 comparison of Instagram collection downloaders, Telegram Bot API limits, and live-bot reference implementations.

## License

[MIT](LICENSE)
