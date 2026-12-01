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

1. **Index** (`--index`): the model starts loading onto the GPU first, and stays resident behind a
   unix socket. Meanwhile every page is parsed to text lines. Tables become `header: value` rows,
   JSON-LD and `mailto:`/`tel:` links are kept, hidden text is dropped. Text printed inside images
   is read with a small OCR model; an image shown on one page becomes part of that page. PDF, DOCX,
   XLSX and CSV files are read too. Links are resolved into a site graph and link text is credited
   to the page it points at. A BM25 index is built in plain Python. One unreadable file never stops
   the walk.
2. **Retrieve**: BM25 over page chunks, then identifiers found in the top results (ticket ids,
   advisory numbers) are followed to the other pages that mention them.
3. **Extract**: Qwen3-4B-Instruct picks the exact value and quotes its evidence.
4. **Navigate when search fails**: if nothing usable came back, the model is shown the site map
   (page paths, titles, section headings), picks up to three pages, and those are read instead.
5. **Verify, in plain code**: the quote must be on the cited page and the value must be in it.
   A second, short model pass checks the value is for the thing the question names. Otherwise the
   agent refuses.
6. **Cite by necessity**: one page by default. A second page is cited only when it carries the
   identifier that links the question to the page holding the value.

## Image

`ghcr.io/amirshahzadhashmi7145/amd-match4-agent` (public, no login needed).

Built on the mandated `rocm/pytorch:rocm10.0_ubuntu26.04_py3.14_pytorch_release_2.13.0` base, which
is left untouched; the build checks that the base layers are identical. Three layers are appended:
Python packages in `/opt/m4/site`, model weights in `/models/llm`, and the agent in `/app`.
Nothing is downloaded at evaluation time. `CMD` is `sleep infinity`; there is no server and no port.

```bash
docker run -d --network none --name m4 ghcr.io/amirshahzadhashmi7145/amd-match4-agent:v3
docker cp ./site/. m4:/app/corpus
docker exec m4 python3 /app/app.py --index /app/corpus
docker exec m4 python3 /app/app.py --corpus /app/corpus --query-id query_01 --query "…"
docker exec m4 cat /app/output/query_01_output.json
```

## What has been measured, and what has not

| Check | Result |
|---|---|
| Fixture site, 21 questions (tables, chains, an archived page, refusals, text in an image) | 21/21 |
| Same site, 22 paraphrased questions | 21/22 |
| Match 3 kit sample corpus, 10 questions (PDF, DOCX, XLSX, CSV, logs, images, refusal) | 10/10 |
| Container flow on the real base image, `--network none --cap-drop DAC_OVERRIDE` | passes in CI |

The scores above were run on a laptop with the same model in a 4-bit build served by Ollama, not
on an AMD GPU. CI runs the container on a CPU runner, where the model is not used to answer.
`amd/notebook_check.sh` runs the full flow with the shipped weights on an AMD GPU.
The official Match 4 harness was not public when this was built; the contract is the programme's
shared container contract from the Match 3 kit.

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
