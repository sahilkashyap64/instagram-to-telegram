use crate::cookies::InstagramSession;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct TelegramSettings {
    #[serde(default)] pub bot_token: String,
    #[serde(default)] pub bot_username: String,
    #[serde(default)] pub chat_id: Option<i64>,
    #[serde(default)] pub chat_title: String,
    #[serde(default)] pub owner_user_id: Option<i64>,
    #[serde(default)] pub topic_map: BTreeMap<String, i64>,
    #[serde(default)] pub uploaded_keys: BTreeSet<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CollectionRecord {
    pub id: String,
    pub name: String,
    pub slug: String,
    #[serde(default)] pub collection_type: String,
    #[serde(default)] pub media_count: u64,
    #[serde(default)] pub synced_media_count: u64,
    #[serde(default)] pub done: bool,
    #[serde(default)] pub cursor: String,
    #[serde(default)] pub downloaded_ids: BTreeSet<String>,
    #[serde(default)] pub last_synced_at: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AppStateData {
    pub archive_dir: String,
    #[serde(default)] pub instagram: Option<InstagramSession>,
    #[serde(default)] pub telegram: TelegramSettings,
    #[serde(default)] pub collections: BTreeMap<String, CollectionRecord>,
}

impl Default for AppStateData {
    fn default() -> Self {
        let dir = dirs::home_dir().unwrap_or_else(|| PathBuf::from(".")).join("Downloads").join("IG-Archive");
        Self { archive_dir: dir.to_string_lossy().to_string(), instagram: None, telegram: TelegramSettings::default(), collections: BTreeMap::new() }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OfflineMediaFile { pub path: String, pub filename: String, pub media_type: String, pub size_bytes: u64 }

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OfflinePost {
    pub id: String, pub code: String, pub collection_id: String, pub collection_name: String,
    pub collection_slug: String, pub username: String, pub caption: String, pub taken_at: String,
    pub source_url: String, pub media: Vec<OfflineMediaFile>,
}

pub fn settings_file_path() -> PathBuf {
    dirs::config_dir().unwrap_or_else(|| dirs::home_dir().unwrap_or_else(|| PathBuf::from("."))).join("ig-archive-studio").join("state.json")
}

pub fn load_state_from(path: &Path) -> AppStateData {
    fs::read_to_string(path).ok().and_then(|r| serde_json::from_str(&r).ok()).unwrap_or_default()
}

pub fn save_state_to(path: &Path, state: &AppStateData) -> Result<(), String> {
    if let Some(p) = path.parent() { fs::create_dir_all(p).map_err(|e| e.to_string())?; }
    let tmp = path.with_extension("json.tmp");
    fs::write(&tmp, serde_json::to_string_pretty(state).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
    #[cfg(unix)] { use std::os::unix::fs::PermissionsExt; let _ = fs::set_permissions(&tmp, fs::Permissions::from_mode(0o600)); }
    fs::rename(&tmp, path).map_err(|e| e.to_string())
}

pub fn slugify(name: &str, fallback: &str) -> String {
    let mut out = String::new();
    let mut prev_dash = false;
    for ch in name.trim().to_lowercase().chars() {
        if ch.is_ascii_alphanumeric() { out.push(ch); prev_dash = false; }
        else if !prev_dash && !out.is_empty() { out.push('-'); prev_dash = true; }
    }
    let t = out.trim_matches('-').to_string();
    if t.is_empty() { fallback.to_string() } else { t }
}

pub fn scan_offline_posts(archive_dir: &Path, state: &AppStateData) -> Vec<OfflinePost> {
    let mut posts = Vec::new();
    let Ok(entries) = fs::read_dir(archive_dir) else { return posts; };
    let slug_to_col: BTreeMap<String, (&str, &str)> = state.collections.values().map(|c| (c.slug.clone(), (c.id.as_str(), c.name.as_str()))).collect();
    for entry in entries.flatten() {
        let dir = entry.path();
        if !dir.is_dir() { continue; }
        let slug = entry.file_name().to_string_lossy().to_string();
        if slug.starts_with('.') { continue; }
        let (col_id, col_name) = slug_to_col.get(&slug).copied().unwrap_or((slug.as_str(), slug.as_str()));
        let Ok(files) = fs::read_dir(&dir) else { continue; };
        let mut json_files = Vec::new();
        let mut sibling_media: BTreeMap<String, Vec<PathBuf>> = BTreeMap::new();
        for f in files.flatten() {
            let fp = f.path();
            if !fp.is_file() { continue; }
            let ext = fp.extension().and_then(|e| e.to_str()).unwrap_or("").to_ascii_lowercase();
            if ext == "json" { json_files.push(fp); }
            else if matches!(ext.as_str(), "mp4" | "mov" | "m4v" | "jpg" | "jpeg" | "png" | "webp") {
                if let Some(stem) = fp.file_stem().and_then(|x| x.to_str()) {
                    sibling_media.entry(stem.split('_').next().unwrap_or(stem).to_string()).or_default().push(fp);
                }
            }
        }
        for paths in sibling_media.values_mut() { paths.sort(); }
        for fp in json_files {
            let stem = fp.file_stem().and_then(|x| x.to_str()).unwrap_or("").to_string();
            let Ok(raw) = fs::read_to_string(&fp) else { continue; };
            let Ok(v) = serde_json::from_str::<serde_json::Value>(&raw) else { continue; };
            let id = v.get("id").or_else(|| v.get("item_id")).or_else(|| v.get("pk"))
                .and_then(|x| x.as_str().map(String::from).or_else(|| x.as_u64().map(|n| n.to_string())))
                .filter(|x| !x.is_empty()).unwrap_or_else(|| stem.clone());
            if id.is_empty() { continue; }
            let mut media = Vec::new();
            if let Some(arr) = v.get("media_files").and_then(|x| x.as_array()) {
                for m in arr {
                    let filename = m.get("filename").and_then(|x| x.as_str()).unwrap_or("");
                    let media_type = m.get("media_type").and_then(|x| x.as_str()).unwrap_or("photo");
                    let full = dir.join(filename);
                    if full.is_file() { media.push(OfflineMediaFile { path: full.to_string_lossy().to_string(), filename: filename.into(), media_type: media_type.into(), size_bytes: fs::metadata(&full).map(|md| md.len()).unwrap_or(0) }); }
                }
            } else if let Some(paths) = sibling_media.get(&stem).or_else(|| sibling_media.get(&id)) {
                for full in paths {
                    let filename = full.file_name().and_then(|n| n.to_str()).unwrap_or("").to_string();
                    let ext = full.extension().and_then(|e| e.to_str()).unwrap_or("").to_ascii_lowercase();
                    let media_type = if matches!(ext.as_str(), "mp4" | "mov" | "m4v") { "video" } else { "photo" };
                    media.push(OfflineMediaFile { path: full.to_string_lossy().to_string(), filename, media_type: media_type.into(), size_bytes: fs::metadata(full).map(|md| md.len()).unwrap_or(0) });
                }
            }
            if !media.is_empty() {
                let username = v.get("username").or_else(|| v.get("author_username")).and_then(|x| x.as_str())
                    .or_else(|| v.get("user").and_then(|u| u.get("username")).and_then(|x| x.as_str())).unwrap_or("");
                let caption = v.get("caption").and_then(|x| x.as_str())
                    .or_else(|| v.get("caption_text").and_then(|x| x.as_str()))
                    .or_else(|| v.get("caption").and_then(|c| c.get("text")).and_then(|x| x.as_str())).unwrap_or("");
                posts.push(OfflinePost {
                    id, code: v.get("code").or_else(|| v.get("shortcode")).and_then(|x| x.as_str()).unwrap_or("").into(),
                    collection_id: col_id.into(), collection_name: col_name.into(), collection_slug: slug.clone(),
                    username: username.into(), caption: caption.into(),
                    taken_at: v.get("taken_at").and_then(|x| x.as_str()).unwrap_or("").into(),
                    source_url: v.get("source_url").or_else(|| v.get("url")).and_then(|x| x.as_str()).unwrap_or("").into(), media,
                });
            }
        }
    }
    posts.sort_by(|a, b| b.taken_at.cmp(&a.taken_at));
    posts
}
