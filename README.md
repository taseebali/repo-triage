# Repo Triage Agent

An LLM agent that takes a GitHub issue URL, investigates the target repository with real
tool calls (file listing, ripgrep search, bounded file reads), and produces a structured
triage report: likely root cause, affected files, suggested fix approach, and a
confidence level.

The point of this project is not "call an LLM API" — it is a genuine **agent loop with
tool use, plus a measurable evaluation harness**. The model never receives the whole
repository; it navigates it through tools the way an engineer would, and the eval script
scores its diagnoses against 10 real, already-fixed GitHub issues where the merged fix
is known.

## Architecture

```
User (curl / simple client)
        |
        v
  FastAPI endpoint  POST /triage          app/main.py
        |
        |  fetch issue text (GitHub REST) + git clone --depth 1 into a temp dir
        v                                  app/github_client.py
  Agent Orchestrator                       app/agent_loop.py
        |
        |--- tool: list_files(path, max_depth)     \
        |--- tool: search_code(query, file_glob)    }  app/tools.py (ripgrep-backed,
        |--- tool: read_file(path, start, end)     /   sandboxed to the cloned repo)
        v
  Claude (Anthropic Messages API, tool use) — plans, calls tools, iterates,
        |   stops when confident (hard cap: 8 tool calls, enforced in code)
        v
  Structured JSON report -> returned to caller + logged to logs/
```

Key design decisions:

- **The model navigates, it doesn't ingest.** Tools return bounded slices (max 400
  lines per read, capped search results, depth-limited listings), keeping token costs
  sane on large repos.
- **Sandboxed tools.** Every model-supplied path is resolved and verified to stay inside
  the cloned repo's temp directory (path-traversal guard, `.git` excluded).
- **Cost-bounded loop.** The 8-tool-call budget is enforced in code, not just in the
  prompt; once exhausted, further tool requests get an error result telling the model to
  produce its final report.
- **Validated output.** The final response is parsed and validated against a Pydantic
  schema, with one format-repair retry if the model returns malformed JSON.

## Running it

### With Docker (recommended)

```bash
cp .env.example .env      # then fill in ANTHROPIC_API_KEY (GITHUB_TOKEN optional)
docker build -t repo-triage-agent .
docker run --rm --env-file .env -p 8000:8000 repo-triage-agent
```

### Locally

Requires Python 3.11+, `git`, and [ripgrep](https://github.com/BurntSushi/ripgrep) on PATH.

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt     # (bin/pip on Linux/macOS)
cp .env.example .env                              # fill in ANTHROPIC_API_KEY
.venv/Scripts/uvicorn app.main:app --port 8000
```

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
  "tool_calls_used": 4
}
```

(`repo_url` is optional — it is inferred from the issue URL. `tool_calls_used` is run
metadata used by the eval harness.)

## Evaluation

The eval set ([eval/eval_set.json](eval/eval_set.json)) contains 10 real, closed bug
issues from mid-size Python repos (httpie/cli, pallets/flask, pallets/click,
psf/requests, pallets/jinja). Every case's ground truth was verified against the merged
PR that closed the issue — each entry's `verification_note` links to that PR.

Run it (needs `ANTHROPIC_API_KEY`; runs the agent in-process against all 10 cases):

```bash
python -m eval.run_eval
```

It writes [eval/results.md](eval/results.md) with:

| Metric | Meaning |
|---|---|
| File-match rate | Agent named at least one file the real fix touched (basename-tolerant, since repos reorganize between the fix and current HEAD) |
| Root-cause match rate | LLM-judged yes/no: does the diagnosis match the known root cause? |
| Avg tool calls / case | Investigation cost per issue |

### Results

Full run of all 10 cases (model: `claude-haiku-4-5`, tool-call cap 8, July 2026):

| Metric | Value |
|---|---|
| File-match rate | **90%** |
| Root-cause match rate | **70%** |
| Avg tool calls / case | **7.4** |

| Case | File match | Root cause | Tool calls | Confidence | Time (s) |
|---|---|---|---|---|---|
| case-01 (httpie #1285) | ❌ | ✅ | 8 | medium | 21.5 |
| case-02 (flask #4295) | ✅ | ❌ | 8 | high | 23.8 |
| case-03 (flask #3776) | ✅ | ✅ | 8 | high | 18.1 |
| case-04 (flask #2267) | ✅ | ❌ | 8 | medium | 23.6 |
| case-05 (click #3502) | ✅ | ✅ | 8 | high | 24.0 |
| case-06 (click #3487) | ✅ | ✅ | 7 | medium | 25.9 |
| case-07 (click #3458) | ✅ | ✅ | 8 | high | 23.2 |
| case-08 (requests #6027) | ✅ | ❌ | 8 | medium | 15.5 |
| case-09 (jinja #843) | ✅ | ✅ | 5 | high | 16.8 |
| case-10 (jinja #1198) | ✅ | ✅ | 6 | high | 20.1 |

Full per-case diagnoses: [eval/results.md](eval/results.md). Notable: on the two
oldest cases the repo has evolved since the fix — the agent analyzes current HEAD,
so e.g. on case-06 it correctly observed the bug is already fixed in the current
code. Root-cause misses were judged against the known fix; the agent's alternate
hypotheses were plausible but not what the maintainers actually changed.

## Repository layout

```
├── Dockerfile
├── requirements.txt
├── .env.example
├── app/
│   ├── main.py              # FastAPI app, POST /triage endpoint
│   ├── agent_loop.py        # core agent orchestration loop (tool-use protocol)
│   ├── tools.py             # list_files / search_code / read_file, sandboxed
│   ├── github_client.py     # issue fetch + shallow clone into temp dir
│   └── schemas.py           # Pydantic request/response models
├── eval/
│   ├── eval_set.json        # 10 verified test cases
│   ├── run_eval.py          # runs the agent over the eval set, writes results.md
│   └── results.md           # generated eval results table
└── tests/
    └── test_tools.py        # unit tests for the tool layer (stdlib unittest)
```

Run the unit tests: `python -m unittest discover -s tests`

## What I'd build next

- **Vector search over the repo** for very large codebases where ripgrep keyword search
  needs too many iterations to localize the fault.
- **Multi-turn clarifying questions** when the issue text is ambiguous or missing
  reproduction steps.
- **Auto-generated fix drafts** — the agent currently diagnoses only; a v2 could propose
  a patch and open a draft PR.
- **A small web UI** for pasting an issue URL and watching the tool-call trace live.
