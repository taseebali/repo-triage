"""Core agent orchestration loop (PROJECT.md section 5, step 4).

Drives an LLM through a tool-use protocol: send messages -> execute requested
tools -> append tool results -> repeat, until the model emits a final JSON
report or the hard tool-call cap is reached. The cap is enforced in code, not
just in the prompt, so a runaway loop can't rack up API costs.

Two providers are supported via LLM_PROVIDER (default "anthropic"):
- "anthropic": Claude via the Messages API (the original, primary path).
- "openrouter": any OpenRouter-hosted model via its OpenAI-compatible chat
  completions API — e.g. a free model, for running a public demo without
  spending Anthropic credits. Default model is openai/gpt-oss-20b:free,
  chosen because it's explicitly documented as supporting function calling
  and OpenRouter confirms "tools"/"tool_choice" in its supported parameters;
  swap via OPENROUTER_MODEL if needed.

Both backends share one loop (budget cap, dedupe cache, trace, format-retry)
so that logic isn't duplicated — each backend only knows how to speak its
own wire format.
"""

import json
import os
from dataclasses import dataclass, field
from typing import Callable, Optional

import anthropic
import openai
from pydantic import ValidationError

from app.schemas import TriageReport
from app.tools import RepoTools, ToolError, TOOL_DEFINITIONS

DEFAULT_ANTHROPIC_MODEL = "claude-opus-4-8"
DEFAULT_OPENROUTER_MODEL = "openai/gpt-oss-20b:free"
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


def _cache_key(name: str, args: dict) -> str:
    return name + "|" + json.dumps(args, sort_keys=True)


class _AnthropicBackend:
    """Wraps the Anthropic Messages API tool-use protocol."""

    api_error = anthropic.APIError

    def __init__(self, model: str):
        self.client = anthropic.Anthropic(max_retries=CLIENT_MAX_RETRIES)
        self.model = model

    def initial_messages(self, issue_title: str, issue_body: str, max_tool_calls: int) -> list:
        return [
            {
                "role": "user",
                "content": (
                    f"Triage this GitHub issue.\n\n"
                    f"# Issue title\n{issue_title}\n\n"
                    f"# Issue body\n{issue_body[:20000] or '(empty)'}"
                ),
            }
        ]

    def call(self, messages: list, max_tool_calls: int):
        kwargs = {}
        if self.model.startswith(_ADAPTIVE_THINKING_PREFIXES):
            kwargs["thinking"] = {"type": "adaptive"}
        return self.client.messages.create(
            model=self.model,
            max_tokens=MAX_TOKENS,
            system=SYSTEM_PROMPT.format(max_tool_calls=max_tool_calls),
            tools=TOOL_DEFINITIONS,
            messages=messages,
            **kwargs,
        )

    def usage(self, raw) -> tuple[int, int]:
        if raw.usage is None:
            return 0, 0
        return raw.usage.input_tokens, raw.usage.output_tokens

    def is_tool_use(self, raw) -> bool:
        return raw.stop_reason == "tool_use"

    def tool_calls(self, raw) -> list[dict]:
        return [
            {"id": b.id, "name": b.name, "input": dict(b.input)}
            for b in raw.content
            if b.type == "tool_use"
        ]

    def text(self, raw) -> str:
        return "\n".join(b.text for b in raw.content if b.type == "text")

    def append_assistant(self, messages: list, raw) -> None:
        messages.append({"role": "assistant", "content": raw.content})

    def append_tool_results(self, messages: list, results: list[dict]) -> None:
        messages.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": r["id"],
                        "content": r["content"],
                        **({"is_error": True} if r["is_error"] else {}),
                    }
                    for r in results
                ],
            }
        )

    def append_format_retry(self, messages: list, raw, error_text: str) -> None:
        self.append_assistant(messages, raw)
        messages.append(
            {
                "role": "user",
                "content": (
                    f"Your response was not a valid report: {error_text}. Reply with "
                    "ONLY the corrected JSON object matching the required schema."
                ),
            }
        )


class _OpenRouterBackend:
    """Wraps OpenRouter's OpenAI-compatible chat-completions tool-use protocol."""

    api_error = openai.APIError

    def __init__(self, model: str):
        api_key = os.environ.get("OPENROUTER_API_KEY")
        if not api_key:
            raise AgentError("OPENROUTER_API_KEY is not set (required when LLM_PROVIDER=openrouter)")
        self.client = openai.OpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=api_key,
            max_retries=CLIENT_MAX_RETRIES,
            default_headers={"X-Title": "Repo Triage Agent"},
        )
        self.model = model
        self._tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["input_schema"],
                },
            }
            for t in TOOL_DEFINITIONS
        ]

    def initial_messages(self, issue_title: str, issue_body: str, max_tool_calls: int) -> list:
        return [
            {"role": "system", "content": SYSTEM_PROMPT.format(max_tool_calls=max_tool_calls)},
            {
                "role": "user",
                "content": (
                    f"Triage this GitHub issue.\n\n"
                    f"# Issue title\n{issue_title}\n\n"
                    f"# Issue body\n{issue_body[:20000] or '(empty)'}"
                ),
            },
        ]

    def call(self, messages: list, max_tool_calls: int):
        return self.client.chat.completions.create(
            model=self.model,
            max_tokens=MAX_TOKENS,
            tools=self._tools,
            messages=messages,
        )

    def usage(self, raw) -> tuple[int, int]:
        if raw.usage is None:
            return 0, 0
        return raw.usage.prompt_tokens, raw.usage.completion_tokens

    def _choice(self, raw):
        # Some OpenRouter providers occasionally return an empty/None choices
        # list under load (rate limiting, content filtering, provider-side
        # errors) even on an HTTP 200 — surface that as a clear AgentError
        # instead of a cryptic "'NoneType' object is not subscriptable".
        if not raw.choices:
            raise AgentError(
                "OpenRouter returned an empty response (no choices) — the "
                "provider may be overloaded or rate-limited; try again"
            )
        return raw.choices[0]

    def is_tool_use(self, raw) -> bool:
        return self._choice(raw).finish_reason == "tool_calls"

    def tool_calls(self, raw) -> list[dict]:
        calls = []
        for tc in self._choice(raw).message.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append({"id": tc.id, "name": tc.function.name, "input": args})
        return calls

    def text(self, raw) -> str:
        return self._choice(raw).message.content or ""

    def append_assistant(self, messages: list, raw) -> None:
        msg = self._choice(raw).message
        entry = {"role": "assistant", "content": msg.content}
        if msg.tool_calls:
            entry["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                }
                for tc in msg.tool_calls
            ]
        messages.append(entry)

    def append_tool_results(self, messages: list, results: list[dict]) -> None:
        # OpenAI-style tool results are one message per call, not one bundled
        # message like Anthropic's tool_result content blocks.
        for r in results:
            messages.append({"role": "tool", "tool_call_id": r["id"], "content": r["content"]})

    def append_format_retry(self, messages: list, raw, error_text: str) -> None:
        self.append_assistant(messages, raw)
        messages.append(
            {
                "role": "user",
                "content": (
                    f"Your response was not a valid report: {error_text}. Reply with "
                    "ONLY the corrected JSON object matching the required schema."
                ),
            }
        )


def _make_backend(provider: str):
    if provider == "anthropic":
        model = os.environ.get("ANTHROPIC_MODEL", DEFAULT_ANTHROPIC_MODEL)
        return _AnthropicBackend(model)
    if provider == "openrouter":
        model = os.environ.get("OPENROUTER_MODEL", DEFAULT_OPENROUTER_MODEL)
        return _OpenRouterBackend(model)
    raise AgentError(f"unknown LLM_PROVIDER {provider!r} (expected 'anthropic' or 'openrouter')")


def run_triage(
    issue_title: str,
    issue_body: str,
    repo_path: str,
    max_tool_calls: int = MAX_TOOL_CALLS,
    on_event: Optional[Callable[[dict], None]] = None,
) -> AgentRunResult:
    """Run the agent loop against a cloned repo.

    Provider is selected via the LLM_PROVIDER env var ("anthropic", default,
    or "openrouter"). If on_event is given, it is called synchronously with a
    dict for each tool_call/tool_result/final/error event — used to drive the
    SSE live trace endpoint. It must not raise or block for long.
    """
    provider = os.environ.get("LLM_PROVIDER", "openrouter").strip().lower()
    backend = _make_backend(provider)
    tools = RepoTools(repo_path)
    messages = backend.initial_messages(issue_title, issue_body, max_tool_calls)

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
            raw = backend.call(messages, max_tool_calls)
        except backend.api_error as e:
            emit({"type": "error", "message": str(e)})
            raise AgentError(f"{provider} API error: {e}") from e

        in_tok, out_tok = backend.usage(raw)
        input_tokens += in_tok
        output_tokens += out_tok

        if backend.is_tool_use(raw):
            backend.append_assistant(messages, raw)
            results = []
            for call in backend.tool_calls(raw):
                if tool_calls_used >= max_tool_calls:
                    budget_exhausted = True
                    results.append(
                        {
                            "id": call["id"],
                            "content": "Tool-call budget exhausted. Produce your "
                            "final JSON report now using what you have learned.",
                            "is_error": True,
                        }
                    )
                    continue

                emit({"type": "tool_call", "tool": call["name"], "input": call["input"]})
                tool_calls_used += 1

                key = _cache_key(call["name"], call["input"])
                cached = key in result_cache
                if cached:
                    outcome = dict(result_cache[key])
                else:
                    outcome = _execute(tools, call["name"], call["input"])
                    result_cache[key] = outcome

                preview = str(outcome.get("content", ""))[:_TRACE_PREVIEW_CHARS]
                tool_trace.append(
                    ToolTraceEntry(
                        tool=call["name"],
                        input=call["input"],
                        output_preview=preview,
                        is_error=bool(outcome.get("is_error")),
                        cached=cached,
                    )
                )
                emit(
                    {
                        "type": "tool_result",
                        "tool": call["name"],
                        "preview": preview,
                        "is_error": bool(outcome.get("is_error")),
                        "cached": cached,
                    }
                )

                content = outcome["content"]
                if cached:
                    content = "(duplicate call; cached result)\n" + content
                results.append(
                    {"id": call["id"], "content": content, "is_error": bool(outcome.get("is_error"))}
                )
            backend.append_tool_results(messages, results)
            continue

        # Final (non-tool) response: parse and validate the JSON report.
        text = backend.text(raw)
        try:
            report = TriageReport.model_validate(_extract_json(text))
        except (ValueError, ValidationError) as e:
            if format_retry_done:
                emit({"type": "error", "message": f"invalid report twice: {e}"})
                raise AgentError(f"model produced invalid report twice: {e}") from e
            format_retry_done = True
            backend.append_format_retry(messages, raw, str(e))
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
