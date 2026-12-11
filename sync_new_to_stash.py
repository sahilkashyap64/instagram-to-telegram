#!/usr/bin/env python3
"""Scan /Users/kashyap/Downloads/insta-boards/data/raw in Stash and assign ONLY newly added
Instagram videos & photos to Instagram -> <Collection Name> with dates, URLs, and captions.
Leaves all existing Stash items (Instagram, OnlyFans, Official Me) untouched.
"""
import json, re, sys, time, urllib.error, urllib.request
from pathlib import Path

STASH_URL = "http://localhost:9999/graphql"
RAW_DIR = Path.home() / "Downloads/insta-boards/data/raw"
STATE_PATH = Path.home() / "Library/Application Support/ig-archive-studio/state.json"
BOARDS_PATH = Path.home() / "Downloads/insta-boards/boards.jsonl"


def gql(query, variables=None):
    data = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(STASH_URL, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            res = json.loads(r.read().decode())
    except urllib.error.URLError:
        print("Could not connect to Stash at http://localhost:9999 — open Stash.app first and re-run.")
        sys.exit(1)
    if res.get("errors"):
        raise RuntimeError(res["errors"])
    return res["data"]


def slug_to_name_map():
    mapping = {}
    if BOARDS_PATH.is_file():
        for line in BOARDS_PATH.read_text().splitlines():
            if not line.strip():
                continue
            try:
                b = json.loads(line)
                nm = b["name"].strip()
                slug = re.sub(r"[^a-z0-9]+", "-", nm.lower()).strip("-")
                mapping[slug] = nm
            except Exception:
                pass
    if STATE_PATH.is_file():
        st = json.loads(STATE_PATH.read_text())
        for c in st.get("collections", {}).values():
            mapping[c["slug"]] = c["name"].strip()
    return mapping


def wait_for_jobs():
    for _ in range(300):
        jobs = gql("{ jobQueue { id status } }")["jobQueue"] or []
        if not any(j["status"] in ("READY", "RUNNING") for j in jobs):
            return
        time.sleep(1.5)


def ensure_instagram_parents():
    studios = gql("{ allStudios { id name parent_studio { id } } }")["allStudios"]
    tags = gql("{ allTags { id name parents { id } } }")["allTags"]
    ig_studio = next((s["id"] for s in studios if s["name"] == "Instagram" and not s.get("parent_studio")), None)
    if not ig_studio:
        ig_studio = gql('mutation($i:StudioCreateInput!){studioCreate(input:$i){id}}', {"i": {"name": "Instagram"}})["studioCreate"]["id"]
    ig_tag = next((t["id"] for t in tags if t["name"] == "Instagram" and not t.get("parents")), None)
    if not ig_tag:
        ig_tag = gql('mutation($i:TagCreateInput!){tagCreate(input:$i){id}}', {"i": {"name": "Instagram"}})["tagCreate"]["id"]
    sub_studios = {s["name"]: s["id"] for s in studios if (s.get("parent_studio") or {}).get("id") == ig_studio}
    sub_tags = {t["name"]: t["id"] for t in tags if any(p["id"] == ig_tag for p in (t.get("parents") or []))}
    return ig_studio, ig_tag, sub_studios, sub_tags


def read_post_meta(folder: Path, filename: str):
    m = re.match(r"^(\d+)(?:_|\.)", filename)
    if not m:
        return None, None, None
    jp = folder / f"{m.group(1)}.json"
    if not jp.is_file():
        return None, None, None
    try:
        v = json.loads(jp.read_text())
    except Exception:
        return None, None, None
    taken = (v.get("taken_at") or "")[:10]
    date_str = taken if re.match(r"^\d{4}-\d{2}-\d{2}$", taken) else None
    url = v.get("source_url") or v.get("url") or None
    cap = v.get("caption")
    if isinstance(cap, dict):
        cap = cap.get("text")
    cap = cap or v.get("caption_text") or ""
    user = v.get("username") or (v.get("user") or {}).get("username") or ""
    details = f"@{user}\n\n{cap}".strip() if user and cap else (cap or None)
    return date_str, url, details


def main():
    print(f"1. Scanning {RAW_DIR} in Stash...")
    gql(
        "mutation($i:ScanMetadataInput!){metadataScan(input:$i)}",
        {"i": {"paths": [str(RAW_DIR)], "scanGenerateCovers": True, "scanGeneratePreviews": True, "scanGenerateImagePreviews": True}},
    )
    wait_for_jobs()
    print("   Scan complete!")

    names = slug_to_name_map()
    ig_studio, ig_tag, sub_studios, sub_tags = ensure_instagram_parents()
    raw_prefix = str(RAW_DIR).rstrip("/") + "/"

    def get_or_create_col(slug: str):
        display = names.get(slug, slug)
        sid = sub_studios.get(display)
        if not sid:
            sid = gql('mutation($i:StudioCreateInput!){studioCreate(input:$i){id}}', {"i": {"name": display, "parent_id": ig_studio}})["studioCreate"]["id"]
            sub_studios[display] = sid
        tid = sub_tags.get(display)
        if not tid:
            tid = gql('mutation($i:TagCreateInput!){tagCreate(input:$i){id}}', {"i": {"name": display, "parent_ids": [ig_tag]}})["tagCreate"]["id"]
            sub_tags[display] = tid
        return sid, tid

    scenes = gql('{ findScenes(filter:{per_page:-1}, scene_filter:{path:{value:"' + raw_prefix + '",modifier:INCLUDES}, studios:{value:[],modifier:IS_NULL}}){ scenes { id files { path } tags { id } } } }')["findScenes"]["scenes"]
    images = gql('{ findImages(filter:{per_page:-1}, image_filter:{path:{value:"' + raw_prefix + '",modifier:INCLUDES}, studios:{value:[],modifier:IS_NULL}}){ images { id visual_files { ... on ImageFile { path } } tags { id } } } }')["findImages"]["images"]

    for sc in scenes:
        paths = [Path(f["path"]) for f in sc["files"] if f["path"].startswith(raw_prefix)]
        if not paths:
            continue
        col_pairs = [get_or_create_col(p.parent.name) for p in paths]
        tag_ids = sorted({t["id"] for t in sc.get("tags") or []} | {tid for _, tid in col_pairs})
        date_str, url, details = read_post_meta(paths[0].parent, paths[0].name)
        inp = {"id": sc["id"], "studio_id": col_pairs[0][0], "tag_ids": tag_ids}
        if date_str: inp["date"] = date_str
        if url: inp["urls"] = [url]
        if details: inp["details"] = details
        gql("mutation($i:SceneUpdateInput!){sceneUpdate(input:$i){id}}", {"i": inp})

    for im in images:
        paths = [Path(f["path"]) for f in (im.get("visual_files") or []) if f.get("path", "").startswith(raw_prefix)]
        if not paths:
            continue
        col_pairs = [get_or_create_col(p.parent.name) for p in paths]
        tag_ids = sorted({t["id"] for t in im.get("tags") or []} | {tid for _, tid in col_pairs})
        date_str, url, details = read_post_meta(paths[0].parent, paths[0].name)
        inp = {"id": im["id"], "studio_id": col_pairs[0][0], "tag_ids": tag_ids}
        if date_str: inp["date"] = date_str
        if url: inp["urls"] = [url]
        if details: inp["details"] = details
        gql("mutation($i:ImageUpdateInput!){imageUpdate(input:$i){id}}", {"i": inp})

    print(f"2. Stash synced! Added {len(scenes)} new video(s) and {len(images)} new photo(s) under Instagram.")


if __name__ == "__main__":
    main()
