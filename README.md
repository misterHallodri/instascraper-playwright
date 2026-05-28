# Instagram Scraper

Scrapes public Instagram profiles and saves post metadata (likes, comments, media type, timestamp) to a SQLite database, with optional media download (images and videos).

Built on **Playwright** (real browser automation) rather than Instagram's private API, so it is resilient to the GraphQL endpoint changes that break most other scrapers.

---

## Why Playwright?

Most Instagram scrapers (including the popular `instaloader` library) send raw HTTP requests to Instagram's internal GraphQL API. Instagram frequently rotates the internal query IDs (`doc_id`) these requests depend on, breaking scrapers overnight. Playwright controls a real Firefox browser, so Instagram sees a genuine browser visit — the same approach that survives API changes.

---

## Requirements

- Python 3.10+
- Firefox installed on your machine and **logged into Instagram**

Install dependencies:

```bash
pip install playwright browser-cookie3 requests
python -m playwright install firefox
```

---

## Setup

No credentials are stored in the script. Authentication works by importing your existing Firefox (or Chrome/Edge) session cookie — the same session you already use to browse Instagram.

The first time you run with `--login`, the session is saved to `.instagram_session.json`. Subsequent runs reuse it automatically without needing `--login` again.

---

## Usage

```bash
# Scrape a single profile (first run — imports session from Firefox)
python scraper_pw.py mergemansion --login firefox

# Subsequent runs reuse the saved session
python scraper_pw.py mergemansion

# Multiple profiles at once
python scraper_pw.py mergemansion traveltowngame candycrushsaga

# Read handles from a file (one per line, # lines are comments)
python scraper_pw.py --handles-file handles.txt --login firefox

# Mix: file + extra handles on the command line
python scraper_pw.py --handles-file handles.txt natgeo --login firefox
```

### Options

| Flag | Default | Description |
|---|---|---|
| `--login BROWSER` | — | Import session from browser (`firefox`, `chrome`, `edge`, `chromium`, `brave`) |
| `--count N` | `12` | Number of recent posts to fetch per profile |
| `--delay SECONDS` | `3` | Pause between profiles (reduces rate-limit risk on large batches) |
| `--output DIR` | `output` | Directory for the database and downloaded media |
| `--image-only` | — | Only process image posts (skip videos) |
| `--video-only` | — | Only process video posts (skip images) |
| `--headed` | — | Show the browser window (useful for debugging) |

### handles.txt format

```
# Game accounts
mergemansion
traveltowngame
candycrushsaga

# Other
natgeo
```

---

## Output

```
output/
  data.db              SQLite database
  mergemansion/
    DYcbUlsOeIQ.mp4
    DYhY5B4ubi3.jpg
    ...
  traveltowngame/
    ...
```

### Database schema

Table: `posts`

| Column | Type | Notes |
|---|---|---|
| `shortcode` | TEXT (PK) | Instagram's stable unique post ID |
| `handle` | TEXT | Instagram username |
| `media_type` | TEXT | `image`, `video`, or `sidecar` (carousel) |
| `likes` | INTEGER | Like count at time of scrape |
| `comments` | INTEGER | Comment count at time of scrape |
| `timestamp` | TEXT | UTC ISO 8601 post date |
| `local_path` | TEXT | Path to downloaded file, relative to `--output` |

Re-running the scraper updates `likes` and `comments` in place (upsert by shortcode). Media files already on disk are never re-downloaded.

### Query examples

```bash
# Open the database
sqlite3 output/data.db

# Most liked posts
SELECT handle, shortcode, likes, comments, timestamp
FROM posts ORDER BY likes DESC LIMIT 20;

# Posts per profile
SELECT handle, COUNT(*) as posts, SUM(likes) as total_likes
FROM posts GROUP BY handle;

# Videos only
SELECT * FROM posts WHERE media_type = 'video';
```

---

## Rate limiting

Without login, Instagram blocks most requests immediately. With a valid browser session:

- The default `--delay 3` (3 seconds between profiles) is safe for small batches.
- For large batches (50+ profiles), increase delay: `--delay 10`
- Instagram rate limits reset after roughly an hour.
- If your session expires (usually after a few weeks), re-run with `--login firefox` to refresh it.

---

## Limitations

- **Public profiles only.** Private profiles are skipped with a warning.
- **Share counts are not available.** Instagram has never exposed share counts publicly.
- **Sidecar (carousel) posts** download the first image/video only.
- **Reels** are included in the default feed and downloaded as `.mp4`.
