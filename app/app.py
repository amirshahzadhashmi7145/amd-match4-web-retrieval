#!/usr/bin/env python3
"""AMD AI League, Match 4: Intelligent Web Information Retrieval.

Follows the programme's container contract (same shape as the published Match 3 kit):

    python3 /app/app.py --index /app/corpus                       # once: index the site, start the model
    python3 /app/app.py --corpus /app/corpus --query-id query_01 --query "..."   # one process per question

and writes /app/output/<query-id>_output.json:

    {"answer": "<value only>", "citations": ["<page>"], "confidence": 0.9}

A refusal is {"answer": "", "citations": [], "confidence": 0.0}. That file is written before any
work starts, so a crash or a kill can never leave a missing or half-written output.

A start URL is accepted too (--url, or a URL inside the question): the site is then crawled over
HTTP and citations are URLs. This process never imports torch; the model lives in m4/daemon.py.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

T0 = time.time()
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from m4 import service                      # noqa: E402

OUTPUT_DIR = os.environ.get("M4_OUTPUT_DIR", "/app/output")
QUERY_BUDGET_S = float(os.environ.get("M4_DEADLINE_S", "25"))      # the harness allows 30
INDEX_WAIT_S = float(os.environ.get("M4_INDEX_WAIT_S", "480"))     # startup budget is 600
REFUSAL = {"answer": "", "citations": [], "confidence": 0.0}


def write_output(query_id: str, result: dict, out_dir: str):
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(str(query_id))) or "query"
    payload = {"answer": str(result.get("answer") or ""),
               "citations": [str(c) for c in (result.get("citations") or [])],
               "confidence": float(result.get("confidence") or 0.0)}
    if not payload["answer"] or not payload["citations"]:
        payload = dict(REFUSAL)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, safe + "_output.json")
    tmp = path + f".{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False))
    os.replace(tmp, path)
    return payload


def do_index(source: str) -> int:
    """Index the site and bring the model up. Never raises: a bad file must not cost the run."""
    service.ensure_dirs()
    source = source or service.DEFAULT_CORPUS
    is_url = bool(re.match(r"https?://", source, re.I))
    proc = None
    try:                                    # start loading the model first; indexing runs meanwhile
        if not service.ping():
            proc = service.spawn_daemon()
    except Exception as exc:
        service.log_line("app.log", f"daemon start failed: {exc!r}")
    try:
        if is_url:
            from m4 import web
            idx = web.crawl(source, max_pages=3000, budget_s=min(240.0, INDEX_WAIT_S / 2))
            if idx.pages:
                idx.save(service.web_index_path(source))
            service.set_current(source, "web")
        else:
            idx = service.build_dir_index(source)
            service.set_current(os.path.abspath(source), "dir")
        service.log_line("app.log", f"indexed {source}: {len(idx.pages)} pages, "
                                    f"{len(idx.failures)} unreadable, {time.time() - T0:.1f}s")
        print(f"indexed {len(idx.pages)} pages ({len(idx.failures)} unreadable) from {source}")
    except Exception as exc:
        service.log_line("app.log", f"index failed: {exc!r}")
        print(f"index error: {exc!r}", file=sys.stderr)
    try:
        state = service.wait_ready(max(5.0, INDEX_WAIT_S - (time.time() - T0)), proc)
        if state and not is_url and os.path.isdir(source):
            service.request({"op": "load", "corpus": os.path.abspath(source)}, timeout=120)
        print(f"model service: {state}")
        service.log_line("app.log", f"model service: {state}")
    except Exception as exc:
        service.log_line("app.log", f"model service check failed: {exc!r}")
        print(f"model service error: {exc!r}", file=sys.stderr)
    return 0


def local_answer(query: str, corpus: str) -> dict:
    """Fallback when the daemon cannot be reached: retrieval plus a plain-code extractor."""
    from m4.engine import Engine
    src = corpus if corpus and os.path.isdir(corpus) else service.get_current().get("source", "")
    if not src or not os.path.isdir(src):
        return dict(REFUSAL)
    idx = service.load_dir_index(src)
    return Engine(llm=None).answer(idx, query, T0 + QUERY_BUDGET_S - 2)


def do_query(query_id: str, query: str, corpus: str, url: str, out_dir: str, t_start: float) -> dict:
    write_output(query_id, REFUSAL, out_dir)            # a valid file exists from the first instant
    if corpus and not re.match(r"https?://", corpus, re.I):
        corpus = os.path.abspath(corpus)                # the daemon has a different working directory
    elif corpus:
        url, corpus = url or corpus, ""                 # a URL passed as the corpus is a start URL
    result = dict(REFUSAL)
    try:
        left = QUERY_BUDGET_S - (time.time() - t_start)
        try:
            result = service.request({"op": "query", "query": query, "corpus": corpus, "url": url,
                                      "budget_s": max(3.0, left - 3.0)}, timeout=max(4.0, left - 1.0))
        except Exception as exc:
            service.log_line("app.log", f"query {query_id}: daemon unavailable ({exc!r})")
            if isinstance(exc, (FileNotFoundError, ConnectionRefusedError)):
                # No resident service (the index pass never ran, or it died). Start one and give it
                # a few seconds; it answers without the model if the model is not up in time.
                try:
                    service.spawn_daemon()
                    t_wait = time.time() + min(8.0, max(0.0, QUERY_BUDGET_S - (time.time() - t_start) - 8.0))
                    while time.time() < t_wait and not service.ping(timeout=0.5):
                        time.sleep(0.25)
                    left = QUERY_BUDGET_S - (time.time() - t_start)
                    result = service.request({"op": "query", "query": query, "corpus": corpus, "url": url,
                                              "budget_s": max(3.0, left - 3.0)}, timeout=max(4.0, left - 1.0))
                    return write_output(query_id, result, out_dir)
                except Exception as exc2:
                    service.log_line("app.log", f"query {query_id}: cold start failed ({exc2!r})")
            if QUERY_BUDGET_S - (time.time() - t_start) > 1.0:
                result = local_answer(query, corpus)    # retrieval and plain code, no model
    except Exception as exc:
        service.log_line("app.log", f"query {query_id} failed: {exc!r}")
        result = dict(REFUSAL)
    return write_output(query_id, result, out_dir)


def load_batch(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        data = data.get("queries") or data.get("questions") or data.get("tasks") or data.get("items") or []
    out = []
    for i, item in enumerate(data, 1):
        if isinstance(item, str):
            item = {"query": item}
        if not isinstance(item, dict):
            continue
        qid = item.get("query_id") or item.get("id") or item.get("qid") or item.get("task_id")
        if qid is None:
            qid = f"query_{int(item.get('n', i)):02d}"
        out.append({"id": str(qid),
                    "query": str(item.get("query") or item.get("question") or item.get("prompt") or ""),
                    "url": str(item.get("url") or item.get("start_url") or item.get("website") or "")})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True, allow_abbrev=False)
    ap.add_argument("--index", nargs="?", const="", default=None)
    ap.add_argument("--corpus", "--site-dir", "--site_dir", dest="corpus", default="")
    ap.add_argument("--query-id", "--query_id", "--id", "--qid", "--task-id", dest="query_id", default="")
    ap.add_argument("--query", "--question", "-q", dest="query", default="")
    ap.add_argument("--url", "--start-url", "--start_url", "--website", "--site", dest="url", default="")
    ap.add_argument("--input", "--input-file", "--queries", "--tasks", dest="batch", default="")
    ap.add_argument("--output-dir", "--output_dir", dest="out_dir", default=OUTPUT_DIR)
    ap.add_argument("--stdout", action="store_true")
    args, extra = ap.parse_known_args()

    if args.index is not None:
        do_index(args.index or args.corpus or args.url)
        if not (args.query or args.batch):
            return 0

    if args.batch:
        try:
            items = load_batch(args.batch)
        except Exception as exc:
            print(f"could not read {args.batch}: {exc!r}", file=sys.stderr)
            return 0
        for item in items:
            res = do_query(item["id"], item["query"], args.corpus, item["url"] or args.url,
                           args.out_dir, time.time())
            if args.stdout:
                print(json.dumps({"id": item["id"], **res}, ensure_ascii=False))
        return 0

    query = args.query or " ".join(x for x in extra if not x.startswith("-"))
    query_id = args.query_id or "query"
    if not query:
        write_output(query_id, REFUSAL, args.out_dir)
        print("no --query given; wrote a refusal", file=sys.stderr)
        return 0
    res = do_query(query_id, query, args.corpus, args.url, args.out_dir, T0)
    if args.stdout:
        print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        code = main()
    except SystemExit:
        raise
    except Exception as exc:                            # last line of defence: never a traceback exit
        print(f"fatal: {exc!r}", file=sys.stderr)
        code = 0
    sys.exit(code)
