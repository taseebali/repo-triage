"""Fetch GitHub issue text and shallow-clone the target repo."""

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

_ISSUE_URL_RE = re.compile(
    r"^https?://github\.com/(?P<owner>[^/]+)/(?P<repo>[^/]+)/(?:issues|pull)/(?P<number>\d+)/?$"
)

# Transient-failure retry: network blips and 5xx are worth a couple of
# retries; 4xx (bad URL, rate limit, not found) is a hard fail, not retried.
_RETRY_ATTEMPTS = 3
_RETRY_BASE_DELAY = 1.5


class GitHubError(Exception):
    pass


def _retry(fn, *, attempts: int = _RETRY_ATTEMPTS, base_delay: float = _RETRY_BASE_DELAY):
    """Call fn() with retries on transient failures only.

    fn must raise GitHubTransientError for retryable conditions and
    GitHubError (or let it propagate) for anything that should fail fast.
    """
    last_exc = None
    for attempt in range(attempts):
        try:
            return fn()
        except _Transient as e:
            last_exc = e
            if attempt < attempts - 1:
                time.sleep(base_delay * (2**attempt))
    raise GitHubError(str(last_exc)) from last_exc


class _Transient(Exception):
    """Internal marker for a retryable failure; never raised past _retry()."""


def parse_issue_url(issue_url: str) -> tuple[str, str, int]:
    """Return (owner, repo, issue_number) from an issue or PR URL."""
    m = _ISSUE_URL_RE.match(issue_url.strip())
    if not m:
        raise GitHubError(
            f"Unrecognized issue URL: {issue_url!r}. "
            "Expected https://github.com/<owner>/<repo>/issues/<n>"
        )
    return m.group("owner"), m.group("repo"), int(m.group("number"))


def infer_repo_url(issue_url: str) -> str:
    owner, repo, _ = parse_issue_url(issue_url)
    return f"https://github.com/{owner}/{repo}"


def fetch_issue(issue_url: str) -> dict:
    """Fetch issue title + body via the GitHub REST API.

    Unauthenticated works for public repos; set GITHUB_TOKEN to avoid rate limits.
    Retries on network errors and 5xx responses; fails immediately on 4xx
    (bad URL, rate-limited, not found) since retrying won't help those.
    """
    owner, repo, number = parse_issue_url(issue_url)
    api_url = f"https://api.github.com/repos/{owner}/{repo}/issues/{number}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "repo-triage-agent",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    def attempt():
        req = urllib.request.Request(api_url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code >= 500:
                raise _Transient(f"GitHub API returned {e.code} for {api_url}") from e
            raise GitHubError(f"GitHub API returned {e.code} for {api_url}") from e
        except urllib.error.URLError as e:
            raise _Transient(f"Could not reach GitHub API: {e.reason}") from e

    data = _retry(attempt)
    return {
        "title": data.get("title", ""),
        "body": data.get("body") or "",
        "state": data.get("state", ""),
        "number": number,
        "owner": owner,
        "repo": repo,
    }


def clone_repo(repo_url: str) -> str:
    """`git clone --depth 1` into a temp directory; return the local path.

    Retries on git failures (network blips, transient host issues); a repo
    that genuinely doesn't exist will fail the same way every attempt, so
    the retry cost there is just the fixed backoff, not a hang.
    """

    def attempt():
        dest = tempfile.mkdtemp(prefix="triage-repo-")
        result = subprocess.run(
            ["git", "clone", "--depth", "1", repo_url, dest],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            cleanup_repo(dest)
            raise _Transient(f"git clone failed for {repo_url}: {result.stderr.strip()}")
        return dest

    return _retry(attempt, attempts=2)


def cleanup_repo(path: str) -> None:
    """Remove a cloned repo. Git objects are read-only on Windows, so clear the bit."""

    def _on_error(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)

    shutil.rmtree(path, onerror=_on_error, ignore_errors=False)
