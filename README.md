# Match 4 web retrieval agent

Entry for the AMD AI League on lablab.ai, Match 4: Intelligent Web Information Retrieval.

The agent reads a natural-language question, navigates a website (a saved copy, or live pages from
a start URL), and returns the one exact value asked for together with the page that proves it.
When the site does not contain the answer it returns an empty answer instead of guessing.

## Contract

The container follows the programme's published container rules (same shape as the Match 3 kit):

```bash
python3 /app/app.py --index /app/corpus                                   # once
python3 /app/app.py --corpus /app/corpus --query-id query_01 --query "…"   # one process per question
```

Output, `/app/output/query_01_output.json`:

```json
{"answer": "7.4.1", "citations": ["docs/advisories.html", "support/status-incidents.html"], "confidence": 0.9}
```

A refusal is `{"answer": "", "citations": [], "confidence": 0.0}`.

## How a question is answered

1. **Index** (`--index`): every page is parsed to text lines. Tables become `header: value` rows,
   JSON-LD and `mailto:`/`tel:` links are kept, hidden text is dropped. Links are resolved into a
   site graph and link text is credited to the page it points at. A BM25 index is built in plain Python.
   The model is loaded onto the GPU once and stays resident behind a unix socket.
2. **Retrieve**: BM25 over page chunks, then identifiers found in the top results (ticket ids,
   advisory numbers) are followed to the other pages that mention them.
3. **Extract**: Qwen3-4B-Instruct picks the exact value and quotes its evidence.
4. **Verify, in plain code**: the quote must be on the cited page and the value must be in it.
   Otherwise the agent refuses.
5. **Cite by necessity**: one page by default. A second page is cited only when it carries the
   identifier that links the question to the page holding the value.

## Image

Built on the mandated `rocm/pytorch:rocm10.0_ubuntu26.04_py3.14_pytorch_release_2.13.0` base, which
is left untouched. Three layers are appended: Python packages in `/opt/m4/site`, model weights in
`/models/llm`, and the agent in `/app`. Nothing is downloaded at evaluation time.

## Run the tests

```bash
python3 tests/make_site.py                                             # writes the fixture site
M4_NO_LLM=1 python3 tests/run_eval.py tests/site tests/site_questions.json   # plumbing only
```

Vantor Cloud and everything on the fixture site are invented.

## AI tool disclosure

Code, tests and documentation were written with substantial help from Anthropic's Claude via Claude Code.
Claude takes no part in answering questions at run time; the shipped model is Qwen3-4B-Instruct-2507.

## Licence

MIT. The shipped model weights are Apache-2.0 (Qwen/Qwen3-4B-Instruct-2507).
