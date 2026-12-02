# Research & Feasibility Findings (Phase 0)

This document summarizes our inspection of the reference Instagram downloaders and the official **Telegram Bot API** before implementing `igarchive`.

---

## 1. Instagram Downloaders Evaluation

We keep **Instagram downloading** and **Telegram archiving** strictly decoupled so `igarchive` never reinvents an Instagram scraper and never bypasses authentication or platform rate limits.

| Project | Maintenance (checked Dec 2026) | License | Auth Method | Saved Collections Support | Metadata Output | Verdict |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **[InstaSaver](https://github.com/Jean-Baptiste-Castel/instasaver)** | Active (`2026-08-31`, v1.1 DMG/EXE) | MIT | Reads local browser cookies via `browser_cookie3` (no password typed) | **Yes** — mirrors every Saved Collection as a local folder via Instagram web GraphQL queries (`doc_id`) + Instaloader | **Media only** (intentionally omits metadata files) | Great zero-CLI Mac app for mirroring all collections as folders; lacks caption/creator JSON metadata. |
| **[insta-boards](https://github.com/nimblemo/insta-boards)** | Active (`2026-09-11`, PyPI `uv tool install insta-boards`) | MIT | `instagrapi` session (`sessionid` cookie or settings) | **Yes** — cursor-based full & incremental sync of every Saved Collection into `data/raw/<slug>/` | **Yes** — `metadata.json` per collection + `<pk>.json` per item + `instagram_sync.json` state | Excellent CLI option for full-library incremental sync with JSON metadata. |
| **[Instaloader](https://github.com/instaloader/instaloader)** | Active (`2026-12-01`, 14k+ stars) | MIT | Session / browser cookie / login | **No native named collections** (`:saved` downloads flat saved feed; issue #544 remains open) | **Yes** — `.json.xz` / `.json` + `.txt` sidecars + video `.jpg` thumbnails | Rock-solid media & metadata format; useful for single posts/shortcodes or flat `:saved`. |
| **[gallery-dl](https://github.com/mikf/gallery-dl)** *(bonus verified)* | Active (`v1.32.21`) | GPL-2.0 | `cookies.txt` or `--cookies-from-browser` | **Yes** — built-in `InstagramCollectionExtractor` for `/USER/saved/COLLECTION/ID/` | **Yes** — `<file>.json` per-item sidecars with `description`, `username`, `fullname`, `post_shortcode`, `post_url`, `num`, `count` | Empirically verified on macOS: downloads photos (including `.webp`), Reels with AAC audio, carousels, and full Unicode/emoji captions. |

### Importer Strategy for `igarchive`
Rather than coupling to a single downloader, `igarchive`'s local importer supports **all** of these layouts out of the box via import adapters:
1. **Standard Archive Layout** (`instagram-archive/<Collection>/<post_xxx>/image.jpg` + `metadata.json`)
2. **`gallery-dl` Layout** (`<Collection>/<shortcode>_01.jpg` + `<shortcode>_01.jpg.json`, including `.webp` images)
3. **`insta-boards` Layout** (`data/raw/<slug>/metadata.json` + `<pk>.json` + `<pk>_<idx>.<ext>`)
4. **`Instaloader` / `InstaSaver` Layout** (`<Collection>/2026-..._UTC_1.jpg`, `.json.xz`, `.json`, `.txt`, and paired video thumbnail `.jpg`s)
5. **Plain Media Folders** (valid images/videos imported cleanly even with zero metadata files)

---

## 2. Telegram Bot API Capabilities & Verified Constraints

Verified against [core.telegram.org/bots/api](https://core.telegram.org/bots/api), [bots/faq](https://core.telegram.org/bots/faq), and [bots/features](https://core.telegram.org/bots/features):

### File Size & Media Limits (Standard Hosted Bot API `https://api.telegram.org`)
- **`sendPhoto`:** Up to **10 MB** per multipart upload; supports JPEG and PNG reliably. Other formats (such as `.webp` from Instagram) must be converted to a separate JPEG derivative before uploading via `sendPhoto`, preserving the original file untouched.
- **`sendDocument`:** Up to **50 MB** per multipart upload (optional uncompressed mode for photos when Telegram recompression is undesirable).
- **`sendVideo`:** Up to **50 MB** per multipart upload. Supports `supports_streaming=true`, `width`, `height`, and `duration` for inline playback. MP4 container with H.264 video + AAC audio gives universal iOS/macOS/Android/Desktop playback.
- **Oversized Videos (>50 MB):**
  - By default, `igarchive` skips and reports videos exceeding 50 MB without modifying originals.
  - With explicit `--compress-oversized`, `igarchive` generates a separate H.264/AAC derivative targeting <48 MB while preserving the original file.
  - **Future Enhancement:** Running the official open-source [Local Telegram Bot API Server](https://github.com/tdlib/telegram-bot-api) raises upload limits from 50 MB to **2,000 MB (2 GB)**; `igarchive` supports configuring a custom Bot API base URL (`--api-base-url`) when desired.
- **`sendMediaGroup` (Carousels):**
  - Accepts **2 to 10** `InputMediaPhoto` / `InputMediaVideo` items per call (mixed photo + video albums are natively supported!).
  - Carousels with >10 items are split into ordered batches (with any trailing single item uploaded via `sendPhoto`/`sendVideo` so no item is ever silently omitted).
  - Caption is attached to the first item in the album so Telegram renders it cleanly below the album.

### Captions & Text Limits
- **Media captions:** Max **1,024 characters**. Overflow text is sent in follow-up `sendMessage` calls (max **4,096 characters** each) to the exact same `message_thread_id`.
- **Untrusted text safety:** Captions are sent as **plain text** (no `parse_mode`), preventing broken Markdown/HTML entities or formatting injection from arbitrary Instagram captions.

### Forum Topics & Supergroup Rules
- **Destination validation:**
  - `getChat` must return `type == "supergroup"` and `is_forum == true`.
  - Publicly discoverable groups (`username` present) are **rejected** to keep the archive private.
  - `getChatMember(chat_id, bot_id)` must return `status == "administrator"` and `can_manage_topics == true`.
- **No list-all-topics endpoint:** The Telegram Bot API has `createForumTopic`, `editForumTopic`, `closeForumTopic`, etc., but **does not provide a `getForumTopics` listing endpoint**. Therefore, `igarchive` treats its local SQLite `telegram_topics` table as the source of truth for collection-to-`message_thread_id` mappings, and provides `igarchive map-topic` to manually bind existing topics.
- **Topic names:** 1–128 characters, UTF-8/Unicode and emoji supported. Duplicate normalized names are disambiguated deterministically.
- **Strict thread routing:** Every upload passes an explicit `message_thread_id`. `igarchive` never falls back to the General topic (`thread_id=1`) and stops immediately if the destination group or topic cannot be verified.

### Rate Limits, Reliability & Ambiguous Outcomes
- **HTTP `429 Too Many Requests`:** Telegram returns `parameters.retry_after` (seconds). Bots must pause for `retry_after` (+ small buffer) before resuming. Conservative sequential uploads minimize throttling (~20 messages/minute per group is a safe rule of thumb).
- **Webhook conflict (`HTTP 409`):** `getUpdates` fails with `409 Conflict` if a webhook is active on the bot. `igarchive setup` surfaces this error clearly and never silently deletes an existing webhook.
- **No idempotency key:** Telegram Bot API does not offer a client-side idempotency key for `sendPhoto`/`sendVideo`/`sendMediaGroup`. If a read/write timeout occurs *after* transmitting an upload, the message may have succeeded on Telegram's servers. `igarchive` records such attempts as `uncertain` (`needs_manual_verification`) rather than blindly retrying and creating duplicates.
- **`file_id` reuse:** Once a file is uploaded, Telegram returns `file_id` and `file_unique_id`. If the same Instagram post belongs to multiple collections, subsequent collection uploads reuse `file_id` without re-uploading binary bytes.

### Privacy & Durability Limitations
- Telegram supergroups are **cloud-encrypted** (client-server), **not** end-to-end encrypted (Secret Chats do not support bots or supergroups).
- Telegram is a convenient personal browsing/playback mirror, **not** guaranteed permanent cold storage. Always keep your local originals and SQLite/JSON manifest backups, and periodically export your archive via **Telegram Desktop → Group Info → Export chat history**.

---

## 3. Live On-Demand Saving Bot References

Evaluated before implementing `python -m igarchive bot`:

| Repository | Status (Dec 2026) | License | Assessment |
| :--- | :--- | :--- | :--- |
| **[minya/videodlbot](https://github.com/minya/videodlbot)** | Active (`2026-11-15`) | None declared | Cannot reuse code directly (unlicensed); video-focused. |
| **[Freehit615/Insta-Reel](https://github.com/Freehit615/Insta-Reel)** | Unavailable (`404 Not Found`) | N/A | Repository no longer publicly accessible. |
| **[tgbot-collection/ytdlbot](https://github.com/tgbot-collection/ytdlbot)** | Active (`2026-04-22`, 733★) | Apache-2.0 | Multi-user Redis/Celery stack; heavier than a local-first SQLite single-user bot, and `yt-dlp` skips photo posts & image carousels. |
| **[yt-dlp/yt-dlp](https://github.com/yt-dlp/yt-dlp)** | Active (`2026-12-02`, 212k★) | Unlicense | Best-in-class for video extraction, but skips Instagram photo-only posts and photo slides in carousels. |
| **[gallery-dl](https://github.com/mikf/gallery-dl)** | Active (`v1.32.21`) | GPL-2.0 | Invoked safely as an external CLI (`shell=False`, `--` separator); downloads Reels with audio, single photos, and mixed-media carousels with full JSON metadata (`description`, `username`, `post_shortcode`, `post_url`). |

### Bot Architecture Decisions
- **Unified runtime (`python -m igarchive bot`):** Reuses `ArchiveDB`, `importer`, `media`, `captions`, `migrator`, and `TelegramClient` in the same package — no Redis, no Celery, no public HTTP webhook server required.
- **Long polling + SQLite job queue:** Uses `getUpdates` long polling with graceful `SIGINT`/`SIGTERM` shutdown and startup recovery (`downloading`/`processing` → `pending`; `uploading` → `needs_manual_verification`).
- **Strict single-user security:** Allowlists only `owner_user_id` and the bound private supergroup `chat_id`; rejects unauthorized users/chats, non-Instagram hosts, SSRF/IP URLs, and shell metacharacters.
- **BotFather Group Privacy note:** For **Workflow A** (pasting raw Instagram links directly into a Telegram Forum Topic without a `/` prefix), disable BotFather Group Privacy (`/setprivacy` → `Disable`) for the bot so Telegram delivers non-command messages in your private archive group.
