"""Unit tests for app.github_client (mocked urllib/subprocess — no network)."""

import json
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

from app import github_client as gh


class ParseUrlTest(unittest.TestCase):
    def test_parses_issue_url(self):
        self.assertEqual(
            gh.parse_issue_url("https://github.com/owner/repo/issues/42"),
            ("owner", "repo", 42),
        )

    def test_parses_pull_url(self):
        # GitHub's issues API transparently serves PRs at the same endpoint,
        # so /pull/ URLs must parse the same as /issues/ URLs.
        self.assertEqual(
            gh.parse_issue_url("https://github.com/owner/repo/pull/99"),
            ("owner", "repo", 99),
        )

    def test_rejects_malformed_url(self):
        with self.assertRaises(gh.GitHubError):
            gh.parse_issue_url("https://example.com/not/github")

    def test_infer_repo_url(self):
        self.assertEqual(
            gh.infer_repo_url("https://github.com/owner/repo/pull/99"),
            "https://github.com/owner/repo",
        )


class FetchIssueTest(unittest.TestCase):
    def _mock_response(self, payload: dict):
        cm = MagicMock()
        cm.__enter__.return_value = cm
        cm.read.return_value = json.dumps(payload).encode()
        return cm

    @patch("app.github_client.urllib.request.urlopen")
    def test_fetch_issue_success(self, mock_urlopen):
        mock_urlopen.return_value = self._mock_response(
            {"title": "Bug", "body": "steps to repro", "state": "closed"}
        )
        issue = gh.fetch_issue("https://github.com/o/r/issues/5")
        self.assertEqual(issue["title"], "Bug")
        self.assertEqual(issue["number"], 5)
        mock_urlopen.assert_called_once()

    @patch("app.github_client.urllib.request.urlopen")
    def test_fetch_issue_pr_url_hits_issues_endpoint(self, mock_urlopen):
        mock_urlopen.return_value = self._mock_response({"title": "PR fix"})
        gh.fetch_issue("https://github.com/o/r/pull/7")
        called_url = mock_urlopen.call_args[0][0].full_url
        self.assertIn("/issues/7", called_url)

    @patch("app.github_client.time.sleep", lambda *_: None)
    @patch("app.github_client.urllib.request.urlopen")
    def test_fetch_issue_404_fails_immediately_no_retry(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.HTTPError(
            "url", 404, "not found", {}, None
        )
        with self.assertRaises(gh.GitHubError):
            gh.fetch_issue("https://github.com/o/r/issues/5")
        self.assertEqual(mock_urlopen.call_count, 1)

    @patch("app.github_client.time.sleep", lambda *_: None)
    @patch("app.github_client.urllib.request.urlopen")
    def test_fetch_issue_retries_on_5xx_then_succeeds(self, mock_urlopen):
        mock_urlopen.side_effect = [
            urllib.error.HTTPError("url", 502, "bad gateway", {}, None),
            self._mock_response({"title": "recovered"}),
        ]
        issue = gh.fetch_issue("https://github.com/o/r/issues/5")
        self.assertEqual(issue["title"], "recovered")
        self.assertEqual(mock_urlopen.call_count, 2)

    @patch("app.github_client.time.sleep", lambda *_: None)
    @patch("app.github_client.urllib.request.urlopen")
    def test_fetch_issue_gives_up_after_retry_budget(self, mock_urlopen):
        mock_urlopen.side_effect = urllib.error.URLError("timed out")
        with self.assertRaises(gh.GitHubError):
            gh.fetch_issue("https://github.com/o/r/issues/5")
        self.assertEqual(mock_urlopen.call_count, gh._RETRY_ATTEMPTS)


class CloneRepoTest(unittest.TestCase):
    @patch("app.github_client.time.sleep", lambda *_: None)
    @patch("app.github_client.subprocess.run")
    def test_clone_repo_retries_then_succeeds(self, mock_run):
        ok = MagicMock(returncode=0)
        fail = MagicMock(returncode=128, stderr="transient network error")
        mock_run.side_effect = [fail, ok]
        path = gh.clone_repo("https://github.com/o/r")
        self.assertTrue(path)
        self.assertEqual(mock_run.call_count, 2)
        gh.cleanup_repo(path)


if __name__ == "__main__":
    unittest.main()
