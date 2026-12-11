use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq, Eq)]
pub struct InstagramSession {
    pub sessionid: String,
    #[serde(default)]
    pub csrftoken: String,
    #[serde(default)]
    pub ds_user_id: String,
    #[serde(default)]
    pub cookie_header: String,
}

impl InstagramSession {
    pub fn is_valid(&self) -> bool { !self.sessionid.trim().is_empty() }
    pub fn build_cookie_header(&self) -> String {
        if !self.cookie_header.trim().is_empty() { return self.cookie_header.clone(); }
        let mut parts = vec![format!("sessionid={}", self.sessionid.trim())];
        if !self.csrftoken.trim().is_empty() { parts.push(format!("csrftoken={}", self.csrftoken.trim())); }
        if !self.ds_user_id.trim().is_empty() { parts.push(format!("ds_user_id={}", self.ds_user_id.trim())); }
        parts.join("; ")
    }
}

pub fn from_cookie_pairs(pairs: &BTreeMap<String, String>) -> Option<InstagramSession> {
    let sessionid = pairs.get("sessionid")?.trim().to_string();
    if sessionid.is_empty() { return None; }
    let csrftoken = pairs.get("csrftoken").cloned().unwrap_or_default();
    let ds_user_id = pairs.get("ds_user_id").cloned().unwrap_or_else(|| {
        let dec = sessionid.replace("%3A", ":").replace("%3a", ":");
        let first = dec.split(':').next().unwrap_or("");
        if !first.is_empty() && first.chars().all(|c| c.is_ascii_digit()) { first.to_string() } else { String::new() }
    });
    let cookie_header = pairs.iter().map(|(k, v)| format!("{k}={v}")).collect::<Vec<_>>().join("; ");
    Some(InstagramSession { sessionid, csrftoken, ds_user_id, cookie_header })
}

pub fn parse_cookies_text(raw: &str) -> Option<InstagramSession> {
    let text = raw.trim();
    if text.is_empty() { return None; }
    if text.starts_with('[') || text.starts_with('{') {
        if let Ok(val) = serde_json::from_str::<serde_json::Value>(text) {
            let arr = val.as_array().or_else(|| val.get("cookies").and_then(|c| c.as_array()));
            if let Some(entries) = arr {
                let mut pairs = BTreeMap::new();
                for item in entries {
                    let dom = item.get("domain").and_then(|v| v.as_str()).unwrap_or("");
                    if !dom.is_empty() && !dom.contains("instagram.com") { continue; }
                    if let (Some(n), Some(v)) = (item.get("name").and_then(|x| x.as_str()), item.get("value").and_then(|x| x.as_str())) {
                        if !n.is_empty() && !v.is_empty() { pairs.insert(n.to_string(), v.trim().to_string()); }
                    }
                }
                if let Some(s) = from_cookie_pairs(&pairs) { return Some(s); }
            }
        }
    }
    let mut ns = BTreeMap::new();
    for line in text.lines() {
        let t = line.trim();
        if t.is_empty() || t.starts_with('#') { continue; }
        let cols: Vec<&str> = line.trim_end_matches(['\r', '\n']).split('\t').collect();
        if cols.len() >= 7 && cols[0].ends_with("instagram.com") && !cols[5].trim().is_empty() && !cols[6].trim().is_empty() {
            ns.insert(cols[5].trim().to_string(), cols[6].trim().to_string());
        }
    }
    if let Some(s) = from_cookie_pairs(&ns) { return Some(s); }
    let mut kv = BTreeMap::new();
    for chunk in text.split([';', '\n']) {
        let p = chunk.trim().strip_prefix("Cookie:").or_else(|| chunk.trim().strip_prefix("cookie:")).unwrap_or(chunk.trim()).trim();
        if let Some((k, v)) = p.split_once('=') {
            let (key, val) = (k.trim(), v.trim().trim_matches('"').trim_matches('\''));
            if val.is_empty() { continue; }
            if key.eq_ignore_ascii_case("IG_SESSIONID") || key == "sessionid" { kv.insert("sessionid".into(), val.into()); }
            else if matches!(key, "csrftoken" | "ds_user_id" | "mid" | "ig_did" | "rur" | "datr") { kv.insert(key.into(), val.into()); }
        }
    }
    if let Some(s) = from_cookie_pairs(&kv) { return Some(s); }
    if !text.contains('\n') && !text.chars().any(char::is_whitespace) && text.len() >= 12 {
        let mut pairs = BTreeMap::new();
        pairs.insert("sessionid".into(), text.into());
        return from_cookie_pairs(&pairs);
    }
    None
}
