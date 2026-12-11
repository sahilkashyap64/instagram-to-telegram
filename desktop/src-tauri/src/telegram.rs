use crate::state::{scan_offline_posts, AppStateData, OfflinePost};
use reqwest::multipart::{Form, Part};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeSet;
use std::fs;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

const TG_API_BASE: &str = "https://api.telegram.org";

#[derive(Debug, Clone, Serialize)]
pub struct BotInfo { pub id: i64, pub username: String, pub first_name: String }
#[derive(Debug, Clone, Serialize)]
pub struct DiscoveredGroup { pub chat_id: i64, pub chat_title: String, pub owner_user_id: Option<i64> }
#[derive(Debug, Clone, Deserialize)]
pub struct TelegramUploadOptions { pub collection_ids: Vec<String>, pub delay_secs: f64 }
#[derive(Debug, Clone, Serialize)]
pub struct TelegramUploadSummary { pub uploaded_posts: usize, pub skipped_already_uploaded: usize, pub skipped_oversized: usize, pub failed_posts: usize }

fn api_url(token: &str, method: &str) -> String { format!("{TG_API_BASE}/bot{}/{method}", token.trim()) }

async fn tg_json(client: &reqwest::Client, token: &str, method: &str, payload: &Value) -> Result<Value, String> {
    for _ in 0..4 {
        let resp = client.post(api_url(token, method)).json(payload).send().await.map_err(|e| format!("{method}: {e}"))?;
        let status = resp.status().as_u16();
        let val: Value = resp.json().await.map_err(|e| format!("{method} JSON: {e}"))?;
        if status == 429 {
            tokio::time::sleep(Duration::from_secs(val.pointer("/parameters/retry_after").and_then(|v| v.as_u64()).unwrap_or(5) + 1)).await;
            continue;
        }
        if val.get("ok").and_then(|v| v.as_bool()) == Some(true) { return Ok(val.get("result").cloned().unwrap_or(Value::Null)); }
        return Err(val.get("description").and_then(|v| v.as_str()).unwrap_or("Telegram error").into());
    }
    Err(format!("{method} failed after retries"))
}

pub async fn verify_bot(token: &str) -> Result<BotInfo, String> {
    let client = reqwest::Client::builder().timeout(Duration::from_secs(20)).build().map_err(|e| e.to_string())?;
    let r = tg_json(&client, token, "getMe", &json!({})).await?;
    Ok(BotInfo { id: r.get("id").and_then(|v| v.as_i64()).unwrap_or(0), username: r.get("username").and_then(|v| v.as_str()).unwrap_or("").into(), first_name: r.get("first_name").and_then(|v| v.as_str()).unwrap_or("").into() })
}

pub async fn discover_group(token: &str, setup_code: &str) -> Result<DiscoveredGroup, String> {
    let client = reqwest::Client::builder().timeout(Duration::from_secs(25)).build().map_err(|e| e.to_string())?;
    let bot = verify_bot(token).await?;
    let updates = tg_json(&client, token, "getUpdates", &json!({"limit": 50, "allowed_updates": ["message"]})).await?;
    let (mut cid, mut uid) = (None, None);
    if let Some(arr) = updates.as_array() {
        for u in arr.iter().rev() {
            if u.pointer("/message/text").and_then(|v| v.as_str()).unwrap_or("").contains(setup_code) {
                cid = u.pointer("/message/chat/id").and_then(|v| v.as_i64());
                uid = u.pointer("/message/from/id").and_then(|v| v.as_i64());
                break;
            }
        }
    }
    let chat_id = cid.ok_or_else(|| format!("Send `{setup_code}` inside your private Telegram group (#General) and click Find My Group again."))?;
    let chat = tg_json(&client, token, "getChat", &json!({"chat_id": chat_id})).await?;
    if chat.get("type").and_then(|v| v.as_str()) != Some("supergroup") || chat.get("is_forum").and_then(|v| v.as_bool()) != Some(true) {
        return Err("Turn Topics ON in Group Info -> Edit -> Topics, then retry.".into());
    }
    if chat.get("username").and_then(|v| v.as_str()).map(|s| !s.is_empty()).unwrap_or(false) {
        return Err("Public groups are blocked for privacy. Use a Private group.".into());
    }
    let mem = tg_json(&client, token, "getChatMember", &json!({"chat_id": chat_id, "user_id": bot.id})).await?;
    if mem.get("status").and_then(|v| v.as_str()) != Some("administrator") || mem.get("can_manage_topics").and_then(|v| v.as_bool()) != Some(true) {
        return Err("Add your bot as Admin with 'Manage Topics' permission enabled.".into());
    }
    Ok(DiscoveredGroup { chat_id, chat_title: chat.get("title").and_then(|v| v.as_str()).unwrap_or("Private Archive").into(), owner_user_id: uid })
}

fn caption_for(post: &OfflinePost) -> String {
    let mut parts = Vec::new();
    if !post.username.is_empty() { parts.push(format!("@{}", post.username)); }
    if !post.caption.trim().is_empty() { parts.push(post.caption.trim().into()); }
    if !post.source_url.is_empty() { parts.push(post.source_url.clone()); }
    let full = parts.join("\n\n");
    if full.chars().count() > 1000 { format!("{}...", full.chars().take(997).collect::<String>()) } else { full }
}

async fn send_post(client: &reqwest::Client, token: &str, chat_id: i64, tid: i64, post: &OfflinePost) -> Result<bool, String> {
    for m in &post.media {
        let lim = if m.media_type == "video" { 50 * 1024 * 1024 } else { 10 * 1024 * 1024 };
        if m.size_bytes > lim { return Ok(false); }
    }
    let cap = caption_for(post);
    if post.media.len() == 1 {
        let it = &post.media[0];
        let bytes = fs::read(&it.path).map_err(|e| e.to_string())?;
        let (method, field) = if it.media_type == "video" { ("sendVideo", "video") } else { ("sendPhoto", "photo") };
        for _ in 0..4 {
            let mut form = Form::new().text("chat_id", chat_id.to_string()).text("message_thread_id", tid.to_string()).part(field, Part::bytes(bytes.clone()).file_name(it.filename.clone()));
            if !cap.is_empty() { form = form.text("caption", cap.clone()); }
            if it.media_type == "video" { form = form.text("supports_streaming", "true"); }
            let resp = client.post(api_url(token, method)).multipart(form).send().await.map_err(|e| e.to_string())?;
            let st = resp.status().as_u16();
            let val: Value = resp.json().await.map_err(|e| e.to_string())?;
            if st == 429 { tokio::time::sleep(Duration::from_secs(val.pointer("/parameters/retry_after").and_then(|v| v.as_u64()).unwrap_or(5) + 1)).await; continue; }
            if val.get("ok").and_then(|v| v.as_bool()) == Some(true) { return Ok(true); }
            return Err(val.get("description").and_then(|v| v.as_str()).unwrap_or("upload failed").into());
        }
        return Err("429 retry limit".into());
    }
    for (ci, chunk) in post.media.chunks(10).enumerate() {
        for _ in 0..4 {
            let mut form = Form::new().text("chat_id", chat_id.to_string()).text("message_thread_id", tid.to_string());
            let mut spec = Vec::new();
            for (i, it) in chunk.iter().enumerate() {
                let att = format!("file{i}");
                let bytes = fs::read(&it.path).map_err(|e| e.to_string())?;
                form = form.part(att.clone(), Part::bytes(bytes).file_name(it.filename.clone()));
                let mut e = json!({"type": if it.media_type == "video" { "video" } else { "photo" }, "media": format!("attach://{att}")});
                if it.media_type == "video" { e["supports_streaming"] = json!(true); }
                if ci == 0 && i == 0 && !cap.is_empty() { e["caption"] = json!(cap.clone()); }
                spec.push(e);
            }
            form = form.text("media", serde_json::to_string(&spec).unwrap_or_default());
            let resp = client.post(api_url(token, "sendMediaGroup")).multipart(form).send().await.map_err(|e| e.to_string())?;
            let st = resp.status().as_u16();
            let val: Value = resp.json().await.map_err(|e| e.to_string())?;
            if st == 429 { tokio::time::sleep(Duration::from_secs(val.pointer("/parameters/retry_after").and_then(|v| v.as_u64()).unwrap_or(5) + 1)).await; continue; }
            if val.get("ok").and_then(|v| v.as_bool()) == Some(true) { break; }
            return Err(val.get("description").and_then(|v| v.as_str()).unwrap_or("carousel failed").into());
        }
    }
    Ok(true)
}

pub async fn run_telegram_upload<FLog, FSave>(
    state: &mut AppStateData, opts: &TelegramUploadOptions, cancel: Arc<AtomicBool>, mut on_log: FLog, mut on_save: FSave,
) -> Result<TelegramUploadSummary, String>
where FLog: FnMut(&str), FSave: FnMut(&AppStateData) {
    let token = state.telegram.bot_token.clone();
    let chat_id = state.telegram.chat_id.ok_or_else(|| "Telegram group is not connected yet.".to_string())?;
    let client = reqwest::Client::builder().timeout(Duration::from_secs(180)).build().map_err(|e| e.to_string())?;
    let sel: BTreeSet<String> = opts.collection_ids.iter().cloned().collect();
    let posts: Vec<OfflinePost> = scan_offline_posts(Path::new(&state.archive_dir), state).into_iter().filter(|p| sel.is_empty() || sel.contains(&p.collection_id) || sel.contains(&p.collection_slug)).collect();
    let mut sum = TelegramUploadSummary { uploaded_posts: 0, skipped_already_uploaded: 0, skipped_oversized: 0, failed_posts: 0 };
    on_log(&format!("Uploading {} offline post(s) to '{}'...", posts.len(), state.telegram.chat_title));
    for post in &posts {
        if cancel.load(Ordering::Relaxed) { on_log("[telegram] Stopped cleanly."); break; }
        let key = format!("{}:{}", post.collection_id, post.id);
        if state.telegram.uploaded_keys.contains(&key) { sum.skipped_already_uploaded += 1; continue; }
        let tid = if let Some(&t) = state.telegram.topic_map.get(&post.collection_id) { t } else {
            let name: String = post.collection_name.chars().take(128).collect();
            let res = tg_json(&client, &token, "createForumTopic", &json!({"chat_id": chat_id, "name": name})).await?;
            let t = res.get("message_thread_id").and_then(|v| v.as_i64()).ok_or("No message_thread_id")?;
            state.telegram.topic_map.insert(post.collection_id.clone(), t);
            on_save(state);
            on_log(&format!("Created Topic '{name}' (thread_id={t})"));
            t
        };
        match send_post(&client, &token, chat_id, tid, post).await {
            Ok(true) => { state.telegram.uploaded_keys.insert(key); on_save(state); sum.uploaded_posts += 1; on_log(&format!("  [tg] Uploaded {} -> '{}' ({} done)", post.id, post.collection_name, sum.uploaded_posts)); }
            Ok(false) => { sum.skipped_oversized += 1; on_log(&format!("  [skip] {} exceeds 50 MB limit (kept offline)", post.id)); }
            Err(e) => { sum.failed_posts += 1; on_log(&format!("  [err] {}: {e}", post.id)); }
        }
        tokio::time::sleep(Duration::from_millis((opts.delay_secs.max(1.0) * 1000.0) as u64)).await;
    }
    Ok(sum)
}
