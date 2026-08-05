"""Integration tests for the FastAPI app (mocked agent/github layers, no network)."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("ANTHROPIC_API_KEY", "test-key-for-unit-tests")

from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from app.agent_loop import AgentError, AgentRunResult  # noqa: E402
from app.github_client import GitHubError  # noqa: E402
from app.schemas import TriageReport  # noqa: E402

FAKE_REPORT = TriageReport(
    likely_root_cause="cause",
    affected_files=["a.py"],
    suggested_fix_approach="fix it",
    confidence="medium",
    reasoning_trace=["step"],
)


class MainTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self._log_dir_patch = patch.object(main, "LOG_DIR", Path(tempfile.mkdtemp(prefix="triage-logs-test-")))
        self._log_dir_patch.start()

    def tearDown(self):
        log_dir = main.LOG_DIR
        self._log_dir_patch.stop()
        shutil.rmtree(log_dir, ignore_errors=True)

    def test_healthz(self):
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "ok"})

    @patch("app.main.cleanup_repo")
    @patch("app.main.run_triage")
    @patch("app.main.clone_repo", return_value="/tmp/fake-repo")
    @patch("app.main.fetch_issue", return_value={"title": "t", "body": "b"})
    def test_triage_happy_path(self, mock_fetch, mock_clone, mock_run, mock_cleanup):
        mock_run.return_value = AgentRunResult(
            report=FAKE_REPORT, tool_calls_used=3, budget_exhausted=False,
            input_tokens=10, output_tokens=5,
        )
        resp = self.client.post(
            "/triage", json={"issue_url": "https://github.com/o/r/issues/1"}
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["confidence"], "medium")
        self.assertEqual(body["tool_calls_used"], 3)
        self.assertEqual(body["input_tokens"], 10)
        mock_cleanup.assert_called_once_with("/tmp/fake-repo")

    @patch("app.main.fetch_issue", side_effect=GitHubError("bad url"))
    def test_triage_bad_issue_url_is_400(self, mock_fetch):
        resp = self.client.post("/triage", json={"issue_url": "https://example.com/nope"})
        self.assertEqual(resp.status_code, 400)

    @patch("app.main.clone_repo", side_effect=GitHubError("clone failed"))
    @patch("app.main.fetch_issue", return_value={"title": "t", "body": "b"})
    def test_triage_clone_failure_is_502(self, mock_fetch, mock_clone):
        resp = self.client.post(
            "/triage", json={"issue_url": "https://github.com/o/r/issues/1"}
        )
        self.assertEqual(resp.status_code, 502)

    @patch("app.main.cleanup_repo")
    @patch("app.main.run_triage", side_effect=AgentError("model broke"))
    @patch("app.main.clone_repo", return_value="/tmp/fake-repo")
    @patch("app.main.fetch_issue", return_value={"title": "t", "body": "b"})
    def test_triage_agent_failure_is_502_and_still_cleans_up(
        self, mock_fetch, mock_clone, mock_run, mock_cleanup
    ):
        resp = self.client.post(
            "/triage", json={"issue_url": "https://github.com/o/r/issues/1"}
        )
        self.assertEqual(resp.status_code, 502)
        mock_cleanup.assert_called_once_with("/tmp/fake-repo")

    def test_concurrency_guard_returns_503_when_full(self):
        for _ in range(main.MAX_CONCURRENT_TRIAGE):
            main._triage_slots.acquire()
        try:
            resp = self.client.post(
                "/triage", json={"issue_url": "https://github.com/o/r/issues/1"}
            )
            self.assertEqual(resp.status_code, 503)
        finally:
            for _ in range(main.MAX_CONCURRENT_TRIAGE):
                main._triage_slots.release()


if __name__ == "__main__":
    unittest.main()
