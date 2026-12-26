# Repo Triage Agent

[![CI](https://github.com/taseebali/repo-triage/actions/workflows/ci.yml/badge.svg)](https://github.com/taseebali/repo-triage/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)

**Paste a GitHub issue URL in, get a structured root-cause diagnosis out** — an LLM
agent that investigates the target repository with real tool calls (file listing,
ripgrep search, bounded file reads) and reports likely root cause, affected files, a
suggested fix approach, and a confidence level.

The point of this project is not "call an LLM API" — it is a genuine **agent loop with
tool use, plus a measurable evaluation harness**. The model never receives the whole
repository; it navigates it through tools the way an engineer would, and the eval script
scores its diagnoses against 10 real, already-fixed GitHub issues where the merged fix
is known.

|                                        |                                          |
|:--------------------------------------:|:---------------------------------------:|
| ![Triage form](docs/screenshots/triage-form.png) | ![Eval dashboard](docs/screenshots/eval-dashboard.png) |
| Live triage UI — watch the agent's tool calls as it investigates | Eval dashboard — 10 real GitHub issues, scored against the actual merged fix |

v1 (the core agent loop, Docker, and the eval harness) is documented below. v2 adds
backend hardening/eval rigor and a small web UI — see [v2scope.md](v2scope.md) for the
full scope and what was deliberately deferred.

## Contents

- [Architecture](#architecture)
- [Running it](#running-it)
- [Model provider](#model-provider)
- [Example request / response](#example-request--response)
- [Web UI and API surface](#web-ui-and-api-surface)
- [Evaluation](#evaluation)
- [Repository layout](#repository-layout)
- [License](#license)

## Architecture

```
Browser (/, /eval, /history)  ---\
curl / API client  ---------------+--> FastAPI            app/main.py
                                        |  POST /triage          (JSON, used by eval/API clients)
                                        |  POST /triage/stream   (SSE, drives the live trace UI)
                                        |  GET  /healthz, /api/eval/results, /api/reports*
                                        |
                                        |  fetch issue text (GitHub REST) + git clone --depth 1
                                        v                                  app/github_client.py
                                  Agent Orchestrator                      app/agent_loop.py
                                        |
                                        |--- tool: list_files(path, max_depth, offset)   \
                                        |--- tool: search_code(query, file_glob)          }  app/tools.py
                                        |--- tool: read_file(path, start, end)           /   (ripgrep-backed,
                                        v                                                     sandboxed)
                                  LLM (Anthropic Messages API, or OpenRouter's OpenAI-
                                        |   compatible API — see Model provider) — plans, calls
                                        |   tools, iterates, stops when confident (hard cap: 8
                                        |   tool calls, enforced in code; on_event callback
                                        |   feeds the SSE live-trace stream)
                                        v
                                  Structured JSON report -> returned to caller + logged to logs/
```

Key design decisions:

- **The model navigates, it doesn't ingest.** Tools return bounded slices (max 400
  lines per read — reports total length and whether it hit EOF so the model knows to
  page further — capped/paginated search and listing results), keeping token costs sane
  on large repos.
- **Sandboxed tools.** Every model-supplied path is resolved and verified to stay inside
  the cloned repo's temp directory (path-traversal guard, `.git` excluded).
- **Cost-bounded loop.** The 8-tool-call budget is enforced in code, not just in the
  prompt; once exhausted, further tool requests get an error result telling the model to
  produce its final report, and the response says whether the budget was hit
  (`budget_exhausted`) so a "ran out of budget" result isn't confused with a genuinely
  low-confidence one. Exact duplicate tool calls within a run are served from a cache
  instead of re-shelling out, without loosening the call-count budget.
- **Validated output.** The final response is parsed and validated against a Pydantic
  schema, with one format-repair retry if the model returns malformed JSON.
- **Resilient by default.** The Anthropic SDK's retry/backoff is used as-is (bumped to 4
  attempts) rather than reimplemented; `github_client.py` gets its own small retry for
  transient network/5xx failures (never for 4xx — a bad URL retrying won't help).
  `/triage` and `/triage/stream` share a `threading.Semaphore` concurrency cap
  (`MAX_CONCURRENT_TRIAGE`, default 3) so parallel requests can't pile up unbounded
  clones and API calls, and the container fails fast at startup if the active
  provider's API key is missing rather than on the first request.
- **Provider-agnostic agent loop.** `agent_loop.py` runs one tool-use loop (budget
  cap, dedupe cache, trace, format-retry) behind a small two-backend adapter — see
  [Model provider](#model-provider) below.

## Running it

### With Docker (recommended)

```bash
cp .env.example .env      # then fill in OPENROUTER_API_KEY (GITHUB_TOKEN optional)
docker build -t repo-triage-agent .
docker run --rm --env-file .env -p 8000:8000 repo-triage-agent
```

Then open `http://localhost:8000/` for the web UI (triage form with a live tool-call
trace), `/eval` for the eval dashboard, and `/history` for past runs.

### Locally

Requires Python 3.11+, `git`, and [ripgrep](https://github.com/BurntSushi/ripgrep) on PATH.

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt     # (bin/pip on Linux/macOS)
cp .env.example .env                              # fill in OPENROUTER_API_KEY
.venv/Scripts/uvicorn app.main:app --port 8000
```

## Model provider

`LLM_PROVIDER` selects which LLM backs the agent loop — set in `.env`, defaults to
`openrouter` so the app runs free by default:

| `LLM_PROVIDER` | Required env var | Model env var | Default model |
|---|---|---|---|
| `openrouter` (default) | `OPENROUTER_API_KEY` | `OPENROUTER_MODEL` | `openai/gpt-oss-20b:free` |
| `anthropic` | `ANTHROPIC_API_KEY` | `ANTHROPIC_MODEL` | `claude-opus-4-8` |

Both paths run the exact same tool-use loop, budget cap, dedupe cache, and trace
logic in `agent_loop.py` — only the wire format (how tool calls and results are
sent/parsed) differs, behind a small two-backend adapter, not a general N-provider
plugin system. There's no automatic fallback between them at request time — the
env var picks one path for the whole run, full stop.

**Default is OpenRouter** so the deployed app runs free of charge — `openai/gpt-oss-20b:free`
is OpenAI's own open-weight model, confirmed on its OpenRouter model page to
support function calling/tool use, the property this app's multi-turn loop
depends on. `LLM_PROVIDER=anthropic` remains available for local dev and is what
`eval/run_eval.py` always uses regardless of this setting (see [Evaluation](#evaluation)) —
Claude is markedly more reliable at the multi-round tool-use loop than a free
model, which is why the eval harness stays on it even though the deployed
default doesn't.

The container's startup check adapts automatically: it requires whichever API
key `LLM_PROVIDER` actually needs.

### Example request / response

```bash
curl -s http://localhost:8000/triage \
  -H "Content-Type: application/json" \
  -d '{"issue_url": "https://github.com/pallets/jinja/issues/1198"}'
```

```json
{
  "likely_root_cause": "Undefined/StrictUndefined does not implement __contains__, so `in` checks fall back to __iter__ and raise a bare TypeError instead of an UndefinedError.",
  "affected_files": ["src/jinja2/runtime.py"],
  "suggested_fix_approach": "Add a __contains__ method to the Undefined class that raises UndefinedError, mirroring the other dunder-method fail hooks.",
  "confidence": "high",
  "reasoning_trace": [
    "Searched for StrictUndefined to locate the Undefined class hierarchy",
    "Read the Undefined class in src/jinja2/runtime.py and found dunder fail hooks with no __contains__",
    "Confirmed `in` falls back to __iter__, matching the reported TypeError"
  ],
  "tool_calls_used": 4,
  "budget_exhausted": false,
  "input_tokens": 18342,
  "output_tokens": 611
}
```

(`repo_url` is optional — it is inferred from the issue URL. Everything from
`tool_calls_used` on is run metadata, not part of the diagnosis itself.)

For a live view of the agent working, `POST /triage/stream` with the same body returns
an SSE stream of `status` / `tool_call` / `tool_result` events, ending in `complete`
(full response, same shape as above) or `error` — this is what the `/` web page uses.

### Web UI and API surface

| Route | What it does |
|---|---|
| `GET /` | Triage form; submits to `/triage/stream` and renders the live trace + report card |
| `GET /eval` | Reads `eval/results.json` and renders the summary table, confidence calibration, and a per-case chart |
| `GET /history` | Lists past `/triage` runs from `logs/`, newest first; click to expand |
| `GET /healthz` | Liveness check |
| `GET /api/eval/results`, `GET /api/reports`, `GET /api/reports/{filename}` | Read-only JSON APIs backing the two dashboard pages |

## Evaluation

The eval set ([eval/eval_set.json](eval/eval_set.json)) contains 10 real, closed bug
issues from mid-size Python repos (httpie/cli, pallets/flask, pallets/click,
psf/requests, urllib3/urllib3, encode/httpcore). Every case's ground truth was verified
against the actual merged PR that closed the issue — each entry's `verification_note`
links to that PR and, where the repo has since reorganized its layout, both the
historical and current file paths are accepted.

Run it (needs `ANTHROPIC_API_KEY`):

```bash
python -m eval.run_eval                                    # full run, default model
python -m eval.run_eval --limit 3                           # first 3 cases only
python -m eval.run_eval --model claude-opus-4-8 --output eval/results-opus.md
python -m eval.run_eval --workers 1                          # disable parallelism
```

Cases run concurrently (`--workers`, default 4) and repos shared by multiple cases are
cloned once and reused. It writes:

- `eval/results.md` / `eval/results.json` — the metrics below, machine-readable JSON
  feeding the `/eval` dashboard.
- `eval/traces/<case-id>.json` — the full tool-call trace per case (not just the final
  report), for later inspection.

| Metric | Meaning |
|---|---|
| File-match rate | Agent named at least one file the real fix touched (basename-tolerant, since repos reorganize between the fix and current HEAD) |
| Root-cause match rate | LLM-judged yes/no against a rubric (same causal mechanism, not just similar wording); the judge's one-line justification is included per case |
| Confidence calibration | File-match / root-cause rates broken out by the agent's own `high`/`medium`/`low` confidence — checks whether that self-report is actually trustworthy |
| Avg tool calls / case, tokens, est. cost | Investigation cost per issue (pricing table in `run_eval.py` is approximate — check current rates before trusting it for budgeting) |

### Results

Full run of all 10 cases (model: `claude-haiku-4-5`, 4-way parallel, July 2026):

| Metric | Value |
|---|---|
| File-match rate | **90%** |
| Root-cause match rate | **40%** |
| Avg tool calls / case | **7.9** |
| Total tokens (in / out) | 373,323 / 19,214 |
| Est. total cost | $0.4693 |

**Confidence calibration** — does the agent's self-reported confidence predict correctness?

| Confidence | n | File-match rate | Root-cause match rate |
|---|---|---|---|
| high | 8 | 100% | 50% |
| medium | 2 | 50% | 0% |

High confidence does correlate with a better file-match rate here, but even "high"
confidence root-cause diagnoses are only right half the time — the self-reported
confidence is a weak signal for whether the *causal explanation* is correct, even
though it tracks whether the agent found the *right file*.

The root-cause rate (40%) is markedly stricter than the earlier v1 result (70%) on the
same kind of workload — that drop is the rubric judge working as designed (v2scope.md
item A2): the old judge accepted any diagnosis that sounded plausible for the reported
symptom, while the new one requires the same causal mechanism, not just a theory that
also happens to fit. Several cases show this clearly in the full diagnoses
([eval/results.md](eval/results.md)) — e.g. case-08 blamed an `http.client` header
issue where the real bug was in proxy-URL credential parsing: a plausible story for a
407 error, but not what the maintainers actually fixed.

Full per-case results, diagnoses, and judge justifications: [eval/results.md](eval/results.md).

## Repository layout

```
├── Dockerfile
├── requirements.txt
├── .env.example
├── LICENSE
├── v2scope.md                # v2 plan: what shipped, what was deliberately deferred
├── .github/workflows/ci.yml  # runs the test suite on push/PR
├── docs/screenshots/          # README images
├── app/
│   ├── main.py               # FastAPI app: /triage, /triage/stream (SSE), web UI, read-only APIs
│   ├── agent_loop.py         # core agent orchestration loop (tool-use protocol)
│   ├── tools.py               # list_files / search_code / read_file, sandboxed
│   ├── github_client.py      # issue fetch + shallow clone into temp dir, with retries
│   ├── schemas.py             # Pydantic request/response models
│   └── static/                 # web UI: index/eval/history pages, shared CSS/JS, no build step
├── eval/
│   ├── eval_set.json          # 10 verified test cases
│   ├── run_eval.py            # runs the agent over the eval set, writes results.md/.json
│   ├── results.md / results.json  # generated eval output
│   └── traces/                # generated per-case tool-call traces
└── tests/
    ├── test_tools.py          # unit tests for the tool layer
    ├── test_github_client.py  # unit tests for URL parsing + retry behavior (mocked)
    ├── test_agent_loop.py     # unit tests for the agent loop (mocked Anthropic client)
    └── test_main.py           # FastAPI integration tests (mocked agent/github layers)
```

Run the unit tests: `python -m unittest discover -s tests` (also runs in CI on every
push/PR — see `.github/workflows/ci.yml`).

## License

[MIT](LICENSE) — use it, fork it, learn from it.
