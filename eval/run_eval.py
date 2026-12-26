"""Run the triage agent against eval/eval_set.json and write eval/results.md
(+ eval/results.json, + a full tool-trace per case under eval/traces/).

Metrics (PROJECT.md section 5, step 9 — extended per v2scope.md Phase 1A):
- File-match rate: did the agent name at least one of the actual fixed files?
- Root-cause match: LLM-judged yes/no per case, with a one-line justification.
- Confidence calibration: does "high" confidence actually correlate with
  being right? (accuracy broken out by confidence bucket)
- Avg tool calls per case, and approximate token/cost usage.

Follows the same LLM_PROVIDER switch as the rest of the app (app/agent_loop.py):
"openrouter" (default, free) or "anthropic" — both the agent under test and the
grading judge use whichever provider is configured, so `LLM_PROVIDER=anthropic`
in .env is all it takes to benchmark Claude instead.

Usage (from the repo root, with the active provider's API key in .env):
    python -m eval.run_eval                       # full run, all usable cases
    python -m eval.run_eval --limit 3              # only the first N cases
    python -m eval.run_eval --model claude-opus-4-8 --output eval/results-opus.md
    python -m eval.run_eval --workers 1             # disable parallelism
"""

import argparse
import concurrent.futures
import json
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.agent_loop import AgentError, AgentRunResult, run_triage  # noqa: E402
from app.github_client import GitHubError, cleanup_repo, clone_repo, fetch_issue  # noqa: E402

EVAL_SET = Path(__file__).parent / "eval_set.json"
TRACES_DIR = Path(__file__).parent / "traces"
DEFAULT_ANTHROPIC_MODEL = "claude-opus-4-8"
DEFAULT_OPENROUTER_MODEL = "openai/gpt-oss-20b:free"

# Approximate, may go stale — check platform.claude.com/docs/en/pricing for
# current rates. $ per million tokens, (input, output). Matched by prefix
# since dated/suffixed model ids (e.g. claude-haiku-4-5-20251001) still
# start with the bare alias. Only covers Anthropic models — OpenRouter hosts
# hundreds of models at varying rates; ":free"-suffixed ones (the default)
# are genuinely $0, anything else on OpenRouter reports as $0 here too since
# there's no single pricing source for it (not a real cost, just unpriced).
PRICING = {
    "claude-fable-5": (10.00, 50.00),
    "claude-mythos-5": (10.00, 50.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-opus-4-7": (5.00, 25.00),
    "claude-opus-4-6": (5.00, 25.00),
    "claude-sonnet-5": (3.00, 15.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
}


def case_is_usable(case: dict) -> bool:
    return (
        case.get("repo_url", "").startswith("https://")
        and case.get("issue_url", "").startswith("https://")
        and bool(case.get("ground_truth_files"))
        and all(
            f not in ("REPLACE_ME", "CONFIRM_VIA_LINKED_PR")
            for f in case["ground_truth_files"]
        )
    )


def normalize(path: str) -> str:
    return path.strip().lstrip("./").replace("\\", "/").lower()


def files_match(agent_files: list[str], truth_files: list[str]) -> bool:
    """True if the agent named at least one ground-truth file.

    Paths are compared exactly and by basename (repos occasionally reorganize
    between the fix and the current HEAD the agent explores).
    """
    agent_norm = {normalize(f) for f in agent_files}
    agent_bases = {p.rsplit("/", 1)[-1] for p in agent_norm}
    for truth in truth_files:
        t = normalize(truth)
        if t in agent_norm or t.rsplit("/", 1)[-1] in agent_bases:
            return True
    return False


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    for prefix, (in_rate, out_rate) in PRICING.items():
        if model.startswith(prefix):
            return (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000
    return 0.0


_JUDGE_SYSTEM_PROMPT = (
    "You grade a bug-triage agent's root-cause diagnosis against a known "
    "ground truth. Judge on the causal mechanism, not surface wording: "
    "the agent's diagnosis counts as correct only if it identifies "
    "essentially the same underlying cause (the same broken behavior "
    "and, where relevant, the same reason it's broken) — a plausible "
    "but different theory does NOT count, even if it also fits the "
    "reported symptom.\n\n"
    "Reply with exactly two lines:\n"
    "Line 1: the single word YES or NO, nothing else on that line.\n"
    "Line 2: one sentence, in your own words, explaining your verdict — "
    "name the specific mechanism that matches or differs. Do not repeat "
    "these instructions or output a placeholder; write the actual sentence."
)


def _judge_complete(provider: str, model: str, user_content: str) -> str:
    """One-shot completion call for the judge — no tools, just a short verdict.
    Follows the same LLM_PROVIDER split as agent_loop.py's backends.
    """
    if provider == "anthropic":
        import anthropic

        client = anthropic.Anthropic()
        response = client.messages.create(
            model=model, max_tokens=120, system=_JUDGE_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_content}],
        )
        return "".join(b.text for b in response.content if b.type == "text").strip()

    if provider == "openrouter":
        import openai

        client = openai.OpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=os.environ.get("OPENROUTER_API_KEY"),
            default_headers={"X-Title": "Repo Triage Agent"},
        )
        response = client.chat.completions.create(
            model=model, max_tokens=120,
            messages=[
                {"role": "system", "content": _JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
        )
        return (response.choices[0].message.content or "").strip()

    raise ValueError(f"unknown LLM_PROVIDER {provider!r}")


def judge_root_cause(
    provider: str, judge_model: str, truth_summary: str, agent_root_cause: str
) -> tuple[bool, str]:
    """Rubric-based judge call: does the diagnosis match the same causal
    mechanism as the ground truth, not just similar-sounding wording?
    Returns (verdict, one-line justification) so judgments are auditable.
    """
    text = _judge_complete(
        provider, judge_model,
        f"Ground truth: {truth_summary}\n\nAgent diagnosis: {agent_root_cause}",
    )
    lines = text.splitlines()
    verdict = lines[0].strip().upper().startswith("YES") if lines else False
    justification = lines[1].strip() if len(lines) > 1 else ""
    return verdict, justification


def run_case(case: dict, repo_path: str, provider: str, model: str, judge_model: str) -> dict:
    issue = fetch_issue(case["issue_url"])
    start = time.time()
    result: AgentRunResult = run_triage(
        issue_title=issue["title"],
        issue_body=issue["body"],
        repo_path=repo_path,
    )
    elapsed = round(time.time() - start, 1)

    file_ok = files_match(result.report.affected_files, case["ground_truth_files"])
    cause_ok, cause_reason = judge_root_cause(
        provider, judge_model, case["ground_truth_summary"], result.report.likely_root_cause
    )
    cost = estimate_cost(model, result.input_tokens, result.output_tokens)

    _write_trace(case["id"], case, result)

    return {
        "id": case["id"],
        "status": "ok",
        "file_match": file_ok,
        "root_cause_match": cause_ok,
        "root_cause_judge_reason": cause_reason,
        "tool_calls": result.tool_calls_used,
        "budget_exhausted": result.budget_exhausted,
        "confidence": result.report.confidence,
        "agent_files": result.report.affected_files,
        "agent_root_cause": result.report.likely_root_cause,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "est_cost_usd": round(cost, 4),
        "seconds": elapsed,
    }


def _write_trace(case_id: str, case: dict, result: AgentRunResult) -> None:
    TRACES_DIR.mkdir(exist_ok=True)
    payload = {
        "case_id": case_id,
        "issue_url": case["issue_url"],
        "report": result.report.model_dump(),
        "tool_calls_used": result.tool_calls_used,
        "budget_exhausted": result.budget_exhausted,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "tool_trace": [
            {
                "tool": t.tool,
                "input": t.input,
                "output_preview": t.output_preview,
                "is_error": t.is_error,
                "cached": t.cached,
            }
            for t in result.tool_trace
        ],
    }
    (TRACES_DIR / f"{case_id}.json").write_text(
        json.dumps(payload, indent=2), encoding="utf-8"
    )


def _clone_shared_repos(cases: list[dict]) -> dict[str, str]:
    """Clone each unique repo_url once; cases sharing a repo share the clone."""
    repo_urls = sorted({c["repo_url"] for c in cases})
    clones: dict[str, str] = {}
    for url in repo_urls:
        print(f"cloning {url} ...")
        clones[url] = clone_repo(url)
    return clones


def confidence_calibration(ok_rows: list[dict]) -> list[dict]:
    buckets: dict[str, list[dict]] = {"high": [], "medium": [], "low": []}
    for r in ok_rows:
        buckets.setdefault(r["confidence"], []).append(r)
    out = []
    for level in ("high", "medium", "low"):
        rows = buckets.get(level, [])
        n = len(rows)
        if n == 0:
            continue
        out.append(
            {
                "confidence": level,
                "n": n,
                "file_match_rate": sum(r["file_match"] for r in rows) / n,
                "root_cause_match_rate": sum(r["root_cause_match"] for r in rows) / n,
            }
        )
    return out


def write_results(
    rows: list[dict], skipped: list[str], provider: str, model: str, output_md: Path, output_json: Path
) -> None:
    ok_rows = [r for r in rows if r["status"] == "ok"]
    n = len(ok_rows)
    file_rate = sum(r["file_match"] for r in ok_rows) / n if n else 0.0
    cause_rate = sum(r["root_cause_match"] for r in ok_rows) / n if n else 0.0
    avg_calls = sum(r["tool_calls"] for r in ok_rows) / n if n else 0.0
    total_cost = sum(r["est_cost_usd"] for r in ok_rows)
    total_in = sum(r["input_tokens"] for r in ok_rows)
    total_out = sum(r["output_tokens"] for r in ok_rows)
    calibration = confidence_calibration(ok_rows)

    summary = {
        "provider": provider,
        "model": model,
        "cases_run": n,
        "cases_skipped": skipped,
        "file_match_rate": file_rate,
        "root_cause_match_rate": cause_rate,
        "avg_tool_calls": avg_calls,
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_est_cost_usd": round(total_cost, 4),
        "confidence_calibration": calibration,
        "cases": rows,
    }
    output_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    lines = [
        "# Eval results",
        "",
        f"Provider: **{provider}** — Model: **{model}**",
        "",
        f"Cases run: **{n}** (skipped/incomplete: {len(skipped)}"
        + (f" — {', '.join(skipped)}" if skipped else "")
        + ")",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| File-match rate | {file_rate:.0%} |",
        f"| Root-cause match rate | {cause_rate:.0%} |",
        f"| Avg tool calls / case | {avg_calls:.1f} |",
        f"| Total tokens (in / out) | {total_in:,} / {total_out:,} |",
        f"| Est. total cost | ${total_cost:.4f} |",
        "",
        "## Confidence calibration",
        "",
        "Does the agent's self-reported confidence actually predict correctness?",
        "",
        "| Confidence | n | File-match rate | Root-cause match rate |",
        "|---|---|---|---|",
    ]
    for c in calibration:
        lines.append(
            f"| {c['confidence']} | {c['n']} | {c['file_match_rate']:.0%} | "
            f"{c['root_cause_match_rate']:.0%} |"
        )
    if not calibration:
        lines.append("| (no completed cases) | — | — | — |")

    lines += [
        "",
        "## Per-case results",
        "",
        "| Case | File match | Root cause | Tool calls | Budget hit | Confidence | Tokens (in/out) | Cost | Time (s) |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        if r["status"] == "ok":
            lines.append(
                f"| {r['id']} | {'✅' if r['file_match'] else '❌'} "
                f"| {'✅' if r['root_cause_match'] else '❌'} "
                f"| {r['tool_calls']} | {'⚠️' if r['budget_exhausted'] else ''} "
                f"| {r['confidence']} | {r['input_tokens']}/{r['output_tokens']} "
                f"| ${r['est_cost_usd']:.4f} | {r['seconds']} |"
            )
        else:
            lines.append(f"| {r['id']} | error | — | — | — | — | — | — | — |")
    lines += [
        "",
        "## Agent diagnoses",
        "",
    ]
    for r in rows:
        if r["status"] == "ok":
            lines.append(f"- **{r['id']}**: {r['agent_root_cause']}")
            lines.append(f"  - files: `{', '.join(r['agent_files']) or '(none)'}`")
            lines.append(
                f"  - judge ({'✅' if r['root_cause_match'] else '❌'}): "
                f"{r['root_cause_judge_reason'] or '(no justification returned)'}"
            )
        else:
            lines.append(f"- **{r['id']}**: run failed — {r.get('error', 'unknown')}")
    output_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nWrote {output_md}")
    print(f"Wrote {output_json}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None, help="run only the first N usable cases")
    parser.add_argument(
        "--model", default=None,
        help="override the active provider's model env var for this run (agent + judge)",
    )
    parser.add_argument(
        "--output", type=Path, default=None,
        help="results.md path (default: eval/results.md, or eval/results-<model>.md if --model given)",
    )
    parser.add_argument(
        "--workers", type=int, default=4,
        help="max concurrent cases (default 4; use 1 to disable parallelism)",
    )
    args = parser.parse_args()

    provider = os.environ.get("LLM_PROVIDER", "openrouter").strip().lower()
    if provider == "anthropic":
        model_env, key_env, default_model = "ANTHROPIC_MODEL", "ANTHROPIC_API_KEY", DEFAULT_ANTHROPIC_MODEL
    elif provider == "openrouter":
        model_env, key_env, default_model = "OPENROUTER_MODEL", "OPENROUTER_API_KEY", DEFAULT_OPENROUTER_MODEL
    else:
        sys.exit(f"unknown LLM_PROVIDER {provider!r} (expected 'anthropic' or 'openrouter')")

    os.environ["LLM_PROVIDER"] = provider  # pin it for the worker threads below
    if not os.environ.get(key_env):
        sys.exit(f"LLM_PROVIDER={provider!r} but {key_env} is not set (put it in .env). Aborting.")

    if args.model:
        os.environ[model_env] = args.model
    model = os.environ.get(model_env, default_model)
    judge_model = model

    if args.output:
        output_md = args.output
    elif args.model:
        slug = args.model.replace("/", "-")
        output_md = Path(__file__).parent / f"results-{slug}.md"
    else:
        output_md = Path(__file__).parent / "results.md"
    output_json = output_md.with_suffix(".json")

    cases = json.loads(EVAL_SET.read_text(encoding="utf-8"))
    usable = [c for c in cases if case_is_usable(c)]
    skipped = [c["id"] for c in cases if not case_is_usable(c)]
    if args.limit:
        usable = usable[: args.limit]

    print(f"Running {len(usable)} cases on {provider}:{model} ({len(skipped)} skipped as incomplete)\n")

    clones = _clone_shared_repos(usable)
    rows: list[dict] = []
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = {
                pool.submit(run_case, case, clones[case["repo_url"]], provider, model, judge_model): case
                for case in usable
            }
            for future in concurrent.futures.as_completed(futures):
                case = futures[future]
                try:
                    row = future.result()
                    print(
                        f"=== {row['id']}: file_match={row['file_match']} "
                        f"root_cause={row['root_cause_match']} tool_calls={row['tool_calls']} "
                        f"(${row['est_cost_usd']:.4f}, {row['seconds']}s)"
                    )
                except (AgentError, GitHubError, Exception) as e:  # keep going on per-case failure
                    row = {"id": case["id"], "status": "error", "error": str(e)}
                    print(f"=== {case['id']}: ERROR: {e}")
                rows.append(row)
    finally:
        for path in clones.values():
            try:
                cleanup_repo(path)
            except OSError:
                pass

    rows.sort(key=lambda r: r["id"])
    write_results(rows, skipped, provider, model, output_md, output_json)


if __name__ == "__main__":
    main()
