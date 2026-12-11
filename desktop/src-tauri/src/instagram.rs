use crate::cookies::InstagramSession;
use crate::state::{slugify, AppStateData, CollectionRecord};
use chrono::{DateTime, Utc};
use rand::Rng;
use reqwest::header::{HeaderMap, HeaderValue, COOKIE, REFERER, USER_AGENT};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

const IG_WEB_APP_ID: &str = "936619743392459";
const IG_MOBILE_APP_ID: &str = "567067343352427";
const IG_MOBILE_UA: &str = "Instagram 449.0.0.52.84 Android (34/14; 480dpi; 1344x2992; Google/google; Pixel 8 Pro; husky; husky; en_US; 1079242191)";
const BROWSER_UA: &str = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";

#[derive(Debug, Clone, Deserialize)]
pub struct BatchDownloadOptions {
    pub collection_ids: Vec<String>,
    pub batch_limit: usize,
    pub cooldown_minutes: u64,
    pub base_delay_secs: f64,
    pub skip_done: bool,
    #[serde(default)]
    pub new_only: bool,
}

#[derive(Debug, Clone, Serialize)]
pub struct BatchDownloadSummary {
    pub downloaded_new: usize,
    pub skipped_existing: usize,
    pub skipped_broken: usize,
    pub stopped_reason: String,
}

struct MediaDownload { url: String, ext: &'static str, media_type: &'static str }

fn b64_encode(input: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    for chunk in input.chunks(3) {
        let b0 = chunk[0] as u32;
        let b1 = if chunk.len() > 1 { chunk[1] as u32 } else { 0 };
        let b2 = if chunk.len() > 2 { chunk[2] as u32 } else { 0 };
        let n = (b0 << 16) | (b1 << 8) | b2;
        out.push(TABLE[((n >> 18) & 63) as usize] as char);
        out.push(TABLE[((n >> 12) & 63) as usize] as char);
        out.push(if chunk.len() > 1 { TABLE[((n >> 6) & 63) as usize] as char } else { '=' });
        out.push(if chunk.len() > 2 { TABLE[(n & 63) as usize] as char } else { '=' });
    }
    out
}

fn stable_hex16(seed: &str) -> String {
    let mut h: u64 = 0xcbf29ce484222325;
    for b in seed.as_bytes() { h ^= *b as u64; h = h.wrapping_mul(0x100000001b3); }
    format!("{h:016x}")
}

fn build_ig_bearer(session: &InstagramSession, decode_sid: bool) -> (String, String, String) {
    let sid = if decode_sid {
        session.sessionid.trim().replace("%3A", ":").replace("%3a", ":")
    } else {
        session.sessionid.trim().to_string()
    };
    let uid = if !session.ds_user_id.trim().is_empty() {
        session.ds_user_id.trim().to_string()
    } else {
        sid.split([':', '%']).next().unwrap_or("").to_string()
    };
    let payload = json!({"ds_user_id": uid, "sessionid": sid, "should_use_header_over_cookies": true}).to_string();
    (format!("Bearer IGT:2:{}", b64_encode(payload.as_bytes())), sid, uid)
}

fn build_client_with(session: &InstagramSession, decode_sid: bool) -> Result<reqwest::Client, String> {
    let mut headers = HeaderMap::new();
    let (bearer, sid, uid) = build_ig_bearer(session, decode_sid);
    let h1 = stable_hex16(&format!("dev:{uid}"));
    let h2 = stable_hex16(&format!("uuid:{uid}"));
    let dev_uuid = format!("{}-{}-4{}-a{}-{}", &h1[0..8], &h1[8..12], &h1[13..16], &h2[1..4], &h2[4..16]);
    headers.insert(USER_AGENT, HeaderValue::from_static(IG_MOBILE_UA));
    headers.insert(reqwest::header::AUTHORIZATION, HeaderValue::from_str(&bearer).map_err(|e| e.to_string())?);
    headers.insert("X-IG-App-ID", HeaderValue::from_static(IG_MOBILE_APP_ID));
    headers.insert("X-IG-Capabilities", HeaderValue::from_static("3brTv10="));
    headers.insert("X-IG-Connection-Type", HeaderValue::from_static("WIFI"));
    headers.insert("X-IG-WWW-Claim", HeaderValue::from_static("0"));
    headers.insert("Accept-Language", HeaderValue::from_static("en-US"));
    if let Ok(v) = HeaderValue::from_str(&dev_uuid) { headers.insert("X-IG-Device-ID", v); }
    if let Ok(v) = HeaderValue::from_str(&format!("android-{h1}")) { headers.insert("X-IG-Android-ID", v); }
    let mut parts = vec![format!("sessionid={sid}")];
    if !uid.is_empty() { parts.push(format!("ds_user_id={uid}")); }
    if !session.csrftoken.trim().is_empty() { parts.push(format!("csrftoken={}", session.csrftoken.trim())); }
    if let Ok(v) = HeaderValue::from_str(&parts.join("; ")) { headers.insert(COOKIE, v); }
    reqwest::Client::builder().default_headers(headers).timeout(Duration::from_secs(60)).build().map_err(|e| e.to_string())
}

fn build_client(session: &InstagramSession) -> Result<reqwest::Client, String> {
    build_client_with(session, false)
}

fn check_rate_limit(status: u16, body: &str) -> Option<String> {
    if status == 429 { return Some("HTTP 429 Too Many Requests".into()); }
    if status == 401 || status == 403 { return Some(format!("HTTP {status} session expired or needs verification")); }
    let low = body.to_lowercase();
    for m in ["challenge_required", "checkpoint_required", "login_required", "feedback_required", "please wait a few minutes", "we restrict certain activity"] {
        if low.contains(m) { return Some(format!("Instagram flagged response ({m})")); }
    }
    None
}

async fn fetch_collections_attempt(session: &InstagramSession, existing: &AppStateData, decode_sid: bool) -> Result<(Vec<CollectionRecord>, String), String> {
    let client = build_client_with(session, decode_sid)?;
    let mut out = Vec::new();
    let mut max_id: Option<String> = None;
    let mut first_preview = String::new();
    loop {
        let mut url = "https://i.instagram.com/api/v1/collections/list/?collection_types=%5B%22ALL_MEDIA_AUTO_COLLECTION%22%2C%22PRODUCT_AUTO_COLLECTION%22%2C%22MEDIA%22%5D&max_id=".to_string();
        if let Some(ref cur) = max_id {
            url.push_str(&url::form_urlencoded::byte_serialize(cur.as_bytes()).collect::<String>());
        }
        let resp = client.get(&url).send().await.map_err(|e| format!("Network error: {e}"))?;
        let status = resp.status().as_u16();
        let body = resp.text().await.unwrap_or_default();
        if first_preview.is_empty() { first_preview = format!("HTTP {status} body={}", body.chars().take(200).collect::<String>()); }
        if let Some(r) = check_rate_limit(status, &body) { return Err(r); }
        if status >= 400 { return Err(format!("Instagram returned HTTP {status}: {}", body.chars().take(160).collect::<String>())); }
        let parsed: Value = serde_json::from_str(&body).map_err(|e| format!("Invalid JSON: {e}"))?;
        if parsed.get("status").and_then(|v| v.as_str()) == Some("fail") {
            return Err(format!("Instagram API failed: {}", parsed.get("message").and_then(|v| v.as_str()).unwrap_or("fail")));
        }
        if let Some(items) = parsed.get("items").and_then(|v| v.as_array()) {
            for item in items {
                let id = item.get("collection_id").or_else(|| item.get("id"))
                    .and_then(|v| v.as_str().map(String::from).or_else(|| v.as_u64().map(|n| n.to_string()))).unwrap_or_default();
                if id.is_empty() { continue; }
                let name = item.get("collection_name").or_else(|| item.get("name")).and_then(|v| v.as_str()).unwrap_or(&id).to_string();
                let prev = existing.collections.get(&id);
                out.push(CollectionRecord {
                    slug: slugify(&name, &id), id, name,
                    collection_type: item.get("collection_type").or_else(|| item.get("type")).and_then(|v| v.as_str()).unwrap_or("MEDIA").into(),
                    media_count: item.get("collection_media_count").or_else(|| item.get("media_count")).and_then(|v| v.as_u64()).unwrap_or(0),
                    synced_media_count: prev.map(|p| p.synced_media_count).unwrap_or(0),
                    done: prev.map(|p| p.done).unwrap_or(false),
                    cursor: prev.map(|p| p.cursor.clone()).unwrap_or_default(),
                    downloaded_ids: prev.map(|p| p.downloaded_ids.clone()).unwrap_or_default(),
                    last_synced_at: prev.map(|p| p.last_synced_at.clone()).unwrap_or_default(),
                });
            }
        }
        let more = parsed.get("more_available").and_then(|v| v.as_bool()).unwrap_or(false);
        let next = parsed.get("next_max_id").and_then(|v| v.as_str()).map(String::from);
        if !more || next.is_none() || next == max_id { break; }
        max_id = next;
        tokio::time::sleep(Duration::from_millis(800)).await;
    }
    Ok((out, first_preview))
}

pub async fn fetch_collections(session: &InstagramSession, existing: &AppStateData) -> Result<Vec<CollectionRecord>, String> {
    let mut diag = Vec::new();
    for dec in [false, !false] {
        match fetch_collections_attempt(session, existing, dec).await {
            Ok((cols, _)) if !cols.is_empty() => return Ok(cols),
            Ok((_, preview)) => diag.push(format!("dec={dec}: 0 items ({preview})")),
            Err(e) => diag.push(format!("dec={dec}: {e}")),
        }
    }
    Err(format!("Instagram returned 0 collections. Details: {}", diag.join(" | ")))
}

fn pick_video(n: &Value) -> Option<String> {
    n.get("video_versions")?.as_array()?.iter().max_by_key(|v| v.get("width").and_then(|x| x.as_u64()).unwrap_or(0) * v.get("height").and_then(|x| x.as_u64()).unwrap_or(0)).and_then(|v| v.get("url")?.as_str()).map(String::from)
}
fn pick_image(n: &Value) -> Option<String> {
    n.get("image_versions2")?.get("candidates")?.as_array()?.iter().max_by_key(|v| v.get("width").and_then(|x| x.as_u64()).unwrap_or(0) * v.get("height").and_then(|x| x.as_u64()).unwrap_or(0)).and_then(|v| v.get("url")?.as_str()).map(String::from)
}
fn extract_media(media: &Value) -> Vec<MediaDownload> {
    let mut list = Vec::new();
    if let Some(slides) = media.get("carousel_media").and_then(|v| v.as_array()) {
        for s in slides {
            if let Some(u) = pick_video(s) { list.push(MediaDownload { url: u, ext: "mp4", media_type: "video" }); }
            else if let Some(u) = pick_image(s) { list.push(MediaDownload { url: u, ext: "jpg", media_type: "photo" }); }
        }
        if !list.is_empty() { return list; }
    }
    if let Some(u) = pick_video(media) { list.push(MediaDownload { url: u, ext: "mp4", media_type: "video" }); }
    else if let Some(u) = pick_image(media) { list.push(MediaDownload { url: u, ext: "jpg", media_type: "photo" }); }
    list
}

async fn sleep_jittered(base_secs: f64, cancel: &AtomicBool) -> bool {
    let factor: f64 = rand::thread_rng().gen_range(0.75..1.35);
    let total_ms = ((base_secs.max(0.5) * factor) * 1000.0) as u64;
    let mut elapsed = 0u64;
    while elapsed < total_ms {
        if cancel.load(Ordering::Relaxed) { return true; }
        let step = (total_ms - elapsed).min(200);
        tokio::time::sleep(Duration::from_millis(step)).await;
        elapsed += step;
    }
    cancel.load(Ordering::Relaxed)
}

pub async fn run_safe_batch_download<FLog, FSave>(
    session: &InstagramSession, state: &mut AppStateData, opts: &BatchDownloadOptions,
    cancel: Arc<AtomicBool>, mut on_log: FLog, mut on_save: FSave,
) -> Result<BatchDownloadSummary, String>
where FLog: FnMut(&str), FSave: FnMut(&AppStateData) {
    let client = build_client(session)?;
    let cdn = reqwest::Client::builder().user_agent(BROWSER_UA).timeout(Duration::from_secs(120)).build().map_err(|e| e.to_string())?;
    let root = Path::new(&state.archive_dir).to_path_buf();
    fs::create_dir_all(&root).map_err(|e| e.to_string())?;
    let mut summary = BatchDownloadSummary { downloaded_new: 0, skipped_existing: 0, skipped_broken: 0, stopped_reason: "completed".into() };
    let mut batch_new = 0usize;

    for cid in &opts.collection_ids {
        if cancel.load(Ordering::Relaxed) { summary.stopped_reason = "user_stopped".into(); break; }
        let Some(snap) = state.collections.get(cid).cloned() else { continue; };
        let has_new = snap.media_count > snap.synced_media_count;
        if opts.skip_done && snap.done && !has_new {
            on_log(&format!("[skip] '{}' already up to date ({} posts)", snap.name, snap.downloaded_ids.len()));
            continue;
        }
        let col_dir = root.join(&snap.slug);
        fs::create_dir_all(&col_dir).map_err(|e| e.to_string())?;
        let mut cursor = if snap.done || opts.new_only { String::new() } else { snap.cursor.clone() };
        let mode_label = if opts.new_only && !snap.downloaded_ids.is_empty() { "new-only" } else if !cursor.is_empty() { "resuming" } else { "full" };
        on_log(&format!("\n-> Collection '{}' (saved {}/{}, mode={mode_label})", snap.name, snap.downloaded_ids.len(), snap.media_count));
        let (mut finished_col, mut consecutive_known, mut caught_up) = (false, 0usize, false);

        loop {
            if cancel.load(Ordering::Relaxed) { summary.stopped_reason = "user_stopped".into(); break; }
            if opts.batch_limit > 0 && batch_new >= opts.batch_limit {
                if opts.cooldown_minutes > 0 {
                    on_log(&format!("[batch] Reached {batch_new} new posts. Resting {} min...", opts.cooldown_minutes));
                    let total_s = opts.cooldown_minutes * 60;
                    for s in 0..total_s {
                        if cancel.load(Ordering::Relaxed) { summary.stopped_reason = "user_stopped".into(); break; }
                        if s % 60 == 0 { on_log(&format!("[batch] Cooldown: {} min left...", (total_s - s) / 60)); }
                        tokio::time::sleep(Duration::from_secs(1)).await;
                    }
                    if cancel.load(Ordering::Relaxed) { break; }
                    batch_new = 0;
                    on_log("[batch] Cooldown finished — resuming!");
                } else {
                    if let Some(c) = state.collections.get_mut(cid) { c.cursor = cursor.clone(); c.done = false; c.last_synced_at = Utc::now().to_rfc3339(); }
                    on_save(state);
                    on_log(&format!("[batch] Paused cleanly after {batch_new} new posts."));
                    summary.stopped_reason = "batch_limit".into();
                    return Ok(summary);
                }
            }

            let mut url = if cid == "ALL_MEDIA_AUTO_COLLECTION" {
                "https://i.instagram.com/api/v1/feed/saved/posts/?include_igtv_preview=false".to_string()
            } else {
                format!("https://i.instagram.com/api/v1/feed/collection/{cid}/?include_igtv_preview=false")
            };
            if !cursor.is_empty() { url.push_str("&max_id="); url.push_str(&url::form_urlencoded::byte_serialize(cursor.as_bytes()).collect::<String>()); }
            let resp = match client.get(&url).send().await {
                Ok(r) => r,
                Err(e) => { on_log(&format!("[warn] Network error: {e}")); summary.stopped_reason = "rate_limited".into(); on_save(state); return Ok(summary); }
            };
            let mut status = resp.status().as_u16();
            let mut body = resp.text().await.unwrap_or_default();
            if status == 404 && cid != "ALL_MEDIA_AUTO_COLLECTION" {
                if let Ok(r2) = client.get(&url.replace("/?", "/posts/?")).send().await { status = r2.status().as_u16(); body = r2.text().await.unwrap_or_default(); }
            }
            if let Some(reason) = check_rate_limit(status, &body) {
                if let Some(c) = state.collections.get_mut(cid) { c.cursor = cursor.clone(); c.done = false; }
                on_save(state);
                on_log(&format!("[STOPPED SAFELY] {reason}. Progress saved."));
                summary.stopped_reason = "rate_limited".into();
                return Ok(summary);
            }
            if status >= 400 { on_log(&format!("[warn] HTTP {status} for '{}'", snap.name)); summary.stopped_reason = "rate_limited".into(); on_save(state); return Ok(summary); }
            let Ok(parsed) = serde_json::from_str::<Value>(&body) else { summary.stopped_reason = "rate_limited".into(); on_save(state); return Ok(summary); };
            let items = parsed.get("items").and_then(|v| v.as_array()).cloned().unwrap_or_default();

            for entry in &items {
                if cancel.load(Ordering::Relaxed) { summary.stopped_reason = "user_stopped".into(); break; }
                let media = entry.get("media").unwrap_or(entry);
                let pk = media.get("pk").and_then(|v| v.as_str().map(String::from).or_else(|| v.as_u64().map(|n| n.to_string()))).or_else(|| media.get("id").and_then(|v| v.as_str()).map(String::from)).unwrap_or_default();
                if pk.is_empty() { summary.skipped_broken += 1; continue; }
                if state.collections.get(cid).map(|c| c.downloaded_ids.contains(&pk)).unwrap_or(false) {
                    summary.skipped_existing += 1;
                    if opts.new_only && !snap.downloaded_ids.is_empty() {
                        consecutive_known += 1;
                        if consecutive_known >= 8 { caught_up = true; break; }
                    }
                    continue;
                }
                consecutive_known = 0;

                let dls = extract_media(media);
                if dls.is_empty() { summary.skipped_broken += 1; continue; }
                let code = media.get("code").and_then(|v| v.as_str()).unwrap_or("").to_string();
                let username = media.get("user").and_then(|u| u.get("username")).and_then(|v| v.as_str()).unwrap_or("").to_string();
                let caption = media.get("caption").and_then(|c| c.get("text")).and_then(|v| v.as_str()).unwrap_or("").to_string();
                let taken_at = media.get("taken_at").and_then(|v| v.as_i64()).and_then(|s| DateTime::from_timestamp(s, 0)).map(|dt: DateTime<Utc>| dt.to_rfc3339()).unwrap_or_else(|| Utc::now().to_rfc3339());
                let source_url = if !code.is_empty() { format!("https://www.instagram.com/p/{code}/") } else { String::new() };

                let mut saved_files = Vec::new();
                let mut ok_post = true;
                for (idx, dl) in dls.iter().enumerate() {
                    let fname = format!("{pk}_{:02}.{}", idx + 1, dl.ext);
                    let dest = col_dir.join(&fname);
                    if dest.is_file() { saved_files.push(json!({"filename": fname, "media_type": dl.media_type, "size_bytes": fs::metadata(&dest).map(|m| m.len()).unwrap_or(0)})); continue; }
                    match cdn.get(&dl.url).send().await {
                        Ok(r) if r.status().is_success() => match r.bytes().await {
                            Ok(bytes) => if fs::write(&dest, &bytes).is_ok() { saved_files.push(json!({"filename": fname, "media_type": dl.media_type, "size_bytes": bytes.len()})); } else { ok_post = false; },
                            Err(_) => { ok_post = false; }
                        },
                        _ => { ok_post = false; }
                    }
                }
                if ok_post && !saved_files.is_empty() {
                    let meta = json!({"id": pk, "code": code, "username": username, "caption": caption, "taken_at": taken_at, "source_url": source_url, "collection_id": cid, "collection_name": snap.name, "media_files": saved_files});
                    let _ = fs::write(col_dir.join(format!("{pk}.json")), serde_json::to_string_pretty(&meta).unwrap_or_default());
                    if let Some(c) = state.collections.get_mut(cid) { c.downloaded_ids.insert(pk.clone()); c.last_synced_at = Utc::now().to_rfc3339(); }
                    summary.downloaded_new += 1; batch_new += 1; on_save(state);
                    on_log(&format!("  + NEW [{batch_new}] @{} ({} file{})", if username.is_empty() { "instagram" } else { &username }, saved_files.len(), if saved_files.len() == 1 { "" } else { "s" }));
                    if sleep_jittered(opts.base_delay_secs, &cancel).await { summary.stopped_reason = "user_stopped".into(); break; }
                } else { summary.skipped_broken += 1; }
            }

            if caught_up { on_log(&format!("  ✓ Caught up on '{}' — stopped early!", snap.name)); finished_col = true; break; }
            if cancel.load(Ordering::Relaxed) { if let Some(c) = state.collections.get_mut(cid) { c.cursor = cursor.clone(); c.done = false; } on_save(state); break; }
            let more = parsed.get("more_available").and_then(|v| v.as_bool()).unwrap_or(false);
            let next = parsed.get("next_max_id").and_then(|v| v.as_str()).unwrap_or("").to_string();
            if !more || next.is_empty() || next == cursor { finished_col = true; break; }
            cursor = next;
            if let Some(c) = state.collections.get_mut(cid) { c.cursor = cursor.clone(); c.done = false; }
            on_save(state);
            if sleep_jittered(opts.base_delay_secs, &cancel).await { summary.stopped_reason = "user_stopped".into(); break; }
        }
        if finished_col {
            if let Some(c) = state.collections.get_mut(cid) { c.done = true; c.synced_media_count = c.media_count; c.cursor.clear(); c.last_synced_at = Utc::now().to_rfc3339(); }
            on_save(state);
            on_log(&format!("✓ Up to date: '{}'", snap.name));
        }
    }
    Ok(summary)
}
