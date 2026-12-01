"""Resident service: keeps the model on the GPU and the index in memory behind a unix socket.

Started once by `app.py --index`. Each question is a new short-lived process that talks to this.
"""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from m4 import service, web                      # noqa: E402
from m4.engine import REFUSAL, Engine            # noqa: E402
from m4.index import Index                       # noqa: E402


def log(msg: str):
    print(f"{time.strftime('%H:%M:%S')} {msg}", file=sys.stderr, flush=True)


class Daemon:
    def __init__(self):
        self.engine = Engine(llm=None, log=log)
        self.llm_state = "loading"
        self.llm_info: dict = {}
        self.dir_cache: dict[str, tuple[float, Index]] = {}
        self.web_cache: dict[str, Index] = {}
        self.loaded = threading.Event()

    # -- model ---------------------------------------------------------------
    def load_model(self):
        t0 = time.time()
        try:
            from m4.llm import load_backend
            llm = load_backend(log=log)
            if llm is not None:
                try:
                    llm.chat("You reply with JSON.", 'Reply with {"ok": true}', max_new_tokens=8, max_time=60)
                except Exception as exc:
                    log(f"warm-up failed: {exc!r}")
                self.engine.llm = llm
                self.llm_state = "ready"
                self.llm_info = {"device": getattr(llm, "device", "?"), "load_s": round(time.time() - t0, 1),
                                 "vram_gib": round(llm.vram_gib(), 2),
                                 "dtype": str(getattr(llm, "dtype", "")).replace("torch.", "")}
            else:
                self.llm_state = "none"
        except Exception as exc:
            log(f"model thread failed: {exc!r}")
            self.llm_state = "none"
        log(f"model state: {self.llm_state} {self.llm_info}")
        self.loaded.set()

    # -- indexes -------------------------------------------------------------
    def dir_index(self, corpus: str) -> Index:
        key = os.path.abspath(corpus)
        path = service.dir_index_path(key)
        mtime = os.path.getmtime(path) if os.path.exists(path) else -1.0
        hit = self.dir_cache.get(key)
        if hit and hit[0] == mtime and mtime > 0:
            return hit[1]
        idx = service.load_dir_index(key)
        mtime = os.path.getmtime(path) if os.path.exists(path) else -1.0
        self.dir_cache[key] = (mtime, idx)
        log(f"index {key}: {len(idx.pages)} pages, {len(idx.chunks)} chunks, {len(idx.failures)} unreadable")
        return idx

    def web_index(self, url: str, query: str, budget: float) -> Index | None:
        path = service.web_index_path(url)
        idx = self.web_cache.get(path)
        if idx is None and os.path.exists(path):
            try:
                idx = Index.load(path)
            except Exception:
                idx = None
        before = len(idx.pages) if idx is not None else 0
        if idx is None or not idx.pages:
            idx = web.crawl(url, query=query, max_pages=60, budget_s=budget)
        elif (idx.todo and len(idx.pages) < 800) or web._canon(url) not in idx.pages:
            # Seen this site before but not all of it: keep crawling, led by this question.
            idx = web.crawl(url, query=query, max_pages=40, budget_s=min(budget, 6.0), index=idx)
        if len(idx.pages) != before:
            log(f"crawled {url}: {len(idx.pages)} pages (+{len(idx.pages) - before}), "
                f"{len(idx.todo)} links left, {len(idx.failures)} failures")
            try:
                idx.save(path)
            except OSError:
                pass
        self.web_cache[path] = idx
        return idx

    # -- requests ------------------------------------------------------------
    def handle(self, req: dict) -> dict:
        op = req.get("op")
        if op == "ping":
            return {"ok": True, "llm": self.llm_state, **self.llm_info}
        if op == "load":
            idx = self.dir_index(req["corpus"])
            return {"ok": True, "pages": len(idx.pages), "failures": len(idx.failures)}
        if op == "query":
            return self.query(req)
        return {"ok": False, "error": "unknown op"}

    def query(self, req: dict) -> dict:
        t0 = time.time()
        deadline = t0 + float(req.get("budget_s", 22.0))
        query = req.get("query") or ""
        corpus = req.get("corpus") or ""
        url = req.get("url") or web.find_url(query)
        if self.llm_state == "loading":
            self.loaded.wait(timeout=max(0.0, deadline - time.time() - 8.0))
        idx = None
        if corpus and os.path.isdir(corpus) and service.has_files(corpus):
            idx = self.dir_index(corpus)
        if (idx is None or not idx.pages) and not url:
            cur = service.get_current()
            if cur.get("mode") == "dir" and cur.get("source") and os.path.isdir(cur["source"]):
                idx = self.dir_index(cur["source"])
            elif cur.get("mode") == "web" and cur.get("source"):
                url = cur["source"]
        question = web.strip_urls(query) or query       # a URL in the question is not a search term
        if (idx is None or not idx.pages) and url:
            budget = min(10.0, max(2.0, (deadline - time.time()) * 0.4))
            idx = self.web_index(url, question, budget=budget)
            if (idx is None or not idx.pages) and url.startswith("https://") and "://" not in query:
                idx = self.web_index("http://" + url[8:], question, budget=min(budget, 5.0))
        if (idx is None or not idx.pages) and os.environ.get("M4_WEB_SEARCH", "1") != "0":
            # No site was given at all: try the open web. With no network this fails fast.
            found = web.search_web(question, timeout=4.0)
            if found:
                idx = web.fetch_pages(found, budget_s=min(8.0, max(2.0, (deadline - time.time()) * 0.4)))
                log(f"web search: {len(found)} results, {len(idx.pages)} pages read")
        if idx is None or not idx.pages:
            log(f"no pages for query {query[:80]!r}")
            return dict(REFUSAL)
        prefer = ""
        if url and idx.mode == "web":
            prefer = url if url in idx.pages else web._canon(url)
        res = self.engine.answer(idx, question, deadline, prefer=prefer)
        if url and res.get("citations") and idx.mode == "web":
            # Report the start page exactly as it was given to us, not our normalised spelling of it.
            given = url.strip()
            res["citations"] = [given if c == web._canon(given) else c for c in res["citations"]]
        res["source_urls"] = list(res.get("citations") or [])
        log(f"Q {query[:90]!r} -> {res['answer']!r} {res['citations']} in {time.time() - t0:.1f}s")
        return res


def serve():
    service.ensure_dirs()
    if service.ping(timeout=1.0):
        log("another daemon is already serving; exiting")
        return
    try:
        os.unlink(service.SOCK)
    except OSError:
        pass
    d = Daemon()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(service.SOCK)
    srv.listen(16)
    log(f"listening on {service.SOCK} pid {os.getpid()}")
    threading.Thread(target=d.load_model, daemon=True).start()
    while True:
        conn, _ = srv.accept()
        try:
            conn.settimeout(10.0)
            buf = b""
            while not buf.endswith(b"\n"):
                part = conn.recv(65536)
                if not part:
                    break
                buf += part
            req = json.loads(buf.decode("utf-8"))
            try:
                resp = d.handle(req)
            except Exception as exc:
                log(f"request failed: {exc!r}")
                resp = dict(REFUSAL) if req.get("op") == "query" else {"ok": False, "error": repr(exc)}
            conn.settimeout(5.0)
            conn.sendall(json.dumps(resp, ensure_ascii=False).encode("utf-8") + b"\n")
        except Exception as exc:
            log(f"connection error: {exc!r}")
        finally:
            try:
                conn.close()
            except OSError:
                pass


if __name__ == "__main__":
    serve()
