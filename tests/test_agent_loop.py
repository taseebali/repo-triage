"""Unit tests for app.agent_loop (mocked Anthropic client — no real API calls)."""

import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import anthropic

from app.agent_loop import AgentError, run_triage

VALID_REPORT_JSON = """{
  "likely_root_cause": "off-by-one in the parser",
  "affected_files": ["src/pkg/mod.py"],
  "suggested_fix_approach": "fix the loop bound",
  "confidence": "high",
  "reasoning_trace": ["read mod.py", "found the bug"]
}"""


def usage(input_tokens=100, output_tokens=50):
    return SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens)


def text_response(text: str, tokens=(100, 50)):
    return SimpleNamespace(
        stop_reason="end_turn",
        content=[SimpleNamespace(type="text", text=text)],
        usage=usage(*tokens),
    )


def tool_use_response(tool_id: str, name: str, tool_input: dict, tokens=(100, 50)):
    return SimpleNamespace(
        stop_reason="tool_use",
        content=[SimpleNamespace(type="tool_use", id=tool_id, name=name, input=tool_input)],
        usage=usage(*tokens),
    )


class _FakeAPIError(anthropic.APIError):
    def __init__(self, message):
        Exception.__init__(self, message)


class AgentLoopTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.repo = Path(tempfile.mkdtemp(prefix="agent-loop-test-"))
        (cls.repo / "src" / "pkg").mkdir(parents=True)
        (cls.repo / "src" / "pkg" / "mod.py").write_text("x = 1\ny = 2\n")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.repo, ignore_errors=True)

    def _run(self, mock_client, **kwargs):
        with patch("app.agent_loop.anthropic.Anthropic", return_value=mock_client):
            return run_triage(
                issue_title="t", issue_body="b", repo_path=str(self.repo), **kwargs
            )

    def test_tool_use_then_final_report(self):
        client = MagicMock()
        client.messages.create.side_effect = [
            tool_use_response("id1", "read_file", {"path": "src/pkg/mod.py"}),
            text_response(VALID_REPORT_JSON),
        ]
        result = self._run(client)
        self.assertEqual(result.report.confidence, "high")
        self.assertEqual(result.tool_calls_used, 1)
        self.assertFalse(result.budget_exhausted)
        self.assertEqual(result.input_tokens, 200)
        self.assertEqual(result.output_tokens, 100)
        self.assertEqual(len(result.tool_trace), 1)
        self.assertEqual(result.tool_trace[0].tool, "read_file")

    def test_budget_cap_enforced(self):
        client = MagicMock()
        client.messages.create.side_effect = [
            tool_use_response("id1", "list_files", {"path": "."}),
            tool_use_response("id2", "list_files", {"path": "src"}),
            tool_use_response("id3", "list_files", {"path": "src/pkg"}),
            text_response(VALID_REPORT_JSON),
        ]
        result = self._run(client, max_tool_calls=2)
        self.assertEqual(result.tool_calls_used, 2)
        self.assertTrue(result.budget_exhausted)

    def test_dedupe_cache_reuses_result(self):
        client = MagicMock()
        client.messages.create.side_effect = [
            tool_use_response("id1", "read_file", {"path": "src/pkg/mod.py"}),
            tool_use_response("id2", "read_file", {"path": "src/pkg/mod.py"}),  # exact repeat
            text_response(VALID_REPORT_JSON),
        ]
        result = self._run(client)
        self.assertEqual(result.tool_calls_used, 2)  # still counts against budget
        self.assertFalse(result.tool_trace[0].cached)
        self.assertTrue(result.tool_trace[1].cached)

    def test_format_retry_recovers_from_invalid_json(self):
        client = MagicMock()
        client.messages.create.side_effect = [
            text_response("not json at all"),
            text_response(VALID_REPORT_JSON),
        ]
        result = self._run(client)
        self.assertEqual(result.report.confidence, "high")
        self.assertEqual(client.messages.create.call_count, 2)

    def test_invalid_json_twice_raises(self):
        client = MagicMock()
        client.messages.create.side_effect = [
            text_response("still not json"),
            text_response("nope, still not json either"),
        ]
        with self.assertRaises(AgentError):
            self._run(client)

    def test_api_error_wrapped_as_agent_error(self):
        client = MagicMock()
        client.messages.create.side_effect = _FakeAPIError("rate limited")
        with self.assertRaises(AgentError):
            self._run(client)

    def test_on_event_callback_fires_for_tool_and_final(self):
        client = MagicMock()
        client.messages.create.side_effect = [
            tool_use_response("id1", "read_file", {"path": "src/pkg/mod.py"}),
            text_response(VALID_REPORT_JSON),
        ]
        events = []
        self._run(client, on_event=events.append)
        types = [e["type"] for e in events]
        self.assertEqual(types, ["tool_call", "tool_result", "final"])


if __name__ == "__main__":
    unittest.main()
