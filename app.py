#!/usr/bin/env python3
import io
import re
import csv
import time
import zipfile
import posixpath
import urllib.parse as up
import secrets
from collections import deque, defaultdict
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

import requests
from bs4 import BeautifulSoup
from flask import Flask, request, send_file, render_template, jsonify
from urllib import robotparser

app = Flask(__name__)

USER_AGENT = "SiteTreeCrawler/1.0 (+Render)"

SKIP_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico",
    ".pdf", ".zip", ".rar", ".7z",
    ".mp4", ".mov", ".avi", ".mkv", ".mp3", ".wav",
    ".css", ".js", ".map",
    ".woff", ".woff2", ".ttf", ".eot"
}

# In-memory download store (good for single-instance / local dev).
# NOTE: On Render free tier (single instance) this is fine. For multiple instances, you'd use Redis/S3.
DOWNLOADS: Dict[str, Dict[str, object]] = {}
DOWNLOAD_TTL_SECONDS = 20 * 60  # 20 minutes


@dataclass
class CrawlStats:
    pages_crawled: int
    urls_found: int


def _safe_int(val: str, default: int) -> int:
    try:
        return int(val)
    except Exception:
        return default


def normalize_url(
    url: str,
    base: str,
    strip_query: bool = True,
    keep_trailing_slash: bool = False,
    force_scheme: Optional[str] = None,
) -> Optional[str]:
    if not url:
        return None

    url = url.strip()
    lower = url.lower()

    if lower.startswith(("mailto:", "tel:", "javascript:", "data:")):
        return None

    abs_url = up.urljoin(base, url)
    parsed = up.urlparse(abs_url)

    if parsed.scheme not in ("http", "https"):
        return None
    if not parsed.netloc:
        return None

    # Remove fragment
    parsed = parsed._replace(fragment="")

    # ✅ FORCE SCHEME to match start URL (fix duplicates http/https)
    if force_scheme:
        parsed = parsed._replace(scheme=force_scheme)
    else:
        base_scheme = up.urlparse(base).scheme
        if base_scheme in ("http", "https"):
            parsed = parsed._replace(scheme=base_scheme)

    # Optionally remove query params
    if strip_query:
        parsed = parsed._replace(query="")

    # Normalize path
    path = parsed.path or "/"
    path = re.sub(r"/{2,}", "/", path)

    if not keep_trailing_slash and path != "/":
        path = path.rstrip("/")

    parsed = parsed._replace(path=path)
    return up.urlunparse(parsed)


def is_same_site(url: str, root_netloc: str) -> bool:
    try:
        return up.urlparse(url).netloc.lower() == root_netloc.lower()
    except Exception:
        return False


def looks_like_file(url: str) -> bool:
    path = up.urlparse(url).path.lower()
    _, ext = posixpath.splitext(path)
    return ext in SKIP_EXTENSIONS


def get_page_title(html_text: str) -> str:
    try:
        soup = BeautifulSoup(html_text, "html.parser")
        t = soup.find("title")
        if t and t.get_text(strip=True):
            return re.sub(r"\s+", " ", t.get_text(strip=True))[:140]
    except Exception:
        pass
    return ""


def extract_links(html_text: str) -> List[str]:
    soup = BeautifulSoup(html_text, "html.parser")
    return [a["href"] for a in soup.find_all("a", href=True)]


def build_robot_parser(start_url: str, session: requests.Session) -> Optional[robotparser.RobotFileParser]:
    try:
        parsed = up.urlparse(start_url)
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"

        rp = robotparser.RobotFileParser()
        rp.set_url(robots_url)

        r = session.get(robots_url, timeout=10, headers={"User-Agent": USER_AGENT})
        if r.status_code >= 400:
            return None

        rp.parse(r.text.splitlines())
        return rp
    except Exception:
        return None


def crawl_site(
    start_url: str,
    max_pages: int = 800,
    timeout: int = 12,
    delay: float = 0.0,
    respect_robots: bool = True,
    strip_query: bool = True,
    keep_trailing_slash: bool = False,
) -> Tuple[Dict[str, str], Set[str], int]:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    start_parsed = up.urlparse(start_url)
    if start_parsed.scheme not in ("http", "https") or not start_parsed.netloc:
        raise ValueError("Invalid start URL (must include http:// or https://).")
    force_scheme = start_parsed.scheme

    start_norm = normalize_url(
        start_url,
        start_url,
        strip_query=strip_query,
        keep_trailing_slash=keep_trailing_slash,
        force_scheme=force_scheme,
    )
    if not start_norm:
        raise ValueError("Invalid start URL.")

    root_netloc = up.urlparse(start_norm).netloc
    rp = build_robot_parser(start_norm, session) if respect_robots else None

    q = deque([start_norm])
    seen: Set[str] = {start_norm}
    titles_by_url: Dict[str, str] = {}
    pages_crawled = 0

    while q and pages_crawled < max_pages:
        url = q.popleft()

        if rp is not None:
            try:
                if not rp.can_fetch(USER_AGENT, url):
                    continue
            except Exception:
                pass

        if looks_like_file(url):
            continue

        try:
            r = session.get(url, timeout=timeout, allow_redirects=True)
            ctype = (r.headers.get("Content-Type") or "").lower()

            if r.status_code >= 400:
                continue
            if "text/html" not in ctype and "application/xhtml+xml" not in ctype:
                continue

            html_text = r.text
            titles_by_url[url] = get_page_title(html_text)
            pages_crawled += 1

            for raw in extract_links(html_text):
                norm = normalize_url(
                    raw,
                    url,
                    strip_query=strip_query,
                    keep_trailing_slash=keep_trailing_slash,
                    force_scheme=force_scheme,
                )
                if not norm:
                    continue
                if not is_same_site(norm, root_netloc):
                    continue
                if looks_like_file(norm):
                    continue
                if norm not in seen:
                    seen.add(norm)
                    q.append(norm)

            if delay and delay > 0:
                time.sleep(delay)

        except requests.RequestException:
            continue

    return titles_by_url, seen, pages_crawled


def url_path(url: str) -> str:
    p = up.urlparse(url).path or "/"
    return p if p else "/"


def parent_path(path: str) -> str:
    if path == "/" or not path:
        return ""
    parent = posixpath.dirname(path.rstrip("/"))
    return parent if parent != "/" else "/"


def depth_from_path(path: str) -> int:
    if path == "/" or not path:
        return 0
    return len([seg for seg in path.split("/") if seg])


def make_tree_rows(titles_by_url: Dict[str, str], urls: Set[str], root_url: str) -> List[Dict[str, str]]:
    root_netloc = up.urlparse(root_url).netloc

    items = []
    for u in urls:
        if up.urlparse(u).netloc != root_netloc:
            continue
        p = url_path(u)
        items.append((p, u))

    items.sort(key=lambda x: (depth_from_path(x[0]), x[0]))

    rows = []
    for p, u in items:
        rows.append({
            "Depth": str(depth_from_path(p)),
            "Path": p,
            "URL": u,
            "Parent": parent_path(p),
            "Title": titles_by_url.get(u, "")
        })
    return rows


def _md_walk(node: Dict[str, str],
             children: Dict[str, List[Dict[str, str]]],
             out_lines: List[str],
             indent: int):
    def label_for(r: Dict[str, str]) -> str:
        path = r["Path"]
        url = r["URL"]
        title = r.get("Title") or ""
        name = path if path != "/" else "/"
        return f"- [{name}]({url})" + (f" — {title}" if title else "")

    out_lines.append(("  " * indent) + label_for(node))
    for ch in children.get(node["Path"], []):
        _md_walk(ch, children, out_lines, indent + 1)


def make_markdown_tree(rows: List[Dict[str, str]]) -> str:
    children: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    node_by_path: Dict[str, Dict[str, str]] = {r["Path"]: r for r in rows}

    for r in rows:
        parent = r["Parent"] or ""
        children[parent].append(r)

    for k in children:
        children[k].sort(key=lambda r: (depth_from_path(r["Path"]), r["Path"]))

    lines: List[str] = []

    if "/" in node_by_path:
        root = node_by_path["/"]
        root_title = root.get("Title") or ""
        lines.append(f"- [/]({root['URL']})" + (f" — {root_title}" if root_title else ""))
        for r in children.get("/", []):
            _md_walk(r, children, lines, indent=1)
    else:
        for r in children.get("", []):
            _md_walk(r, children, lines, indent=0)

    return "\n".join(lines) + "\n"


def rows_to_csv_bytes(rows: List[Dict[str, str]]) -> bytes:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=["Depth", "Path", "URL", "Parent", "Title"])
    writer.writeheader()
    for r in rows:
        writer.writerow(r)
    return out.getvalue().encode("utf-8")


def build_zip(csv_bytes: bytes, md_bytes: bytes) -> io.BytesIO:
    mem = io.BytesIO()
    with zipfile.ZipFile(mem, mode="w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("sitemap.csv", csv_bytes)
        z.writestr("sitemap.md", md_bytes)
    mem.seek(0)
    return mem


def _purge_old_downloads() -> None:
    now = time.time()
    to_delete = []
    for token, meta in DOWNLOADS.items():
        created = float(meta.get("created_at", 0))
        if now - created > DOWNLOAD_TTL_SECONDS:
            to_delete.append(token)
    for t in to_delete:
        DOWNLOADS.pop(t, None)


# ---------------------------
# Flask routes
# ---------------------------

@app.get("/")
def home():
    return render_template("index.html", error=None)


@app.post("/crawl")
def crawl():
    """
    Now returns JSON with a download URL instead of immediately downloading a file.
    Frontend will show a Download button when ready.
    """
    _purge_old_downloads()

    start_url = (request.form.get("start_url") or "").strip()
    max_pages = _safe_int(request.form.get("max_pages") or "800", 800)
    timeout = _safe_int(request.form.get("timeout") or "12", 12)
    delay_raw = (request.form.get("delay") or "0").strip()
    delay = float(delay_raw) if delay_raw else 0.0

    respect_robots = bool(request.form.get("respect_robots"))
    strip_query = bool(request.form.get("strip_query"))
    keep_trailing_slash = bool(request.form.get("include_trailing_slash"))

    try:
        root_norm = normalize_url(
            start_url,
            start_url,
            strip_query=strip_query,
            keep_trailing_slash=keep_trailing_slash
        )
        if not root_norm:
            raise ValueError("Please enter a valid URL (example: https://example.com/).")

        titles_by_url, urls, pages_crawled = crawl_site(
            start_url=root_norm,
            max_pages=max_pages,
            timeout=timeout,
            delay=delay,
            respect_robots=respect_robots,
            strip_query=strip_query,
            keep_trailing_slash=keep_trailing_slash,
        )

        rows = make_tree_rows(titles_by_url, urls, root_norm)
        md = make_markdown_tree(rows)

        zip_mem = build_zip(rows_to_csv_bytes(rows), md.encode("utf-8"))
        zip_bytes = zip_mem.getvalue()

        token = secrets.token_urlsafe(16)
        DOWNLOADS[token] = {
            "created_at": time.time(),
            "zip_bytes": zip_bytes,
            "filename": "sitemap_results.zip",
            "pages_crawled": pages_crawled,
            "urls_found": len(urls),
        }

        return jsonify({
            "ok": True,
            "token": token,
            "download_url": f"/download/{token}",
            "pages_crawled": pages_crawled,
            "urls_found": len(urls),
        })

    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


@app.get("/download/<token>")
def download(token: str):
    _purge_old_downloads()
    meta = DOWNLOADS.get(token)
    if not meta:
        return "Download expired or not found. Please run the crawl again.", 404

    mem = io.BytesIO(meta["zip_bytes"])
    mem.seek(0)

    return send_file(
        mem,
        mimetype="application/zip",
        as_attachment=True,
        download_name=str(meta.get("filename", "sitemap_results.zip"))
    )


# Local: default 5001. Render: uses $PORT.
if __name__ == "__main__":
    import os
    port = int(os.environ.get("PORT", "5001"))
    app.run(host="0.0.0.0", port=port, debug=True)
