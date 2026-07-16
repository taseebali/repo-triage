"""Run the triage agent against eval/eval_set.json and write eval/results.md.

Metrics (PROJECT.md section 5, step 9):
- File-match rate: did the agent name at least one of the actual fixed files?
- Root-cause match: LLM-judged yes/no per case (spec allows a rough judge).
- Average tool calls per case.

Usage (from the repo root, with ANTHROPIC_API_KEY in .env or the environment):
    python -m eval.run_eval            # run the agent in-process
    python -m eval.run_eval --limit 3  # only the first N usable cases
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.agent_loop import AgentError, run_triage  # noqa: E402
from app.github_client import GitHubError, cleanup_repo, clone_repo, fetch_issue  # noqa: E402

EVAL_SET = Path(__file__).parent / "eval_set.json"
RESULTS_MD = Path(__file__).parent / "results.md"

JUDGE_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-opus-4-8")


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


def judge_root_cause(truth_summary: str, agent_root_cause: str) -> bool:
    """One cheap LLM call: does the agent's diagnosis roughly match reality?"""
    import anthropic

    client = anthropic.Anthropic()
    response = client.messages.create(
        model=JUDGE_MODEL,
        max_tokens=16,
        system=(
            "You grade a bug-triage agent. Answer with exactly one word: "
            "YES if the agent's diagnosis identifies substantially the same "
            "root cause as the known ground truth (wording may differ), "
            "otherwise NO."
        ),
        messages=[
            {
                "role": "user",
                "content": (
                    f"Ground truth: {truth_summary}\n\n"
                    f"Agent diagnosis: {agent_root_cause}"
                ),
            }
        ],
    )
    text = "".join(b.text for b in response.content if b.type == "text")
    return text.strip().upper().startswith("YES")


def run_case(case: dict) -> dict:
    issue = fetch_issue(case["issue_url"])
    repo_path = clone_repo(case["repo_url"])
    start = time.time()
    try:
        report, tool_calls = run_triage(
            issue_title=issue["title"],
            issue_body=issue["body"],
            repo_path=repo_path,
        )
    finally:
        try:
            cleanup_repo(repo_path)
        except OSError:
            pass

    file_ok = files_match(report.affected_files, case["ground_truth_files"])
    cause_ok = judge_root_cause(case["ground_truth_summary"], report.likely_root_cause)
    return {
        "id": case["id"],
        "status": "ok",
        "file_match": file_ok,
        "root_cause_match": cause_ok,
        "tool_calls": tool_calls,
        "confidence": report.confidence,
        "agent_files": report.affected_files,
        "agent_root_cause": report.likely_root_cause,
        "seconds": round(time.time() - start, 1),
    }


def write_results(rows: list[dict], skipped: list[str]) -> None:
    ok_rows = [r for r in rows if r["status"] == "ok"]
    n = len(ok_rows)
    file_rate = sum(r["file_match"] for r in ok_rows) / n if n else 0.0
    cause_rate = sum(r["root_cause_match"] for r in ok_rows) / n if n else 0.0
    avg_calls = sum(r["tool_calls"] for r in ok_rows) / n if n else 0.0

    lines = [
        "# Eval results",
        "",
        f"Cases run: **{n}** (skipped/incomplete: {len(skipped)}"
        + (f" — {', '.join(skipped)}" if skipped else "")
        + ")",
        "",
        f"| Metric | Value |",
        f"|---|---|",
        f"| File-match rate | {file_rate:.0%} |",
        f"| Root-cause match rate | {cause_rate:.0%} |",
        f"| Avg tool calls / case | {avg_calls:.1f} |",
        "",
        "## Per-case results",
        "",
        "| Case | File match | Root cause | Tool calls | Confidence | Time (s) |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        if r["status"] == "ok":
            lines.append(
                f"| {r['id']} | {'✅' if r['file_match'] else '❌'} "
                f"| {'✅' if r['root_cause_match'] else '❌'} "
                f"| {r['tool_calls']} | {r['confidence']} | {r['seconds']} |"
            )
        else:
            lines.append(f"| {r['id']} | error | — | — | — | — |")
    lines += [
        "",
        "## Agent diagnoses",
        "",
    ]
    for r in rows:
        if r["status"] == "ok":
            lines.append(f"- **{r['id']}**: {r['agent_root_cause']}")
            lines.append(f"  - files: `{', '.join(r['agent_files']) or '(none)'}`")
        else:
            lines.append(f"- **{r['id']}**: run failed — {r.get('error', 'unknown')}")
    RESULTS_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nWrote {RESULTS_MD}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None, help="run only the first N usable cases")
    args = parser.parse_args()

    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("ANTHROPIC_API_KEY is not set (put it in .env). Aborting.")

    cases = json.loads(EVAL_SET.read_text(encoding="utf-8"))
    usable = [c for c in cases if case_is_usable(c)]
    skipped = [c["id"] for c in cases if not case_is_usable(c)]
    if args.limit:
        usable = usable[: args.limit]

    print(f"Running {len(usable)} cases ({len(skipped)} skipped as incomplete)\n")
    rows: list[dict] = []
    for case in usable:
        print(f"=== {case['id']}: {case['issue_url']}")
        try:
            row = run_case(case)
            print(
                f"    file_match={row['file_match']} root_cause={row['root_cause_match']} "
                f"tool_calls={row['tool_calls']} ({row['seconds']}s)"
            )
        except (AgentError, GitHubError, Exception) as e:  # keep going on per-case failure
            row = {"id": case["id"], "status": "error", "error": str(e)}
            print(f"    ERROR: {e}")
        rows.append(row)

    write_results(rows, skipped)


if __name__ == "__main__":
    main()
