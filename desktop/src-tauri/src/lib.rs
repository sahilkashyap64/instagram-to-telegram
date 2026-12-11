pub mod cookies;
pub mod instagram;
pub mod state;
pub mod telegram;

use crate::cookies::{from_cookie_pairs, parse_cookies_text};
use crate::instagram::{fetch_collections, run_safe_batch_download, BatchDownloadOptions, BatchDownloadSummary};
use crate::state::{load_state_from, save_state_to, scan_offline_posts, settings_file_path, AppStateData, CollectionRecord, OfflinePost};
use crate::telegram::{discover_group, run_telegram_upload, verify_bot, BotInfo, DiscoveredGroup, TelegramUploadOptions, TelegramUploadSummary};
use serde::Serialize;
use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use tauri::{AppHandle, Emitter, Manager, State, WebviewUrl, WebviewWindowBuilder};
use url::Url;

pub struct ManagedApp {
    pub state_path: PathBuf,
    pub data: Mutex<AppStateData>,
    pub running: AtomicBool,
    pub cancel_flag: Arc<AtomicBool>,
}

impl ManagedApp {
    pub fn new() -> Self {
        let state_path = settings_file_path();
        let data = load_state_from(&state_path);
        Self { state_path, data: Mutex::new(data), running: AtomicBool::new(false), cancel_flag: Arc::new(AtomicBool::new(false)) }
    }
    fn persist(&self, snapshot: &AppStateData) { let _ = save_state_to(&self.state_path, snapshot); }
}

#[derive(Debug, Clone, Serialize)]
pub struct PublicStatus {
    pub archive_dir: String, pub instagram_connected: bool, pub instagram_user_id: String,
    pub telegram_connected: bool, pub telegram_bot_username: String, pub telegram_chat_title: String,
    pub telegram_chat_id: Option<i64>, pub telegram_uploaded_count: usize,
    pub collections: Vec<CollectionRecord>, pub running: bool,
}

fn build_status(m: &ManagedApp) -> PublicStatus {
    let d = m.data.lock().expect("lock");
    let mut cols: Vec<CollectionRecord> = d.collections.values().cloned().collect();
    cols.sort_by(|a, b| {
        let a_all = a.id == "ALL_MEDIA_AUTO_COLLECTION"; let b_all = b.id == "ALL_MEDIA_AUTO_COLLECTION";
        let a_new = if !a_all && a.synced_media_count > 0 && a.media_count > a.synced_media_count { a.media_count - a.synced_media_count } else { 0 };
        let b_new = if !b_all && b.synced_media_count > 0 && b.media_count > b.synced_media_count { b.media_count - b.synced_media_count } else { 0 };
        a_all.cmp(&b_all).then_with(|| b_new.cmp(&a_new)).then_with(|| b.media_count.cmp(&a.media_count))
    });
    PublicStatus {
        archive_dir: d.archive_dir.clone(),
        instagram_connected: d.instagram.as_ref().map(|s| s.is_valid()).unwrap_or(false),
        instagram_user_id: d.instagram.as_ref().map(|s| s.ds_user_id.clone()).unwrap_or_default(),
        telegram_connected: !d.telegram.bot_token.is_empty() && d.telegram.chat_id.is_some(),
        telegram_bot_username: d.telegram.bot_username.clone(),
        telegram_chat_title: d.telegram.chat_title.clone(),
        telegram_chat_id: d.telegram.chat_id,
        telegram_uploaded_count: d.telegram.uploaded_keys.len(),
        collections: cols,
        running: m.running.load(Ordering::Relaxed),
    }
}

#[tauri::command] fn get_status(m: State<'_, ManagedApp>) -> PublicStatus { build_status(&m) }

#[tauri::command]
fn set_archive_dir(dir: String, m: State<'_, ManagedApp>) -> Result<PublicStatus, String> {
    let t = dir.trim();
    if t.is_empty() { return Err("Archive path cannot be empty.".into()); }
    let exp = if let Some(rest) = t.strip_prefix("~/") { dirs::home_dir().unwrap_or_else(|| PathBuf::from(".")).join(rest).to_string_lossy().to_string() } else { t.into() };
    { let mut d = m.data.lock().expect("lock"); d.archive_dir = exp; m.persist(&d); }
    Ok(build_status(&m))
}

#[tauri::command]
fn open_ig_login_window(app: AppHandle) -> Result<(), String> {
    if let Some(w) = app.get_webview_window("ig-login") { let _ = w.set_focus(); return Ok(()); }
    let u = Url::parse("https://www.instagram.com/accounts/login/").map_err(|e| e.to_string())?;
    WebviewWindowBuilder::new(&app, "ig-login", WebviewUrl::External(u))
        .title("Log in to Instagram — then return to IG Archive Studio")
        .inner_size(500.0, 720.0).resizable(true).build().map_err(|e| e.to_string())?;
    Ok(())
}

#[tauri::command]
async fn capture_ig_login_cookies(app: AppHandle, m: State<'_, ManagedApp>) -> Result<PublicStatus, String> {
    let win = app.get_webview_window("ig-login").ok_or("Click 'Log in with Instagram' first.")?;
    let _ = app.emit("app-log", "Reading session cookies from Instagram login window...");
    let mut pairs = BTreeMap::new();
    if let Ok(all) = win.cookies() {
        for c in all {
            let dom = c.domain().unwrap_or("");
            if dom.is_empty() || dom.contains("instagram.com") {
                pairs.insert(c.name().to_string(), c.value().to_string());
            }
        }
    }
    if !pairs.contains_key("sessionid") {
        if let Ok(url) = Url::parse("https://www.instagram.com/") {
            if let Ok(raw) = win.cookies_for_url(url) {
                for c in raw { pairs.insert(c.name().to_string(), c.value().to_string()); }
            }
        }
    }
    let _ = app.emit("app-log", format!("Found {} Instagram cookie(s) (sessionid={})", pairs.len(), if pairs.contains_key("sessionid") { "present" } else { "missing" }));
    let sess = from_cookie_pairs(&pairs).ok_or_else(|| format!("No 'sessionid' cookie found yet (saw {} cookie(s)). Try clicking 'Log in with Instagram' again or use 'Paste Cookies Manually' below.", pairs.len()))?;
    { let mut d = m.data.lock().expect("lock"); d.instagram = Some(sess); m.persist(&d); }
    let _ = win.close();
    Ok(build_status(&m))
}

#[tauri::command]
fn save_pasted_cookies(raw_cookies: String, m: State<'_, ManagedApp>) -> Result<PublicStatus, String> {
    let sess = parse_cookies_text(&raw_cookies).ok_or("Could not find an Instagram sessionid in pasted text.")?;
    { let mut d = m.data.lock().expect("lock"); d.instagram = Some(sess); m.persist(&d); }
    Ok(build_status(&m))
}

#[tauri::command]
async fn refresh_collections(app: AppHandle, m: State<'_, ManagedApp>) -> Result<PublicStatus, String> {
    let (sess, snap) = { let d = m.data.lock().expect("lock"); (d.instagram.clone().filter(|s| s.is_valid()).ok_or("Connect Instagram first.")?, d.clone()) };
    let _ = app.emit("app-log", "Fetching your Instagram Saved Collections...");
    let cols = fetch_collections(&sess, &snap).await?;
    let n = cols.len();
    let mut updated: Vec<(String, u64)> = Vec::new();
    let mut total_new: u64 = 0;
    {
        let mut d = m.data.lock().expect("lock");
        for c in cols {
            if c.id != "ALL_MEDIA_AUTO_COLLECTION" && c.synced_media_count > 0 && c.media_count > c.synced_media_count {
                let diff = c.media_count - c.synced_media_count; total_new += diff; updated.push((c.name.clone(), diff));
            }
            d.collections.insert(c.id.clone(), c);
        }
        m.persist(&d);
    }
    let _ = app.emit("app-log", format!("Loaded {n} Saved Collection(s)."));
    if total_new > 0 {
        updated.sort_by(|a, b| b.1.cmp(&a.1));
        let summary = updated.iter().take(8).map(|(nm, df)| format!("{nm} (+{df})")).collect::<Vec<_>>().join(", ");
        let _ = app.emit("app-log", format!("NEW POSTS FOUND! {total_new} new post(s) across {} collection(s): {summary}", updated.len()));
    } else { let _ = app.emit("app-log", "All synced collections are up to date — no new posts found."); }
    Ok(build_status(&m))
}

#[tauri::command]
async fn start_batch_download(app: AppHandle, opts: BatchDownloadOptions, m: State<'_, ManagedApp>) -> Result<BatchDownloadSummary, String> {
    if opts.collection_ids.is_empty() { return Err("Select at least one collection first.".into()); }
    if m.running.swap(true, Ordering::SeqCst) { return Err("Another task is already running.".into()); }
    m.cancel_flag.store(false, Ordering::SeqCst);
    let (sess, mut st) = {
        let d = m.data.lock().expect("lock");
        match d.instagram.clone().filter(|s| s.is_valid()) {
            Some(s) => (s, d.clone()),
            None => { m.running.store(false, Ordering::SeqCst); return Err("Connect Instagram first.".into()); }
        }
    };
    let (cancel, al, ap, sp) = (m.cancel_flag.clone(), app.clone(), app.clone(), m.state_path.clone());
    let res = run_safe_batch_download(&sess, &mut st, &opts, cancel, |l| { let _ = al.emit("app-log", l.to_string()); }, |u| { let _ = save_state_to(&sp, u); let _ = ap.emit("state-updated", true); }).await;
    { let mut d = m.data.lock().expect("lock"); *d = st; m.persist(&d); }
    m.running.store(false, Ordering::SeqCst);
    let _ = app.emit("state-updated", true);
    res
}

#[tauri::command] fn stop_task(m: State<'_, ManagedApp>) -> bool { m.cancel_flag.store(true, Ordering::SeqCst); true }
#[tauri::command] fn list_offline_posts(m: State<'_, ManagedApp>) -> Vec<OfflinePost> { let d = m.data.lock().expect("lock"); scan_offline_posts(std::path::Path::new(&d.archive_dir), &d) }

#[tauri::command]
fn open_archive_folder(m: State<'_, ManagedApp>) -> Result<(), String> {
    let dir = PathBuf::from(&m.data.lock().expect("lock").archive_dir);
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    #[cfg(target_os = "macos")] std::process::Command::new("open").arg(&dir).spawn().map_err(|e| e.to_string())?;
    #[cfg(target_os = "windows")] std::process::Command::new("explorer").arg(&dir).spawn().map_err(|e| e.to_string())?;
    #[cfg(all(unix, not(target_os = "macos")))] std::process::Command::new("xdg-open").arg(&dir).spawn().map_err(|e| e.to_string())?;
    Ok(())
}

#[tauri::command]
async fn verify_telegram_bot(bot_token: String, m: State<'_, ManagedApp>) -> Result<BotInfo, String> {
    let info = verify_bot(&bot_token).await?;
    { let mut d = m.data.lock().expect("lock"); d.telegram.bot_token = bot_token.trim().into(); d.telegram.bot_username = info.username.clone(); m.persist(&d); }
    Ok(info)
}

#[tauri::command]
async fn discover_telegram_group(setup_code: String, m: State<'_, ManagedApp>) -> Result<DiscoveredGroup, String> {
    let token = m.data.lock().expect("lock").telegram.bot_token.clone();
    if token.is_empty() { return Err("Verify your Telegram Bot Token first.".into()); }
    let found = discover_group(&token, &setup_code).await?;
    { let mut d = m.data.lock().expect("lock"); d.telegram.chat_id = Some(found.chat_id); d.telegram.chat_title = found.chat_title.clone(); d.telegram.owner_user_id = found.owner_user_id; m.persist(&d); }
    Ok(found)
}

#[tauri::command]
async fn start_telegram_upload(app: AppHandle, opts: TelegramUploadOptions, m: State<'_, ManagedApp>) -> Result<TelegramUploadSummary, String> {
    if m.running.swap(true, Ordering::SeqCst) { return Err("Another task is already running.".into()); }
    m.cancel_flag.store(false, Ordering::SeqCst);
    let mut st = m.data.lock().expect("lock").clone();
    let (cancel, al, ap, sp) = (m.cancel_flag.clone(), app.clone(), app.clone(), m.state_path.clone());
    let res = run_telegram_upload(&mut st, &opts, cancel, |l| { let _ = al.emit("app-log", l.to_string()); }, |u| { let _ = save_state_to(&sp, u); let _ = ap.emit("state-updated", true); }).await;
    { let mut d = m.data.lock().expect("lock"); *d = st; m.persist(&d); }
    m.running.store(false, Ordering::SeqCst);
    let _ = app.emit("state-updated", true);
    res
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .manage(ManagedApp::new())
        .invoke_handler(tauri::generate_handler![
            get_status, set_archive_dir, open_ig_login_window, capture_ig_login_cookies,
            save_pasted_cookies, refresh_collections, start_batch_download, stop_task,
            list_offline_posts, open_archive_folder, verify_telegram_bot,
            discover_telegram_group, start_telegram_upload,
        ])
        .run(tauri::generate_context!())
        .expect("error while running IG Archive Studio");
}
