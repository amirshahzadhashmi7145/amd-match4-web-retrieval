"""Site index: pages, link graph, chunks and a small BM25. Standard library only."""
from __future__ import annotations

import json
import math
import os
import posixpath
import re
import time
from collections import Counter, defaultdict
from urllib.parse import unquote, urlsplit

from . import textio

CHUNK_CHARS = 750
MAX_FILES = 20000

STOP = set("""a an the of in on at to for from by with and or is are was were be been it its this that these
those as what which who whom whose when where why how does do did has have had can could should would will
shall may might i you we they he she them their our your my me us if then than so such not no yes into about
over under per via vs also there here any all some each every both either neither one""".split())

_TOK = re.compile(r"[a-z0-9]+(?:[-_./#:][a-z0-9]+)*")
_SPLIT = re.compile(r"[-_./#:]")
STATUS_RE = re.compile(
    r"\b(withdrawn|superseded|deprecated|obsolete|archived|outdated|retired|discontinued|rescinded|"
    r"expired|revoked|replaced by|draft|do not use|no longer (?:valid|current|maintained|supported|in effect|applies))\b",
    re.I)


def stem(w: str) -> str:
    if len(w) > 4 and w.isalpha():
        if w.endswith("ies"):
            return w[:-3] + "y"
        if w.endswith("ing") and len(w) > 6:
            return w[:-3]
        if w.endswith("ed") and len(w) > 5:
            return w[:-2]
        if w.endswith("es") and len(w) > 5 and w[-3] in "sxzh":
            return w[:-2]
        if w.endswith("s") and not w.endswith("ss"):
            return w[:-1]
    return w


def tokens(text: str, keep_stop: bool = False) -> list[str]:
    out: list[str] = []
    for m in _TOK.finditer(text.lower()):
        w = m.group()
        parts = [p for p in _SPLIT.split(w) if p]
        if len(parts) > 1:
            out.append(w)
            out.append("".join(parts))
            out.extend(parts)
        else:
            out.append(w)
    return [stem(t) for t in out if keep_stop or t not in STOP]


def norm(text: str) -> str:
    """Loose form used to check that a string really occurs on a page."""
    text = text.lower().replace(" ", " ")
    text = text.translate({0x2018: "'", 0x2019: "'", 0x201c: '"', 0x201d: '"', 0x2013: "-", 0x2014: "-",
                           0x2212: "-", 0x2010: "-", 0x2011: "-"})
    return re.sub(r"\s+", " ", text).strip()


def tight(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


class Page:
    __slots__ = ("id", "title", "lines", "links", "status", "kind", "anchors", "_norm", "_tight")

    def __init__(self, id, title="", lines=None, links=None, status="", kind="text"):
        self.id = id
        self.title = title
        self.lines = lines or []
        self.links = links or []        # (target page id, anchor text)
        self.status = status
        self.kind = kind
        self.anchors: list[str] = []
        self._norm = None
        self._tight = None

    def text_norm(self) -> str:
        if self._norm is None:
            self._norm = norm(" \n ".join([self.title] + self.lines))
        return self._norm

    def text_tight(self) -> str:
        if self._tight is None:
            self._tight = tight(" ".join(self.lines))
        return self._tight

    def to_json(self):
        return {"id": self.id, "title": self.title, "lines": self.lines, "links": self.links,
                "status": self.status, "kind": self.kind}

    @classmethod
    def from_json(cls, d):
        return cls(d["id"], d.get("title", ""), d.get("lines", []),
                   [tuple(l) for l in d.get("links", [])], d.get("status", ""), d.get("kind", "text"))


class Chunk:
    __slots__ = ("page", "head", "text", "n", "_norm")

    def __init__(self, page: Page, head: str, text: str, n: int):
        self.page = page
        self.head = head
        self.text = text
        self.n = n
        self._norm = None

    def text_norm(self) -> str:
        if self._norm is None:
            self._norm = norm(self.text)
        return self._norm


def detect_status(page_id: str, title: str, lines: list[str]) -> str:
    name = re.sub(r"[-_./]+", " ", page_id.rsplit("/", 1)[-1])
    for probe in [name, title] + lines[:6]:
        m = STATUS_RE.search(probe)
        if m:
            return m.group(1).upper()
    return ""


class Index:
    def __init__(self, source: str = "", mode: str = "dir"):
        self.source = source
        self.mode = mode                 # "dir" or "web"
        self.pages: dict[str, Page] = {}
        self.failures: list[dict] = []
        self.todo: dict[str, list] = {}       # web mode: discovered, not yet fetched: url -> [link text, depth]
        self.dead: list[str] = []             # web mode: URLs that failed, not to be retried
        self.chunks: list[Chunk] = []
        self.page_chunks: dict[str, list[Chunk]] = {}
        self.postings: dict[str, list[tuple[int, int]]] = {}
        self.lengths: list[int] = []
        self.avg_len = 1.0
        self.built_at = 0.0

    # -- persistence -------------------------------------------------------
    def save(self, path: str):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"source": self.source, "mode": self.mode, "built_at": self.built_at,
                       "failures": self.failures[-200:], "todo": self.todo, "dead": self.dead[-2000:],
                       "pages": [p.to_json() for p in self.pages.values()]}, fh, ensure_ascii=False)
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: str) -> "Index":
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        idx = cls(data.get("source", ""), data.get("mode", "dir"))
        idx.built_at = data.get("built_at", 0.0)
        idx.failures = data.get("failures", [])
        idx.todo = data.get("todo", {}) or {}
        idx.dead = data.get("dead", []) or []
        for d in data.get("pages", []):
            page = Page.from_json(d)
            idx.pages[page.id] = page
        idx.finalize()
        return idx

    # -- building ----------------------------------------------------------
    def add_page(self, page: Page):
        if not page.status:
            page.status = detect_status(page.id, page.title, page.lines)
        self.pages[page.id] = page

    def finalize(self):
        """Compute anchors, drop boilerplate lines, cut chunks and build BM25."""
        for page in self.pages.values():
            page.anchors = []
        for page in self.pages.values():
            for target, text in page.links:
                tp = self.pages.get(target)
                if tp is not None and tp is not page and text and len(tp.anchors) < 12 and text not in tp.anchors:
                    tp.anchors.append(text)

        n_pages = len(self.pages)
        boiler: set[str] = set()
        if n_pages >= 6:
            seen = Counter()
            for page in self.pages.values():
                seen.update(set(page.lines))
            cut = max(4, int(n_pages * 0.5))
            boiler = {line for line, c in seen.items() if c >= cut}

        home = self._home_page() if boiler else None
        self.chunks = []
        for page in self.pages.values():
            # Lines repeated across the site (menus, footers) are dropped everywhere except the
            # home page, so a fact that lives only in the footer is still findable, once.
            self._chunk_page(page, set() if page is home else boiler)

        self.page_chunks = defaultdict(list)
        for ch in self.chunks:
            self.page_chunks[ch.page.id].append(ch)
        postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self.lengths = []
        for i, ch in enumerate(self.chunks):
            body = tokens(ch.text)
            head = tokens(ch.head + " " + " ".join(ch.page.anchors[:8]) + " " +
                          re.sub(r"[-_./]+", " ", ch.page.id.rsplit(".", 1)[0][-80:]))
            counts = Counter(body)
            for t in set(head):
                counts[t] += 2          # title, heading, link text and URL words count extra
            self.lengths.append(len(body) + len(head))
            for t, c in counts.items():
                postings[t].append((i, c))
        self.postings = dict(postings)
        self.avg_len = (sum(self.lengths) / len(self.lengths)) if self.lengths else 1.0
        if not self.built_at:
            self.built_at = time.time()

    def _home_page(self):
        best = None
        for page in self.pages.values():
            low = page.id.lower().rstrip("/")
            name = low.rsplit("/", 1)[-1]
            is_index = name in ("index.html", "index.htm", "home.html", "default.html") or low.count("/") <= 2 and "://" in low
            rank = (0 if is_index else 1, low.count("/"), len(low))
            if best is None or rank < best[0]:
                best = (rank, page)
        return best[1] if best else None

    def _chunk_page(self, page: Page, boiler: set[str]):
        title = page.title or page.id
        heads: list[str] = []
        cur: list[str] = []
        size = 0
        n = 0
        table_head = ""
        fresh = 0            # lines added since the last flush (overlap lines do not count)

        def emit():
            nonlocal n
            head = title + (" > " + " > ".join(heads) if heads else "")
            self.chunks.append(Chunk(page, head, "\n".join(cur), n))
            n += 1

        def flush(overlap=True):
            nonlocal cur, size, fresh
            if fresh and any(not l.startswith("#") for l in cur):
                emit()
            keep = []
            if overlap:
                keep = [l for l in cur[-1:] if not l.startswith("#") and len(l) < 200]
                if table_head and table_head not in keep:
                    keep = [table_head] + keep
            cur, size, fresh = keep, sum(len(l) for l in keep), 0

        for line in page.lines:
            if line in boiler:
                continue
            if len(line) > 1200:
                line = line[:1200]
            m = re.match(r"(#{1,6}) (.*)", line)
            if m:
                if size > 250:
                    flush(overlap=False)
                level = len(m.group(1))
                heads = heads[:max(0, level - 1)]
                heads.append(m.group(2)[:80])
                heads = heads[-3:]
                table_head = ""
            elif " | " in line and ": " not in line and len(line) < 300:
                table_head = line
            if size + len(line) > CHUNK_CHARS and fresh:
                flush()
            cur.append(line)
            size += len(line)
            fresh += 1
        if fresh and (any(not l.startswith("#") for l in cur) or n == 0):
            emit()

    # -- search ------------------------------------------------------------
    def search(self, query: str, k: int = 8, exclude: set | None = None, per_page: int = 3,
               extra: str = "") -> list[tuple[float, Chunk]]:
        q = Counter(tokens(query))
        for t in tokens(extra):
            q[t] += 1
        if not q or not self.chunks:
            return []
        n = len(self.chunks)
        scores: dict[int, float] = defaultdict(float)
        k1, b = 1.4, 0.6
        for t, qf in q.items():
            plist = self.postings.get(t)
            if not plist:
                continue
            idf = math.log(1 + (n - len(plist) + 0.5) / (len(plist) + 0.5))
            for i, tf in plist:
                denom = tf + k1 * (1 - b + b * self.lengths[i] / self.avg_len)
                scores[i] += idf * tf * (k1 + 1) / denom * min(qf, 2)
        ranked = sorted(scores.items(), key=lambda kv: -kv[1])
        out: list[tuple[float, Chunk]] = []
        used = Counter()
        for i, s in ranked:
            ch = self.chunks[i]
            if exclude and (ch.page.id, ch.n) in exclude:
                continue
            if used[ch.page.id] >= per_page:
                continue
            used[ch.page.id] += 1
            out.append((s, ch))
            if len(out) >= k:
                break
        return out

    def chunks_with(self, needle: str, limit: int = 4, exclude_pages: set | None = None) -> list[Chunk]:
        """Chunks that contain an identifier verbatim (used to follow a chain)."""
        needle_n = norm(needle)
        out = []
        for ch in self.chunks:
            if exclude_pages and ch.page.id in exclude_pages:
                continue
            if needle_n in ch.text_norm():
                out.append(ch)
                if len(out) >= limit:
                    break
        return out


# -- building from a directory ---------------------------------------------

def _resolve_link(href: str, page_id: str, known: dict[str, str]) -> str | None:
    href = href.strip()
    low = href.lower()
    if not href or low.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
        return None
    parts = urlsplit(href)
    path = unquote(parts.path)
    cands: list[str] = []
    if parts.scheme in ("http", "https") or href.startswith("//"):
        cands.append(posixpath.normpath(parts.netloc + "/" + path.lstrip("/")))
        cands.append(posixpath.normpath(path.lstrip("/")) if path.strip("/") else "")
    elif path.startswith("/"):
        cands.append(posixpath.normpath(path.lstrip("/")) if path.strip("/") else "")
        top = page_id.split("/", 1)[0] if "/" in page_id else ""
        if top:
            cands.append(posixpath.normpath(top + "/" + path.lstrip("/")))
    else:
        base = posixpath.dirname(page_id)
        cands.append(posixpath.normpath(posixpath.join(base, path)) if path else page_id)
    for c in cands:
        c = "" if c == "." else c
        for variant in (c, c + ".html", c + ".htm", (c + "/index.html").lstrip("/"),
                        (c + "/index.htm").lstrip("/"), c + ".md", c + ".txt"):
            hit = known.get(variant.lower())
            if hit is not None:
                return hit
    return None


def build_from_dir(root: str) -> Index:
    idx = Index(source=os.path.abspath(root), mode="dir")
    files: list[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: idx.failures.append(
                {"path": str(getattr(e, "filename", "")), "error": str(e)})):
            dirnames.sort()
            for name in sorted(filenames):
                files.append(os.path.join(dirpath, name))
                if len(files) >= MAX_FILES:
                    break
    except Exception as exc:  # never let the walk itself abort the index
        idx.failures.append({"path": root, "error": f"walk: {exc}"})

    raw_links: dict[str, list[tuple[str, str]]] = {}
    raw_images: dict[str, list[str]] = {}
    all_files = {os.path.relpath(f, root).replace(os.sep, "/").lower():
                 os.path.relpath(f, root).replace(os.sep, "/") for f in files}

    def read(full: str, rel: str) -> bytes:
        if os.path.islink(full) and not os.path.realpath(full).startswith(os.path.realpath(root)):
            raise ValueError("symlink outside the corpus")
        with open(full, "rb") as fh:
            data = fh.read(textio.MAX_BYTES + 1)
        if not data:
            raise ValueError("empty file")
        return data

    image_files: list[tuple[str, str]] = []
    for full in files:
        rel = os.path.relpath(full, root).replace(os.sep, "/")
        if textio.is_image_name(rel):
            image_files.append((full, rel))
            continue
        try:
            doc = textio.parse_bytes(read(full, rel), rel)
            if not doc.lines:
                raise ValueError("no text extracted")
            idx.add_page(Page(rel, doc.title, doc.lines, [], "", doc.kind))
            raw_links[rel] = doc.links
            raw_images[rel] = doc.images
        except Exception as exc:
            idx.failures.append({"path": rel, "error": f"{type(exc).__name__}: {exc}"[:200]})

    # Text printed inside images. An image shown on exactly one page becomes part of that page;
    # a standalone image is a page of its own; one repeated across many pages is decoration.
    shown_on: dict[str, list[str]] = defaultdict(list)
    for pid, srcs in raw_images.items():
        for src in srcs:
            target = _resolve_link(src, pid, all_files)
            if target and pid not in shown_on[target]:
                shown_on[target].append(pid)
    textio.OCR_STATE["deadline"] = time.time() + float(os.environ.get("M4_OCR_BUDGET_S", "150"))
    textio.OCR_STATE["count"] = 0
    image_files.sort(key=lambda fr: (len(shown_on.get(fr[1], [])) != 1, fr[1]))
    for full, rel in image_files:
        hosts = shown_on.get(rel, [])
        try:
            if len(hosts) > 3:
                raise ValueError("image repeated across pages, treated as decoration")
            if os.path.getsize(full) < 1500:
                raise ValueError("image too small to hold text")
            doc = textio.parse_bytes(read(full, rel), rel)
            if len(hosts) == 1:
                page = idx.pages[hosts[0]]
                name = rel.rsplit("/", 1)[-1]
                page.lines.extend(f"[text in image {name}] {line}" for line in doc.lines)
                page._norm = page._tight = None
            else:
                idx.add_page(Page(rel, re.sub(r"[-_.]+", " ", rel.rsplit("/", 1)[-1]), doc.lines, [], "", "image"))
        except Exception as exc:
            idx.failures.append({"path": rel, "error": f"{type(exc).__name__}: {exc}"[:200]})

    known = {pid.lower(): pid for pid in idx.pages}
    for pid, links in raw_links.items():
        page = idx.pages[pid]
        for href, text in links:
            target = _resolve_link(href, pid, known)
            if target and target != pid:
                page.links.append((target, text))
    idx.finalize()
    return idx
