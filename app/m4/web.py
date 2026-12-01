"""Live crawl of one site over HTTP, for the case where the grader hands us a start URL.

Best-first within the same host, bounded by page count and wall clock. Every failure is
swallowed: with no network this returns an empty index quickly.
"""
from __future__ import annotations

import concurrent.futures as cf
import gzip
import re
import time
import urllib.request
import zlib
from urllib.parse import urldefrag, urljoin, urlsplit

from . import textio
from .index import Index, Page, tokens

UA = "Mozilla/5.0 (X11; Linux x86_64) m4-retrieval-agent/1.0"
_SKIP_EXT = re.compile(r"\.(png|jpe?g|gif|webp|svg|ico|css|js|woff2?|ttf|mp4|mp3|zip|gz|exe)(\?|$)", re.I)
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.I)


def find_url(text: str) -> str:
    m = URL_RE.search(text or "")
    return m.group(0).rstrip(".,;:!?") if m else ""


def fetch(url: str, timeout: float = 6.0) -> tuple[str, bytes, str]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*;q=0.8",
                                               "Accept-Encoding": "gzip, deflate"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(textio.MAX_BYTES)
        enc = (resp.headers.get("Content-Encoding") or "").lower()
        if enc == "gzip":
            data = gzip.decompress(data)
        elif enc == "deflate":
            try:
                data = zlib.decompress(data)
            except zlib.error:
                data = zlib.decompress(data, -zlib.MAX_WBITS)
        return resp.geturl(), data, resp.headers.get("Content-Type") or ""


def _canon(url: str) -> str:
    url = urldefrag(url)[0]
    parts = urlsplit(url)
    path = parts.path or "/"
    return f"{parts.scheme}://{parts.netloc.lower()}{path}" + (f"?{parts.query}" if parts.query else "")


def crawl(start: str, query: str = "", max_pages: int = 40, budget_s: float = 10.0,
          timeout: float = 5.0, index: Index | None = None) -> Index:
    """Crawl same-host pages starting at `start`; links that look relevant to `query` go first."""
    t_end = time.time() + budget_s
    idx = index or Index(source=start, mode="web")
    start = _canon(start)
    host = urlsplit(start).netloc.lower()
    qtok = set(tokens(query))
    seen = set(idx.pages) | {start}
    frontier: list[tuple[float, int, str]] = [(-100.0, 0, start)]
    fetched = 0
    order = 0

    def score(url: str, text: str, depth: int) -> float:
        words = set(tokens(text + " " + re.sub(r"[-_./]+", " ", urlsplit(url).path)))
        return -(3.0 * len(words & qtok)) + depth

    def work(url: str):
        try:
            final, data, ctype = fetch(url, timeout=min(timeout, max(0.5, t_end - time.time())))
            return url, final, textio.parse_bytes(data, urlsplit(final).path or "/", ctype), None
        except Exception as exc:
            return url, url, None, exc

    with cf.ThreadPoolExecutor(max_workers=8) as pool:
        pending: dict = {}
        depth_of = {start: 0}
        while (frontier or pending) and time.time() < t_end:
            frontier.sort()
            while frontier and len(pending) < 8 and fetched + len(pending) < max_pages:
                _, _, url = frontier.pop(0)
                pending[pool.submit(work, url)] = url
            if not pending:
                break
            done, _ = cf.wait(list(pending), timeout=max(0.05, t_end - time.time()),
                              return_when=cf.FIRST_COMPLETED)
            for fut in done:
                url = pending.pop(fut)
                _, final, doc, err = fut.result()
                fetched += 1
                if doc is None or not doc.lines:
                    idx.failures.append({"path": url, "error": str(err)[:160] if err else "no text"})
                    continue
                final = _canon(final)
                if urlsplit(final).netloc.lower() != host:
                    continue
                page_id = url if final == url else final
                links: list[tuple[str, str]] = []
                depth = depth_of.get(url, 0)
                for href, text in doc.links:
                    if href.lower().startswith(("mailto:", "tel:", "javascript:", "#", "data:")):
                        continue
                    try:
                        target = _canon(urljoin(final, href))
                    except ValueError:
                        continue
                    parts = urlsplit(target)
                    if parts.scheme not in ("http", "https") or parts.netloc.lower() != host:
                        continue
                    if _SKIP_EXT.search(parts.path):
                        continue
                    links.append((target, text))
                    if target not in seen:
                        seen.add(target)
                        depth_of[target] = depth + 1
                        order += 1
                        frontier.append((score(target, text, depth + 1), order, target))
                idx.add_page(Page(page_id, doc.title, doc.lines, links, "", doc.kind))
        for fut in pending:
            fut.cancel()
    idx.finalize()
    return idx
