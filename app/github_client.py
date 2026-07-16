"""Fetch GitHub issue text and shallow-clone the target repo."""

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.error
import urllib.request

_ISSUE_URL_RE = re.compile(
    r"^https?://github\.com/(?P<owner>[^/]+)/(?P<repo>[^/]+)/(?:issues|pull)/(?P<number>\d+)/?$"
)


class GitHubError(Exception):
    pass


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

    req = urllib.request.Request(api_url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        raise GitHubError(f"GitHub API returned {e.code} for {api_url}") from e
    except urllib.error.URLError as e:
        raise GitHubError(f"Could not reach GitHub API: {e.reason}") from e

    return {
        "title": data.get("title", ""),
        "body": data.get("body") or "",
        "state": data.get("state", ""),
        "number": number,
        "owner": owner,
        "repo": repo,
    }


def clone_repo(repo_url: str) -> str:
    """`git clone --depth 1` into a temp directory; return the local path."""
    dest = tempfile.mkdtemp(prefix="triage-repo-")
    result = subprocess.run(
        ["git", "clone", "--depth", "1", repo_url, dest],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if result.returncode != 0:
        cleanup_repo(dest)
        raise GitHubError(f"git clone failed for {repo_url}: {result.stderr.strip()}")
    return dest


def cleanup_repo(path: str) -> None:
    """Remove a cloned repo. Git objects are read-only on Windows, so clear the bit."""

    def _on_error(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)

    shutil.rmtree(path, onerror=_on_error, ignore_errors=False)
