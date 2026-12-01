#!/usr/bin/env python3
"""Score the agent on a corpus and a questions file (the Match 3 kit's sample-questions.json shape).

    python3 tests/run_eval.py CORPUS QUESTIONS.json            # in-process, fast to iterate
    python3 tests/run_eval.py CORPUS QUESTIONS.json --cli      # through app.py, the way the harness runs it

A question scores only when the answer and the exact citation set are both right.
"""
import json, os, re, subprocess, sys, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))


def loose(s):
    s = re.sub(r"(?i)\b(degrees?|celsius|seconds?|secs?|usd|dollars?|percent)\b", "", str(s))
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def right(got, q):
    exp = [q.get("expected_answer", "")] + list(q.get("answer_aliases", []))
    if not q.get("expected_answer"):
        return got == ""
    g = loose(got)
    return any(g == loose(e) for e in exp) or any(re.sub(r"[^a-z0-9]+", "", str(e).lower()) ==
                                                   re.sub(r"[^a-z0-9]+", "", got.lower()) for e in exp)


def main():
    corpus, qfile = sys.argv[1], sys.argv[2]
    cli = "--cli" in sys.argv
    only = [a.split("=", 1)[1] for a in sys.argv if a.startswith("--only=")]
    data = json.load(open(qfile, encoding="utf-8"))
    queries = data["queries"] if isinstance(data, dict) else data
    if cli:
        out_dir = os.environ.setdefault("M4_OUTPUT_DIR", "/tmp/m4_eval_out")
        t0 = time.time()
        subprocess.run([sys.executable, os.path.join(ROOT, "app", "app.py"), "--index", corpus], check=False)
        print(f"index pass {time.time() - t0:.1f}s")
    else:
        from m4.engine import Engine
        from m4.index import build_from_dir
        from m4.llm import load_backend
        idx = build_from_dir(corpus)
        print(f"{len(idx.pages)} pages, {len(idx.chunks)} chunks, {len(idx.failures)} unreadable")
        verbose = "-v" in sys.argv
        eng = Engine(llm=load_backend(log=print), log=print if verbose else None)
    score = 0
    slow = 0.0
    for i, q in enumerate(queries, 1):
        qid = f"query_{int(q.get('n', i)):02d}"
        if only and str(q.get("n", i)) not in only:
            continue
        t0 = time.time()
        if cli:
            subprocess.run([sys.executable, os.path.join(ROOT, "app", "app.py"), "--corpus", corpus,
                            "--query-id", qid, "--query", q["query"]], check=False, timeout=60)
            res = json.load(open(os.path.join(out_dir, qid + "_output.json"), encoding="utf-8"))
        else:
            res = eng.answer(idx, q["query"], time.time() + 22)
        dt = time.time() - t0
        slow = max(slow, dt)
        a_ok = right(res["answer"], q)
        c_ok = sorted(res["citations"]) == sorted(q.get("expected_citations", []))
        ok = a_ok and c_ok
        score += ok
        print(f"{'PASS' if ok else 'FAIL'} {qid} {dt:5.1f}s  {q['query'][:70]}")
        if not ok:
            print(f"       got  {res['answer']!r} {res['citations']}")
            print(f"       want {q.get('expected_answer')!r} {q.get('expected_citations')}")
    print(f"\nscore {score}/{len(queries) if not only else len(only)}   slowest {slow:.1f}s")


if __name__ == "__main__":
    main()
