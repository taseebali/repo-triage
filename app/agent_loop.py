"""Core agent orchestration loop (PROJECT.md section 5, step 4).

Drives Claude via the Messages API tool-use protocol: send messages -> execute
requested tools -> append tool_result blocks -> repeat, until the model emits a
final JSON report or the hard tool-call cap is reached. The cap is enforced in
code, not just in the prompt, so a runaway loop can't rack up API costs.
"""

import json
import os
from dataclasses import dataclass, field
from typing import Callable, Optional

import anthropic
from pydantic import ValidationError

from app.schemas import TriageReport
from app.tools import RepoTools, ToolError, TOOL_DEFINITIONS

DEFAULT_MODEL = "claude-opus-4-8"
MAX_TOOL_CALLS = 8
MAX_TOKENS = 8192
# Safety bound on API round-trips (tool turns + final answer + format retry).
MAX_ITERATIONS = MAX_TOOL_CALLS + 4
# Handles 429/5xx/connection errors with exponential backoff automatically;
# bumped above the SDK default (2) since a triage run is already paying for
# a git clone, so it's worth tolerating a couple of extra transient blips.
CLIENT_MAX_RETRIES = 4

SYSTEM_PROMPT = """\
You are a software triage agent. You are given a GitHub issue and read-only
access to a clone of the repository via tools. Your job is to investigate the
codebase and produce a diagnosis — you do NOT write or propose code changes,
only identify the likely root cause and the files involved.

Work like an engineer: form a hypothesis from the issue text, use search_code
to locate relevant code, read_file to inspect it, and iterate until you are
reasonably confident. You have a hard budget of {max_tool_calls} tool calls —
be economical. Prefer targeted searches over broad directory listings.

When you are done investigating, reply with ONLY a JSON object (no markdown
fences, no prose before or after) matching exactly this schema:

{{
  "likely_root_cause": "<one or two sentences>",
  "affected_files": ["<repo-relative path>", ...],
  "suggested_fix_approach": "<one or two sentences describing the fix approach, not code>",
  "confidence": "low" | "medium" | "high",
  "reasoning_trace": ["<step 1>", "<step 2>", ...]
}}

affected_files must contain repo-relative paths of source files you believe the
real fix would touch (most likely first). reasoning_trace summarizes your
investigation steps. Use "low" confidence if you could not verify your
hypothesis in the code.
"""


class AgentError(Exception):
    pass


@dataclass
class ToolTraceEntry:
    tool: str
    input: dict
    output_preview: str
    is_error: bool
    cached: bool = False


@dataclass
class AgentRunResult:
    report: TriageReport
    tool_calls_used: int
    budget_exhausted: bool
    input_tokens: int
    output_tokens: int
    tool_trace: list[ToolTraceEntry] = field(default_factory=list)


# Adaptive thinking exists on Claude 4.6+ models; older tiers (e.g. Haiku 4.5)
# reject the parameter, so only send it where supported.
_ADAPTIVE_THINKING_PREFIXES = (
    "claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8",
    "claude-sonnet-4-6", "claude-sonnet-5", "claude-fable", "claude-mythos",
)

_TRACE_PREVIEW_CHARS = 400


def _extract_json(text: str) -> dict:
    """Parse the model's final answer, tolerating stray prose or code fences."""
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object found in response")
    return json.loads(text[start : end + 1])


def _final_text(content) -> str:
    return "\n".join(block.text for block in content if block.type == "text")


def _cache_key(name: str, args: dict) -> str:
    return name + "|" + json.dumps(args, sort_keys=True)


def run_triage(
    issue_title: str,
    issue_body: str,
    repo_path: str,
    max_tool_calls: int = MAX_TOOL_CALLS,
    on_event: Optional[Callable[[dict], None]] = None,
) -> AgentRunResult:
    """Run the agent loop against a cloned repo.

    If on_event is given, it is called synchronously with a dict for each
    tool_call/tool_result/final/error event — used to drive the SSE live
    trace endpoint. It must not raise or block for long.
    """
    client = anthropic.Anthropic(max_retries=CLIENT_MAX_RETRIES)
    model = os.environ.get("ANTHROPIC_MODEL", DEFAULT_MODEL)
    tools = RepoTools(repo_path)

    messages = [
        {
            "role": "user",
            "content": (
                f"Triage this GitHub issue.\n\n"
                f"# Issue title\n{issue_title}\n\n"
                f"# Issue body\n{issue_body[:20000] or '(empty)'}"
            ),
        }
    ]

    tool_calls_used = 0
    budget_exhausted = False
    format_retry_done = False
    input_tokens = 0
    output_tokens = 0
    tool_trace: list[ToolTraceEntry] = []
    result_cache: dict[str, dict] = {}

    def emit(event: dict) -> None:
        if on_event is not None:
            on_event(event)

    for _ in range(MAX_ITERATIONS):
        try:
            response = _create(client, model, max_tool_calls, messages)
        except anthropic.APIError as e:
            emit({"type": "error", "message": str(e)})
            raise AgentError(f"Anthropic API error: {e}") from e

        if response.usage is not None:
            input_tokens += response.usage.input_tokens
            output_tokens += response.usage.output_tokens

        if response.stop_reason == "tool_use":
            messages.append({"role": "assistant", "content": response.content})
            tool_results = []
            for block in response.content:
                if block.type != "tool_use":
                    continue
                args = dict(block.input)

                if tool_calls_used >= max_tool_calls:
                    budget_exhausted = True
                    tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": block.id,
                            "content": "Tool-call budget exhausted. Produce your "
                            "final JSON report now using what you have learned.",
                            "is_error": True,
                        }
                    )
                    continue

                emit({"type": "tool_call", "tool": block.name, "input": args})
                tool_calls_used += 1

                key = _cache_key(block.name, args)
                cached = key in result_cache
                if cached:
                    outcome = dict(result_cache[key])
                else:
                    outcome = _execute(tools, block.name, args)
                    result_cache[key] = outcome

                preview = str(outcome.get("content", ""))[:_TRACE_PREVIEW_CHARS]
                tool_trace.append(
                    ToolTraceEntry(
                        tool=block.name,
                        input=args,
                        output_preview=preview,
                        is_error=bool(outcome.get("is_error")),
                        cached=cached,
                    )
                )
                emit(
                    {
                        "type": "tool_result",
                        "tool": block.name,
                        "preview": preview,
                        "is_error": bool(outcome.get("is_error")),
                        "cached": cached,
                    }
                )

                content = outcome["content"]
                if cached:
                    content = "(duplicate call; cached result)\n" + content
                tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": content,
                        **({"is_error": True} if outcome.get("is_error") else {}),
                    }
                )
            messages.append({"role": "user", "content": tool_results})
            continue

        # Final (non-tool) response: parse and validate the JSON report.
        text = _final_text(response.content)
        try:
            report = TriageReport.model_validate(_extract_json(text))
        except (ValueError, ValidationError) as e:
            if format_retry_done:
                emit({"type": "error", "message": f"invalid report twice: {e}"})
                raise AgentError(f"model produced invalid report twice: {e}") from e
            format_retry_done = True
            messages.append({"role": "assistant", "content": response.content})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Your response was not a valid report: {e}. Reply with "
                        "ONLY the corrected JSON object matching the required schema."
                    ),
                }
            )
            continue

        result = AgentRunResult(
            report=report,
            tool_calls_used=tool_calls_used,
            budget_exhausted=budget_exhausted,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            tool_trace=tool_trace,
        )
        emit({"type": "final", "report": report.model_dump()})
        return result

    emit({"type": "error", "message": "exceeded maximum iterations"})
    raise AgentError("agent loop exceeded maximum iterations without a report")


def _create(client: anthropic.Anthropic, model: str, max_tool_calls: int, messages: list):
    kwargs = {}
    if model.startswith(_ADAPTIVE_THINKING_PREFIXES):
        kwargs["thinking"] = {"type": "adaptive"}
    return client.messages.create(
        model=model,
        max_tokens=MAX_TOKENS,
        system=SYSTEM_PROMPT.format(max_tool_calls=max_tool_calls),
        tools=TOOL_DEFINITIONS,
        messages=messages,
        **kwargs,
    )


def _execute(tools: RepoTools, name: str, args: dict) -> dict:
    """Run one tool call; return tool_result content (+ is_error on failure)."""
    try:
        if name == "list_files":
            result = tools.list_files(**args)
        elif name == "search_code":
            result = tools.search_code(**args)
        elif name == "read_file":
            result = tools.read_file(**args)
        else:
            return {"content": f"unknown tool: {name}", "is_error": True}
        payload = result if isinstance(result, str) else json.dumps(result, indent=1)
        return {"content": payload or "(no results)"}
    except (ToolError, TypeError, ValueError) as e:
        return {"content": f"tool error: {e}", "is_error": True}
