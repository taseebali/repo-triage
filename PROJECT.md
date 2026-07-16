# Repo Triage Agent

An LLM agent that takes a GitHub issue (or PR) URL, investigates the target repository using
real tool calls (file search, grep, file read), and produces a structured triage report:
likely root cause, affected files, suggested fix approach, and a risk/confidence level.

This is a portfolio project. The goal is not just "call an LLM API" — it's to demonstrate an
**agent loop with tool use, and a measurable evaluation harness**, because that combination is
the specific skill gap this project is meant to close. Treat the eval harness and README as
first-class deliverables, not afterthoughts.

Target build time: one weekend (2 focused days). Keep scope tight — resist the urge to add
features not listed here until the core loop and eval both work end to end.

---

## 1. Goal / definition of done

A working system where:

1. A user submits a GitHub issue URL (or raw issue text + repo URL) via a FastAPI endpoint.
2. The agent plans, calls tools (search/grep/read files in the target repo), reasons over
   what it finds, and iterates until it has enough information.
3. The agent returns a structured JSON report:
   ```json
   {
     "likely_root_cause": "string",
     "affected_files": ["path/to/file.py", "..."],
     "suggested_fix_approach": "string",
     "confidence": "low | medium | high",
     "reasoning_trace": ["step 1 ...", "step 2 ..."]
   }
   ```
4. The whole thing runs in Docker with one command.
5. An eval script runs the agent against 10 real, already-resolved GitHub issues (where we
   know the actual merged fix) and reports: % where the agent identified the correct file(s),
   % where root cause diagnosis roughly matched the real fix, and average number of tool
   calls used.
6. A README documents the architecture, how to run it, and the eval results table.

If steps 1–4 work but the eval (step 5) doesn't, the project is incomplete — the eval is the
part that proves this is more than a demo.

---

## 2. Tech stack (use what's already known, don't introduce new tools mid-project)

- **Language:** Python 3.11+
- **API layer:** FastAPI
- **LLM:** Anthropic API (Claude), using the Messages API with tool use
  (`tools` parameter, tool_use / tool_result content blocks)
- **Repo access:** GitPython or plain `git clone --depth 1` via subprocess, into a temp dir
- **Search tools:** `ripgrep` (`rg`) for grep, `pathlib`/`os.walk` for file listing
- **Containerization:** Docker (single Dockerfile is enough; docker-compose optional if a
  second service, e.g. a queue, gets added later — not required for v1)
- **Testing/eval:** plain Python script, no need for a heavy eval framework for v1

Do not add a vector DB, a queue, or a frontend UI for v1. Keep the surface area small so it
actually ships this weekend. All of those are reasonable "v2" ideas to mention in the README's
"future work" section instead of building them.

---

## 3. Architecture

```
User (curl / simple client)
        |
        v
  FastAPI endpoint  POST /triage
        |
        v
  Agent Orchestrator (agent_loop.py)
        |
        |--- calls tool: list_files(path)
        |--- calls tool: search_code(query)      [ripgrep wrapper]
        |--- calls tool: read_file(path, range)
        |
        v
  Claude (Anthropic API) — plans, calls tools, reasons, stops when confident
        |
        v
  Structured JSON report  ->  returned to caller + logged to disk
```

Key design principle: the model should never receive the entire repo at once. It must
navigate it via tool calls, the same way a human engineer would open files one at a time.
This is what makes it a genuine "agent" rather than a single long-context prompt — and it's
also what keeps token costs sane on large repos.

---

## 4. Repository / file structure to create

```
repo-triage-agent/
├── README.md
├── Dockerfile
├── requirements.txt
├── .env.example
├── app/
│   ├── main.py              # FastAPI app, POST /triage endpoint
│   ├── agent_loop.py         # the core agent orchestration loop
│   ├── tools.py              # tool implementations: list_files, search_code, read_file
│   ├── github_client.py      # fetch issue text + clone/checkout target repo
│   └── schemas.py            # Pydantic models for request/response
├── eval/
│   ├── eval_set.json         # the 10 test cases (see section 6)
│   ├── run_eval.py           # runs the agent against eval_set.json, prints a results table
│   └── results.md            # generated output — the eval results table for the README
└── tests/
    └── test_tools.py         # unit tests for tools.py (list_files/search_code/read_file)
```

---

## 5. Step-by-step build plan

### Day 1 — core agent loop

1. **Scaffold the repo** with the structure above. Set up `requirements.txt`
   (`fastapi`, `uvicorn`, `anthropic`, `gitpython` or subprocess-based git, `pydantic`,
   `python-dotenv`).
2. **`github_client.py`**: given an issue URL, use the GitHub REST API (unauthenticated is
   fine for public repos, but support an optional `GITHUB_TOKEN` env var to avoid rate
   limits) to fetch the issue title + body. Given a repo URL, `git clone --depth 1` it into
   a temp directory and return the local path.
3. **`tools.py`**: implement three tools as plain Python functions, each with a clear
   docstring (these docstrings become the tool descriptions sent to Claude):
   - `list_files(path: str) -> list[str]` — list files/dirs under a path in the cloned repo,
     respecting a max depth to avoid dumping huge trees.
   - `search_code(query: str, file_glob: str = "*") -> list[dict]` — shells out to `rg` and
     returns matches with file path + line number + surrounding context.
   - `read_file(path: str, start_line: int = 1, end_line: int = 200) -> str` — reads a
     bounded slice of a file, never the whole repo at once.
   - All tools must be sandboxed to the cloned repo's temp directory — validate that
     resolved paths stay inside it before reading anything (basic path traversal guard).
4. **`agent_loop.py`**: implement the loop using Claude's tool-use API:
   - System prompt: explain the agent's job (triage this issue), available tools, and the
     required final JSON schema.
   - Loop: send messages -> if Claude requests a tool call, execute it and append the
     `tool_result` -> repeat -> stop when Claude returns a final text response matching the
     JSON schema, or after a max of ~8 tool calls (hard cap, to keep this bounded and cheap).
   - Parse and validate the final JSON against the Pydantic schema in `schemas.py`. If
     parsing fails, make one retry attempt asking the model to fix the format.
5. **`main.py`**: a single `POST /triage` endpoint accepting `{issue_url, repo_url}` (repo_url
   optional if inferable from the issue URL), calling the agent loop, returning the report.
6. Manually test end-to-end against 2–3 real GitHub issues before moving to Day 2.

### Day 2 — Docker, eval, polish

7. **Dockerfile**: install `git`, `ripgrep`, Python deps; expose the FastAPI port; run via
   `uvicorn`. Confirm `docker build` + `docker run` works with a mounted `.env` or env vars
   passed at runtime (never bake the API key into the image).
8. **Build the eval set** (`eval/eval_set.json`) — see section 6 below for exact format and
   how to source the 10 cases.
9. **`run_eval.py`**: loop over the eval set, call the running agent (either in-process or
   via HTTP against the running container), compare `affected_files` against the known
   ground-truth files, and compute:
   - File-match rate (did the agent name at least one of the actual fixed files)
   - Root-cause match (a rough human/LLM-judged yes/no per case is fine — don't over-engineer
     this into a second ML project)
   - Average tool calls per case
   Write the results to `eval/results.md` as a markdown table.
10. **README.md**: architecture diagram (ASCII is fine), setup/run instructions, example
    request/response, the eval results table, and a short "what I'd build next" section
    (e.g. vector search over the repo for large codebases, multi-turn clarifying questions,
    a small web UI).
11. Push to GitHub with clean commit history (a few meaningful commits, not one giant commit).

---

## 6. Eval set — how to build it (this is the part that proves the project)

Source 10 real, closed GitHub issues from small-to-medium public Python repos where:
- The issue clearly describes a bug (not a feature request).
- It was resolved by a merged PR you can look up, so you know the actual files changed.

Good sources: your own repos, or well-scoped issues from repos like `httpie/cli`,
`pallets/flask`, or similar mid-size, readable-codebase projects (avoid huge repos like
`transformers` for the eval set — the ground truth is harder to pin down and clone times get
slow). Do not use CVAT or Cognee for this eval set specifically — save your energy on those
repos for the actual open-source PR, keep this eval set separate and low-stakes.

Format for `eval/eval_set.json`:
```json
[
  {
    "id": "case-01",
    "repo_url": "https://github.com/owner/repo",
    "issue_url": "https://github.com/owner/repo/issues/123",
    "ground_truth_files": ["src/module/thing.py"],
    "ground_truth_summary": "one-sentence description of the real root cause / fix"
  }
]
```

Spend no more than ~1 hour assembling these 10 — this is meant to be a lightweight but real
benchmark, not a research dataset.

---

## 7. Guardrails / non-goals for v1

- No fine-tuning, no custom model training.
- No automatic PR creation or code writing — the agent **diagnoses**, it does not **fix**
  (auto-writing and submitting code changes is a reasonable "v2" idea to mention in the
  README, not to build now).
- No authentication/multi-user support — this is a personal portfolio tool.
- Keep the max tool-call cap enforced in code, not just in the prompt, so a runaway loop
  can't rack up API costs.

---

## 8. Definition of "shipped"

- [ ] `docker build && docker run` works from a clean clone with only `.env` filled in.
- [ ] `POST /triage` returns a valid structured report for a real issue URL.
- [ ] `eval/run_eval.py` runs against all 10 cases and produces `eval/results.md`.
- [ ] README includes the eval table and an example request/response.
- [ ] Pushed to a public GitHub repo with a real commit history.
