#!/usr/bin/env python3
"""
Instagram scraper using Playwright (real browser automation).
Intercepts Instagram's own API responses so it's resilient to API changes.
"""
import argparse
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import browser_cookie3
import requests
from playwright.sync_api import sync_playwright, Page, Response

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    shortcode  TEXT PRIMARY KEY,
    handle     TEXT NOT NULL,
    media_type TEXT NOT NULL,
    likes      INTEGER,
    comments   INTEGER,
    timestamp  TEXT NOT NULL,
    local_path TEXT
)
"""

MEDIA_EXTENSIONS = {".jpg", ".jpeg", ".png", ".mp4", ".webp"}
SUPPORTED_BROWSERS = ("firefox", "chrome", "edge", "chromium", "brave")
SESSION_FILE = Path(".instagram_session.json")

# URL fragments that carry post data in Instagram API responses
POST_API_KEYWORDS = (
    "web_profile_info",
    "graphql/query",
    "/api/v1/feed/user",
    "api/v1/clips/user",
)

# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def parse_args():
    p = argparse.ArgumentParser(
        description="Scrape public Instagram profiles using a real browser (Playwright)."
    )
    p.add_argument("handles", nargs="*", metavar="HANDLE")
    p.add_argument("--handles-file", metavar="FILE", help="One handle per line")

    media = p.add_mutually_exclusive_group()
    media.add_argument("--image-only", action="store_true")
    media.add_argument("--video-only", action="store_true")

    p.add_argument("--count",  type=int,   default=12,  metavar="N",       help="Posts per profile (default: 12)")
    p.add_argument("--delay",  type=float, default=3.0, metavar="SECONDS", help="Seconds between profiles (default: 3)")
    p.add_argument("--output", default="output",        metavar="DIR",      help="Output directory (default: output)")
    p.add_argument("--login",  metavar="BROWSER",
                   help=f"Import session from browser cookies ({', '.join(SUPPORTED_BROWSERS)}). "
                        "Must be logged into Instagram in that browser.")
    p.add_argument("--headed", action="store_true", help="Show browser window (useful for debugging)")
    return p.parse_args()


def collect_handles(args) -> list[str]:
    handles = [h.lstrip("@") for h in args.handles]
    if args.handles_file:
        path = Path(args.handles_file)
        if not path.exists():
            sys.exit(f"ERROR: handles file not found: {path}")
        with open(path) as f:
            for line in f:
                h = line.strip().lstrip("@")
                if h and not h.startswith("#"):
                    handles.append(h)
    seen: set[str] = set()
    out: list[str] = []
    for h in handles:
        if h not in seen:
            seen.add(h)
            out.append(h)
    return out

# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #

def init_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute(DB_SCHEMA)
    conn.commit()
    return conn


def upsert(conn: sqlite3.Connection, shortcode, handle, mtype, likes, comments, timestamp, local_path):
    conn.execute(
        """
        INSERT INTO posts (shortcode, handle, media_type, likes, comments, timestamp, local_path)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(shortcode) DO UPDATE SET
            likes      = excluded.likes,
            comments   = excluded.comments,
            local_path = COALESCE(excluded.local_path, posts.local_path)
        """,
        (shortcode, handle, mtype, likes, comments, timestamp, local_path),
    )
    conn.commit()

# --------------------------------------------------------------------------- #
# Cookies
# --------------------------------------------------------------------------- #

def import_browser_cookies(browser_name: str) -> list[dict]:
    cookie_fn = getattr(browser_cookie3, browser_name.lower(), None)
    if cookie_fn is None:
        sys.exit(f"ERROR: unsupported browser '{browser_name}'. Supported: {', '.join(SUPPORTED_BROWSERS)}")
    try:
        jar = cookie_fn(domain_name=".instagram.com")
    except Exception as e:
        sys.exit(f"ERROR: could not read {browser_name} cookies: {e}")

    cookies = []
    for c in jar:
        entry: dict = {
            "name":   c.name,
            "value":  c.value,
            "domain": c.domain if c.domain.startswith(".") else f".{c.domain}",
            "path":   c.path or "/",
            "secure": bool(c.secure),
        }
        exp = getattr(c, "expires", None)
        if exp is not None:
            # browser_cookie3 returns milliseconds; Playwright expects seconds
            exp_sec = float(exp) / 1000
            if exp_sec > 0:
                entry["expires"] = exp_sec
        cookies.append(entry)
    return cookies


def make_dl_session(pw_cookies: list[dict]) -> requests.Session:
    """requests.Session pre-loaded with Instagram cookies for downloading media."""
    s = requests.Session()
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) Gecko/20100101 Firefox/127.0",
        "Referer": "https://www.instagram.com/",
    })
    for c in pw_cookies:
        s.cookies.set(c["name"], c["value"], domain=c.get("domain", ".instagram.com"))
    return s

# --------------------------------------------------------------------------- #
# Post extraction
# --------------------------------------------------------------------------- #

def _edges(data: dict, *path: str) -> list:
    node = data
    for key in path:
        if not isinstance(node, dict):
            return []
        node = node.get(key, {})
    if isinstance(node, dict):
        return [e["node"] for e in node.get("edges", []) if "node" in e]
    return []


def extract_posts_from_response(data: dict) -> list[dict]:
    """Try every known Instagram response shape. Returns raw post nodes."""
    results = []

    # Shape 1 — web_profile_info (edge_owner_to_timeline_media)
    results += _edges(data, "data", "user", "edge_owner_to_timeline_media")

    # Shape 2 — logged-in feed (xdt_api__v1__feed__user_timeline_graphql_connection)
    results += _edges(data, "data", "xdt_api__v1__feed__user_timeline_graphql_connection")

    # Shape 3 — /api/v1/feed/user  (items list)
    items = data.get("items")
    if isinstance(items, list):
        results += items

    # Shape 4 — clips / reels
    results += _edges(data, "data", "xdt_api__v1__clips__user__connection_v2")

    return results


def _first_image_url(node: dict) -> str:
    candidates = node.get("image_versions2", {}).get("candidates", [])
    return candidates[0].get("url", "") if candidates else ""


def _first_video_url(node: dict) -> str:
    versions = node.get("video_versions", [])
    return versions[0].get("url", "") if versions else ""


def _first_carousel_child(node: dict) -> dict:
    children = node.get("carousel_media") or []
    if children:
        return children[0]
    edges = node.get("edge_sidecar_to_children", {}).get("edges", [])
    return edges[0].get("node", {}) if edges else {}


def normalize_post(node: dict) -> dict | None:
    """Map any raw post node to a standard dict. Returns None if unusable."""
    try:
        shortcode = node.get("shortcode") or node.get("code")
        if not shortcode:
            return None

        # Media type
        typename = node.get("__typename", "")
        mt_map = {"GraphImage": "image", "GraphVideo": "video", "GraphSidecar": "sidecar"}
        mtype = mt_map.get(typename)
        if mtype is None:
            mt_int = node.get("media_type")
            mtype = {1: "image", 2: "video", 8: "sidecar"}.get(mt_int)
        if mtype is None:
            mtype = "video" if node.get("is_video") else "image"

        # Likes
        likes = (
            node.get("like_count")
            or node.get("edge_liked_by", {}).get("count")
            or node.get("edge_media_preview_like", {}).get("count")
            or 0
        )

        # Comments
        comments = (
            node.get("comment_count")
            or node.get("edge_media_to_comment", {}).get("count")
            or 0
        )

        # Timestamp
        ts_raw = node.get("taken_at_timestamp") or node.get("taken_at")
        ts = datetime.fromtimestamp(int(ts_raw), tz=timezone.utc).isoformat() if ts_raw else ""

        # Media URLs — Instagram uses several different field names depending on endpoint
        display_url = (
            node.get("display_url")
            or node.get("display_uri")
            or node.get("thumbnail_url")
            or _first_image_url(node)
            or ""
        )
        video_url = (
            node.get("video_url")
            or _first_video_url(node)
            or ""
        )

        # For carousels, fall back to first child
        if mtype == "sidecar" and not display_url:
            child = _first_carousel_child(node)
            display_url = child.get("display_url") or child.get("display_uri") or _first_image_url(child) or ""
            video_url   = child.get("video_url") or _first_video_url(child) or ""

        return {
            "shortcode":   shortcode,
            "media_type":  mtype,
            "likes":       int(likes),
            "comments":    int(comments),
            "timestamp":   ts,
            "display_url": display_url,
            "video_url":   video_url,
        }
    except Exception:
        return None


def passes_filter(post: dict, args) -> bool:
    mtype = post["media_type"]
    if mtype == "sidecar":
        return True
    if args.image_only:
        return mtype == "image"
    if args.video_only:
        return mtype == "video"
    return True

# --------------------------------------------------------------------------- #
# Media download
# --------------------------------------------------------------------------- #

def find_media(profile_dir: Path, shortcode: str) -> Path | None:
    matches = [f for f in profile_dir.glob(f"{shortcode}*") if f.suffix in MEDIA_EXTENSIONS]
    return matches[0] if matches else None


def download_media(url: str, dest: Path, session: requests.Session) -> bool:
    try:
        r = session.get(url, timeout=60, stream=True)
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(65536):
                f.write(chunk)
        return True
    except Exception as e:
        print(f"    WARNING: download failed: {e}", file=sys.stderr)
        return False

# --------------------------------------------------------------------------- #
# Profile scraping
# --------------------------------------------------------------------------- #

def scrape_profile(
    page: Page,
    handle: str,
    args,
    conn: sqlite3.Connection,
    output_dir: Path,
    dl_session: requests.Session,
):
    print(f"\n[{handle}] Navigating to profile...")

    collected: list[dict] = []
    seen: set[str] = set()

    def on_response(response: Response):
        if response.status != 200:
            return
        if not any(kw in response.url for kw in POST_API_KEYWORDS):
            return
        try:
            data = response.json()
            for node in extract_posts_from_response(data):
                post = normalize_post(node)
                if post and post["shortcode"] not in seen:
                    seen.add(post["shortcode"])
                    collected.append(post)
        except Exception:
            pass

    page.on("response", on_response)
    try:
        resp = page.goto(
            f"https://www.instagram.com/{handle}/",
            wait_until="domcontentloaded",
            timeout=30_000,
        )
    except Exception as e:
        page.remove_listener("response", on_response)
        print(f"WARNING [{handle}]: navigation failed: {e} — skipping.", file=sys.stderr)
        return

    # Wait for initial API calls to settle
    page.wait_for_timeout(4_000)

    # Check for 404 / private account before scrolling
    title = page.title()
    if "Page Not Found" in title or page.url.rstrip("/") == "https://www.instagram.com":
        page.remove_listener("response", on_response)
        print(f"WARNING [{handle}]: profile not found — skipping.", file=sys.stderr)
        return
    if page.locator("text=This Account is Private").count() > 0:
        page.remove_listener("response", on_response)
        print(f"WARNING [{handle}]: profile is private — skipping.", file=sys.stderr)
        return

    # Scroll to trigger pagination until we have enough posts
    scroll_attempts = 0
    max_scrolls = max(1, (args.count // 12) + 2)
    while len(collected) < args.count and scroll_attempts < max_scrolls:
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(2_500)
        scroll_attempts += 1

    page.remove_listener("response", on_response)

    if not collected:
        print(
            f"WARNING [{handle}]: no posts captured — profile may be empty "
            f"or Instagram changed their API format. Try --headed to debug.",
            file=sys.stderr,
        )
        return

    profile_dir = output_dir / handle
    profile_dir.mkdir(parents=True, exist_ok=True)

    fetched = 0
    for post in collected[: args.count]:
        if not passes_filter(post, args):
            continue

        sc    = post["shortcode"]
        mtype = post["media_type"]

        existing = find_media(profile_dir, sc)
        if existing:
            local_path = str(existing.relative_to(output_dir))
            print(f"  {sc} ({mtype}, {post['likes']} likes, {post['comments']} comments) — already downloaded")
        else:
            print(f"  {sc} ({mtype}, {post['likes']} likes, {post['comments']} comments) — downloading...")
            local_path = None

            if mtype == "video" and post["video_url"]:
                url, ext = post["video_url"], ".mp4"
            elif post["display_url"]:
                url, ext = post["display_url"], ".jpg"
            else:
                url = ext = None

            if url:
                dest = profile_dir / f"{sc}{ext}"
                if download_media(url, dest, dl_session):
                    local_path = str(dest.relative_to(output_dir))

        upsert(conn, sc, handle, mtype, post["likes"], post["comments"], post["timestamp"], local_path)
        fetched += 1

        if fetched < args.count and args.delay > 0:
            time.sleep(args.delay)

    print(f"[{handle}] Done — {fetched} posts processed.")

# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main():
    args = parse_args()
    handles = collect_handles(args)

    if not handles:
        sys.exit("ERROR: no handles provided. Pass handles as arguments or use --handles-file.")

    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)
    conn = init_db(output_dir / "data.db")

    pw_cookies: list[dict] = []
    if args.login:
        print(f"Importing Instagram cookies from {args.login}...")
        pw_cookies = import_browser_cookies(args.login)
        if not pw_cookies:
            sys.exit(f"ERROR: no Instagram cookies found in {args.login}. Make sure you are logged in.")
        print(f"  {len(pw_cookies)} cookies imported.")

    dl_session = make_dl_session(pw_cookies)

    with sync_playwright() as p:
        browser = p.firefox.launch(headless=not args.headed)

        # Reuse a saved session when available (skips cookie re-import overhead)
        if SESSION_FILE.exists() and not pw_cookies:
            context = browser.new_context(storage_state=str(SESSION_FILE))
            print(f"Loaded saved browser session from {SESSION_FILE}.")
        else:
            context = browser.new_context(
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:127.0) Gecko/20100101 Firefox/127.0",
            )
            if pw_cookies:
                context.add_cookies(pw_cookies)

        page = context.new_page()

        # Quick visit to instagram.com to verify login state before scraping
        print("Connecting to Instagram...")
        page.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=30_000)
        page.wait_for_timeout(2_000)

        if pw_cookies:
            # Check we're actually logged in
            logged_in = page.locator('svg[aria-label="Home"]').count() > 0 or \
                        page.locator('a[href="/direct/inbox/"]').count() > 0
            if not logged_in:
                print(
                    "WARNING: could not confirm login. Cookies may be expired — "
                    "try logging into Instagram in your browser and re-running.",
                    file=sys.stderr,
                )

        # Persist session so subsequent runs skip the cookie import
        context.storage_state(path=str(SESSION_FILE))

        for handle in handles:
            scrape_profile(page, handle, args, conn, output_dir, dl_session)

        browser.close()

    conn.close()
    print(f"\nDone. Database: {output_dir / 'data.db'}")


if __name__ == "__main__":
    main()
