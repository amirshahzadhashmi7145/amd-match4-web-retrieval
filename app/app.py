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
REFUSAL = {"answer": "", "source_urls": [], "citations": [], "confidence": 0.0}


def write_output(query_id: str, result: dict, out_dir: str):
    """Match 4 format: /app/output/<find-id>_output.json with `answer` and `source_urls` (a list,
    even if empty). `citations` repeats the list under the name the Match 3 contract used."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(str(query_id))) or "query"
    answer = str(result.get("answer") or "")
    sources = [str(c) for c in (result.get("source_urls") or result.get("citations") or [])] if answer else []
    payload = {"answer": answer, "source_urls": sources, "citations": list(sources),
               "confidence": float(result.get("confidence") or 0.0) if answer else 0.0}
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


def _first_url(value) -> str:
    if isinstance(value, (list, tuple)):
        value = value[0] if value else ""
    return str(value or "")


def _item(item, default_id: str) -> dict:
    if isinstance(item, str):
        item = {"query": item}
    qid = (item.get("find_id") or item.get("find-id") or item.get("query_id") or item.get("query-id") or
           item.get("id") or item.get("qid") or item.get("task_id"))
    if qid is None and item.get("n") is not None:
        qid = f"query_{int(item['n']):02d}"
    return {"id": str(qid if qid is not None else default_id),
            "query": str(item.get("query") or item.get("question") or item.get("find") or item.get("prompt") or
                         item.get("request") or item.get("instruction") or item.get("task") or
                         item.get("goal") or item.get("description") or item.get("text") or ""),
            "url": _first_url(item.get("url") or item.get("start_url") or item.get("website") or
                              item.get("site") or item.get("target_url") or item.get("base_url") or
                              item.get("source_url") or item.get("link") or item.get("urls") or "")}


def load_query_file(path: str) -> list[dict]:
    """A question handed over as a file: JSON (one object, or a list / {"queries": [...]}) or
    plain text. A single question takes its id from the file name, as the earlier matches did."""
    stem = os.path.splitext(os.path.basename(path))[0]
    with open(path, encoding="utf-8", errors="replace") as fh:
        raw = fh.read()
    try:
        data = json.loads(raw)
    except ValueError:
        return [{"id": stem, "query": " ".join(raw.split()), "url": ""}]
    if isinstance(data, dict):
        many = data.get("queries") or data.get("questions") or data.get("tasks") or data.get("items")
        if not isinstance(many, list):
            return [_item(data, stem)]
        data = many
    if isinstance(data, str):
        return [{"id": stem, "query": data, "url": ""}]
    return [_item(x, f"query_{i:02d}") for i, x in enumerate(data, 1) if isinstance(x, (dict, str))]


def main() -> int:
    ap = argparse.ArgumentParser(add_help=True, allow_abbrev=False)
    ap.add_argument("--index", nargs="?", const="", default=None)
    ap.add_argument("--corpus", "--site-dir", "--site_dir", "--input-dir", "--pages", dest="corpus", default="")
    ap.add_argument("--find-id", "--find_id", "--query-id", "--query_id", "--id", "--qid", "--task-id",
                    dest="query_id", default="")
    ap.add_argument("--query", "--question", "--find", "--find-query", "--prompt", "--request", "--task",
                    "--instruction", "--goal", "-q", dest="query", default="")
    ap.add_argument("--url", "--start-url", "--start_url", "--website", "--site", "--input-url",
                    "--target-url", "--base-url", "--site-url", "--source-url", dest="url", default="")
    ap.add_argument("--input", "--input-file", "--input-query", "--input-question", "--input-find",
                    "--query-file", "--find-file", "--queries", "--tasks", "--finds", dest="batch", default="")
    ap.add_argument("--output-dir", "--output_dir", dest="out_dir", default=OUTPUT_DIR)
    ap.add_argument("--stdout", action="store_true")
    args, extra = ap.parse_known_args()

    # Flags we did not predict: sort their values by what they are rather than what they are called.
    loose: list[str] = []
    i = 0
    while i < len(extra):
        tok = extra[i]
        val = extra[i + 1] if tok.startswith("-") and i + 1 < len(extra) and not extra[i + 1].startswith("-") else None
        if tok.startswith("-") and "=" in tok:
            tok, val = tok.split("=", 1)
        elif val is not None:
            i += 1
        i += 1
        if not tok.startswith("-"):
            loose.append(tok)
            continue
        if val is None:
            continue
        name = tok.lower()
        if re.match(r"https?://", val, re.I) and not args.url:
            args.url = val
        elif os.path.isdir(val) and not args.corpus and "out" not in name:
            args.corpus = val
        elif os.path.isfile(val) and not args.batch:
            args.batch = val
        elif "id" in name.replace("-", "_").split("_") and not args.query_id:
            args.query_id = val
        elif not args.query and len(val.split()) >= 2:
            args.query = val

    if args.query and os.path.isfile(args.query) and not args.batch:
        args.batch, args.query = args.query, ""           # --query pointing at a file

    if args.index is not None:
        do_index(args.index or args.corpus or args.url)
        if not (args.query or args.batch):
            return 0

    if args.batch:
        try:
            items = load_query_file(args.batch)
        except Exception as exc:
            print(f"could not read {args.batch}: {exc!r}", file=sys.stderr)
            items = []
        single = len(items) == 1
        for item in items:
            qid = args.query_id if (single and args.query_id) else item["id"]
            res = do_query(qid, item["query"], args.corpus, item["url"] or args.url,
                           args.out_dir, T0 if single else time.time())
            if args.stdout:
                print(json.dumps({"id": qid, **res}, ensure_ascii=False))
        if items:
            return 0

    query = args.query or " ".join(loose)
    query_id = args.query_id or "query"
    if not query:
        write_output(query_id, REFUSAL, args.out_dir)
        print("no question given; wrote a refusal", file=sys.stderr)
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
