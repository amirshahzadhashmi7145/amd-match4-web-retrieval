"""Turn files and fetched pages into plain text lines plus outgoing links.

Standard library only (pypdf is optional and imported lazily), so the query
client can import this without paying for torch.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import time
import zipfile
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

MAX_BYTES = 6 * 1024 * 1024
MAX_LINES = 6000

_WS = re.compile(r"\s+")
_SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "iframe", "canvas", "object"}
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
         "param", "source", "track", "wbr"}
_BLOCK = {"p", "div", "section", "article", "header", "footer", "nav", "main", "aside",
          "ul", "ol", "table", "thead", "tbody", "tfoot", "pre", "blockquote", "form",
          "fieldset", "figure", "figcaption", "details", "summary", "dl", "address",
          "option", "select", "body", "html", "caption", "legend", "center"}
_HEAD = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
_HTML_EXT = {".html", ".htm", ".xhtml", ".shtml", ".php", ".asp", ".aspx", ".jsp"}
_TEXT_EXT = {".txt", ".md", ".markdown", ".rst", ".log", ".py", ".js", ".ts", ".java",
             ".c", ".h", ".cpp", ".go", ".rs", ".sh", ".ini", ".cfg", ".conf", ".toml",
             ".yaml", ".yml", ".env", ".sql", ".tex", ".css", ".properties"}
_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tif", ".tiff"}
_BINARY_EXT = {".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp4", ".mp3", ".wav", ".zip",
               ".gz", ".tar", ".7z", ".exe", ".bin", ".dat", ".so", ".dll", ".class"}


class Doc:
    __slots__ = ("title", "lines", "links", "kind", "images")

    def __init__(self, title="", lines=None, links=None, kind="text", images=None):
        self.title = title
        self.lines = lines or []
        self.links = links or []   # (href, anchor text)
        self.kind = kind
        self.images = images or [] # src of every <img> on the page


def squash(text: str) -> str:
    return _WS.sub(" ", text.replace(" ", " ")).strip()


def _is_hidden(attrs: dict) -> bool:
    if "hidden" in attrs:
        return True
    if attrs.get("aria-hidden", "").lower() == "true":
        return True
    style = attrs.get("style", "").replace(" ", "").lower()
    if "display:none" in style or "visibility:hidden" in style or "font-size:0" in style:
        return True
    return False


def flatten_json(obj, prefix="", out=None, limit=500):
    """JSON to 'path: value' lines, so structured data is searchable as text."""
    if out is None:
        out = []
    if len(out) >= limit:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).startswith("@context"):
                continue
            flatten_json(v, f"{prefix}.{k}" if prefix else str(k), out, limit)
    elif isinstance(obj, list):
        if obj and all(not isinstance(v, (dict, list)) for v in obj):
            out.append(f"{prefix}: " + ", ".join(squash(str(v)) for v in obj))
        else:
            for v in obj:
                flatten_json(v, prefix, out, limit)
    elif obj is not None and obj != "":
        val = squash(str(obj))
        if val:
            out.append(f"{prefix}: {val}" if prefix else val)
    return out


class _HTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lines: list[str] = []
        self.links: list[tuple[str, str]] = []
        self.images: list[str] = []
        self.title = ""
        self.buf: list[str] = []
        self.prefix = ""
        self.skip_tag = None
        self.skip_depth = 0
        self.in_title = False
        self.title_buf: list[str] = []
        self.link = None            # [href, [pieces]]
        self.tables: list[dict] = []
        self.cell = None            # [pieces] while inside td/th
        self.cell_is_th = False
        self.pending_dt = None
        self.script_json = None     # [pieces] while inside a JSON script

    # -- helpers -----------------------------------------------------------
    def _emit(self, text: str):
        text = squash(text)
        if text and len(self.lines) < MAX_LINES:
            self.lines.append(text)

    def _flush(self):
        text = squash("".join(self.buf))
        self.buf = []
        if text:
            self._emit(self.prefix + text)
        self.prefix = ""

    def _text(self, data: str):
        if self.cell is not None:
            self.cell.append(data)
        else:
            self.buf.append(data)
        if self.link is not None:
            self.link[1].append(data)

    # -- parser callbacks --------------------------------------------------
    def handle_starttag(self, tag, attrs_list):
        attrs = {k: (v or "") for k, v in attrs_list}
        if self.skip_tag:
            if tag == self.skip_tag and tag not in _VOID:
                self.skip_depth += 1
            return
        if tag == "script":
            typ = attrs.get("type", "").lower()
            if "json" in typ:
                self.script_json = []
            self.skip_tag, self.skip_depth = tag, 1
            return
        if tag in _SKIP_TAGS or (tag not in _VOID and _is_hidden(attrs)):
            self.skip_tag, self.skip_depth = tag, 1
            return
        if tag == "title":
            self.in_title = True
            return
        if tag == "meta":
            name = (attrs.get("name") or attrs.get("property") or "").lower()
            content = squash(attrs.get("content", ""))
            if content and name in ("description", "og:description", "og:title", "keywords", "author"):
                self._emit(f"meta {name}: {content}")
            return
        if tag == "br":
            if self.cell is not None:
                self.cell.append(" ; ")
            else:
                self._flush()
            return
        if tag == "hr":
            self._flush()
            return
        if tag == "img":
            src = (attrs.get("src") or attrs.get("data-src") or "").strip()
            if src and not src.startswith("data:"):
                self.images.append(src)
            alt = squash(attrs.get("alt", ""))
            if alt:
                self._text(f" [image: {alt}] ")
            return
        if tag == "a":
            href = attrs.get("href", "").strip()
            if href:
                self.link = [href, []]
            return
        if tag in _HEAD:
            self._flush()
            self.prefix = "#" * _HEAD[tag] + " "
            return
        if tag == "li":
            self._flush()
            self.prefix = "- "
            return
        if tag == "table":
            self._flush()
            self.tables.append({"headers": None, "row": None, "in_head": False})
            return
        if tag == "thead" and self.tables:
            self.tables[-1]["in_head"] = True
            return
        if tag == "tr" and self.tables:
            self._flush()
            self.tables[-1]["row"] = []
            return
        if tag in ("td", "th") and self.tables:
            self.cell = []
            self.cell_is_th = tag == "th"
            return
        if tag == "dt":
            self._flush()
            if self.pending_dt:
                self._emit(self.pending_dt)
            self.pending_dt = None
            return
        if tag == "dd":
            self._flush()
            return
        if tag in _BLOCK or tag == "p":
            if self.cell is None:
                self._flush()
            else:
                self.cell.append(" ")

    def handle_startendtag(self, tag, attrs_list):
        self.handle_starttag(tag, attrs_list)

    def handle_endtag(self, tag):
        if self.skip_tag:
            if tag == self.skip_tag:
                self.skip_depth -= 1
                if self.skip_depth <= 0:
                    if tag == "script" and self.script_json is not None:
                        self._json_script("".join(self.script_json))
                        self.script_json = None
                    self.skip_tag = None
            return
        if tag == "title":
            self.in_title = False
            if not self.title:
                self.title = squash("".join(self.title_buf))
            return
        if tag == "a":
            if self.link is not None:
                href, pieces = self.link
                text = squash("".join(pieces))
                self.links.append((href, text))
                low = href.lower()
                if low.startswith(("mailto:", "tel:")):
                    target = href.split(":", 1)[1].split("?")[0]
                    if target and target not in text:
                        self._text(f" ({target}) ")
                self.link = None
            return
        if tag in _HEAD:
            self._flush()
            return
        if tag in ("td", "th") and self.tables and self.cell is not None:
            row = self.tables[-1]["row"]
            if row is not None:
                row.append((squash("".join(self.cell)), self.cell_is_th))
            self.cell = None
            return
        if tag == "tr" and self.tables:
            self._row_done()
            return
        if tag == "thead" and self.tables:
            self.tables[-1]["in_head"] = False
            return
        if tag == "table" and self.tables:
            self._row_done()
            self.tables.pop()
            return
        if tag == "dt":
            self.pending_dt = squash("".join(self.buf))
            self.buf = []
            return
        if tag == "dd":
            text = squash("".join(self.buf))
            self.buf = []
            if self.pending_dt:
                self._emit(f"{self.pending_dt.rstrip(':')}: {text}")
                self.pending_dt = None
            elif text:
                self._emit(text)
            return
        if tag in _BLOCK or tag in ("p", "li"):
            if self.cell is None:
                self._flush()

    def handle_data(self, data):
        if self.skip_tag:
            if self.script_json is not None:
                self.script_json.append(data)
            return
        if self.in_title:
            self.title_buf.append(data)
            return
        self._text(data)

    # -- structure ---------------------------------------------------------
    def _row_done(self):
        table = self.tables[-1]
        row = table["row"]
        table["row"] = None
        if not row:
            return
        cells = [c for c, _ in row]
        if not any(cells):
            return
        all_th = all(is_th for _, is_th in row)
        if table["headers"] is None and (all_th or table["in_head"]):
            table["headers"] = cells
            self._emit(" | ".join(c for c in cells if c))
            return
        headers = table["headers"]
        if headers and len(headers) == len(cells):
            parts = [f"{h}: {c}" if h else c for h, c in zip(headers, cells) if c]
            self._emit(" | ".join(parts))
        elif len(cells) == 2 and cells[0] and cells[1]:
            self._emit(f"{cells[0].rstrip(':')}: {cells[1]}")
        else:
            self._emit(" | ".join(c for c in cells if c))

    def _json_script(self, raw: str):
        raw = raw.strip()
        if not raw or len(raw) > 400_000:
            return
        try:
            obj = json.loads(raw)
        except ValueError:
            return
        for line in flatten_json(obj, limit=300):
            if len(line) < 600:
                self._emit("data " + line)

    def finish(self):
        self._flush()
        if self.pending_dt:
            self._emit(self.pending_dt)


def parse_html(raw: str) -> Doc:
    parser = _HTML()
    try:
        parser.feed(raw)
        parser.close()
    except Exception:
        pass
    parser.finish()
    title = parser.title
    if not title:
        for line in parser.lines:
            if line.startswith("# "):
                title = line[2:]
                break
    return Doc(title=title, lines=parser.lines, links=parser.links, kind="html", images=parser.images)


def decode(data: bytes) -> str:
    if data[:3] == b"\xef\xbb\xbf":
        data = data[3:]
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1", errors="replace")


def looks_binary(data: bytes) -> bool:
    head = data[:4096]
    if b"\x00" in head:
        return True
    if not head:
        return False
    odd = sum(1 for b in head if b < 9 or (13 < b < 32))
    return odd / len(head) > 0.1


def _rows_to_lines(rows: list[list[str]]) -> list[str]:
    rows = [[squash(str(c)) for c in r] for r in rows if any(str(c).strip() for c in r)]
    if not rows:
        return []
    header = rows[0]
    usable = len(rows) > 1 and all(header) and not any(re.fullmatch(r"[\d.,-]+", h) for h in header)
    lines = [" | ".join(c for c in header if c)]
    for r in rows[1:]:
        if usable and len(r) == len(header):
            lines.append(" | ".join(f"{h}: {c}" for h, c in zip(header, r) if c))
        else:
            lines.append(" | ".join(c for c in r if c))
    return lines


def parse_csv(text: str, delimiter=None) -> Doc:
    try:
        if delimiter is None:
            try:
                delimiter = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|").delimiter
            except csv.Error:
                delimiter = ","
        rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    except Exception:
        return Doc(lines=[squash(l) for l in text.splitlines() if l.strip()], kind="text")
    return Doc(lines=_rows_to_lines(rows)[:MAX_LINES], kind="table")


def parse_pdf(data: bytes) -> Doc:
    from pypdf import PdfReader  # optional dependency
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise ValueError("encrypted pdf")       # never try to open a protected file
    lines: list[str] = []
    for page in reader.pages[:200]:
        text = page.extract_text() or ""
        lines.extend(squash(l) for l in text.splitlines() if l.strip())
    title = ""
    try:
        title = squash(str((reader.metadata or {}).get("/Title") or ""))
    except Exception:
        pass
    if not lines:
        raise ValueError("no text in pdf")
    return Doc(title=title, lines=lines[:MAX_LINES], kind="pdf")


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def parse_docx(data: bytes) -> Doc:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        root = ET.fromstring(zf.read("word/document.xml"))
    lines: list[str] = []

    def para_text(p):
        return squash("".join(t.text or "" for t in p.iter(f"{_W}t")))

    body = root.find(f"{_W}body")
    for el in (body if body is not None else root):
        if el.tag == f"{_W}p":
            text = para_text(el)
            if text:
                style = el.find(f"{_W}pPr/{_W}pStyle")
                val = (style.get(f"{_W}val") or "") if style is not None else ""
                lines.append(("# " + text) if val.lower().startswith(("heading", "title")) else text)
        elif el.tag == f"{_W}tbl":
            rows = []
            for tr in el.iter(f"{_W}tr"):
                rows.append([squash(" ".join(para_text(p) for p in tc.iter(f"{_W}p")))
                             for tc in tr.findall(f"{_W}tc")])
            lines.extend(_rows_to_lines(rows))
    return Doc(lines=lines[:MAX_LINES], kind="docx")


def parse_xlsx(data: bytes) -> Doc:
    lines: list[str] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(zf.read("xl/sharedStrings.xml")).findall(f"{_S}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{_S}t")))
        sheets = sorted(n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))
        for name in sheets:
            rows = []
            for row in ET.fromstring(zf.read(name)).iter(f"{_S}row"):
                cells: dict[int, str] = {}
                for i, c in enumerate(row.findall(f"{_S}c")):
                    ref = c.get("r") or ""
                    col = 0
                    for ch in ref:
                        if ch.isalpha():
                            col = col * 26 + (ord(ch.upper()) - 64)
                    col = col - 1 if col else i
                    typ = c.get("t")
                    v = c.find(f"{_S}v")
                    if typ == "inlineStr":
                        val = "".join(t.text or "" for t in c.iter(f"{_S}t"))
                    elif v is None or v.text is None:
                        val = ""
                    elif typ == "s":
                        try:
                            val = shared[int(v.text)]
                        except (ValueError, IndexError):
                            val = ""
                    else:
                        val = v.text
                        if re.fullmatch(r"-?\d+\.0+", val):
                            val = val.split(".")[0]
                    cells[col] = val
                if cells:
                    rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
            if rows:
                width = max(len(r) for r in rows)
                rows = [r + [""] * (width - len(r)) for r in rows]
                lines.extend(_rows_to_lines(rows))
    return Doc(lines=lines[:MAX_LINES], kind="xlsx")


# -- text inside images -------------------------------------------------------
OCR_STATE = {"engine": None, "failed": False, "deadline": None, "count": 0, "max": 250}


def ocr_available() -> bool:
    if OCR_STATE["failed"] or os.environ.get("M4_OCR") == "0":
        return False
    if OCR_STATE["engine"] is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
            OCR_STATE["engine"] = RapidOCR()
        except Exception:
            OCR_STATE["failed"] = True
            return False
    return True


def parse_image(data: bytes) -> Doc:
    """Read the text printed in an image, keeping its row layout so labels stay next to values."""
    if not ocr_available():
        raise ValueError("image, and no OCR engine available")
    if OCR_STATE["deadline"] and time.time() > OCR_STATE["deadline"]:
        raise ValueError("image skipped: OCR time budget used up")
    if OCR_STATE["count"] >= OCR_STATE["max"]:
        raise ValueError("image skipped: OCR image limit reached")
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("image could not be decoded")
    h, w = img.shape[:2]
    if h < 20 or w < 40:
        raise ValueError("image too small to hold text")
    if max(h, w) > 2400:
        scale = 2400 / max(h, w)
        img = cv2.resize(img, (int(w * scale), int(h * scale)))
    OCR_STATE["count"] += 1
    result, _ = OCR_STATE["engine"](img)
    items = []
    for box, text, conf in result or []:
        text = squash(str(text))
        if not text or float(conf) < 0.5:
            continue
        ys = [pt[1] for pt in box]
        xs = [pt[0] for pt in box]
        items.append(((min(ys) + max(ys)) / 2, min(xs), max(ys) - min(ys), text))
    if not items:
        raise ValueError("no text found in image")
    items.sort()
    heights = sorted(i[2] for i in items)
    tol = max(6.0, heights[len(heights) // 2] * 0.6)
    rows: list[list] = []
    for it in items:
        if rows and abs(it[0] - rows[-1][-1][0]) <= tol:
            rows[-1].append(it)
        else:
            rows.append([it])
    cells = [[t for _, _, _, t in sorted(r, key=lambda i: i[1])] for r in rows]
    lines = [" | ".join(r) for r in cells]
    for a, b in zip(cells, cells[1:]):
        if len(a) == len(b) >= 3:                      # a labelled grid: pair each label with its value
            lines.append(" | ".join(f"{x}: {y}" for x, y in zip(a, b)))
    return Doc(lines=lines[:400], kind="image")


def is_image_name(name: str) -> bool:
    low = name.lower().split("?")[0]
    return "." in low and "." + low.rsplit(".", 1)[-1] in _IMAGE_EXT


def parse_bytes(data: bytes, name: str, content_type: str = "") -> Doc:
    """Parse one file or HTTP body. Raises ValueError when nothing can be read."""
    low = name.lower().split("?")[0]
    ext = "." + low.rsplit(".", 1)[-1] if "." in low.rsplit("/", 1)[-1] else ""
    ctype = content_type.lower()
    data = data[:MAX_BYTES]
    if ext in _IMAGE_EXT or ctype.startswith("image/"):
        return parse_image(data)
    if ctype.startswith(("audio/", "video/", "font/")):
        raise ValueError("media file, no text layer")
    if ext == ".pdf" or data[:5] == b"%PDF-" or "pdf" in ctype:
        return parse_pdf(data)
    if ext == ".docx" or "wordprocessingml" in ctype:
        return parse_docx(data)
    if ext == ".xlsx" or "spreadsheetml" in ctype:
        return parse_xlsx(data)
    if ext in _BINARY_EXT or looks_binary(data):
        raise ValueError("binary file")
    text = decode(data)
    head = text[:2000].lower()
    if ext in _HTML_EXT or "html" in ctype or "<html" in head or "<!doctype html" in head or "<body" in head:
        return parse_html(text)
    if ext == ".json" or "json" in ctype:
        try:
            return Doc(lines=flatten_json(json.loads(text), limit=MAX_LINES), kind="json")
        except ValueError:
            pass
    if ext == ".csv":
        return parse_csv(text)
    if ext == ".tsv":
        return parse_csv(text, delimiter="\t")
    if ext in (".xml", ".rss", ".atom") or head.lstrip().startswith("<?xml"):
        doc = parse_html(text)
        doc.kind = "xml"
        return doc
    if ext not in _TEXT_EXT and ext and re.search(r"<(div|p|a|table|span|h1|h2|ul)\b", head):
        return parse_html(text)
    lines = [squash(l) for l in text.splitlines()]
    lines = [l for l in lines if l][:MAX_LINES]
    title = ""
    if ext in (".md", ".markdown") and lines and lines[0].startswith("#"):
        title = lines[0].lstrip("# ")
    return Doc(title=title, lines=lines, kind="text")
