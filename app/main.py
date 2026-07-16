"""FastAPI app exposing POST /triage (PROJECT.md section 5, step 5)."""

import datetime
import json
import logging
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException

load_dotenv()

from app.agent_loop import AgentError, run_triage  # noqa: E402
from app.github_client import (  # noqa: E402
    GitHubError,
    cleanup_repo,
    clone_repo,
    fetch_issue,
    infer_repo_url,
)
from app.schemas import TriageRequest, TriageResponse  # noqa: E402

logger = logging.getLogger("triage")
logging.basicConfig(level=logging.INFO)

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"

app = FastAPI(title="Repo Triage Agent", version="0.1.0")


@app.post("/triage", response_model=TriageResponse)
def triage(request: TriageRequest) -> TriageResponse:
    try:
        issue = fetch_issue(request.issue_url)
        repo_url = request.repo_url or infer_repo_url(request.issue_url)
    except GitHubError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    logger.info("triaging %s (repo %s)", request.issue_url, repo_url)
    try:
        repo_path = clone_repo(repo_url)
    except GitHubError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e

    try:
        report, tool_calls_used = run_triage(
            issue_title=issue["title"],
            issue_body=issue["body"],
            repo_path=repo_path,
        )
    except AgentError as e:
        raise HTTPException(status_code=502, detail=f"agent failed: {e}") from e
    finally:
        try:
            cleanup_repo(repo_path)
        except OSError:
            logger.warning("could not fully clean up %s", repo_path)

    response = TriageResponse(**report.model_dump(), tool_calls_used=tool_calls_used)
    _log_report(request.issue_url, response)
    return response


def _log_report(issue_url: str, response: TriageResponse) -> None:
    """Persist each report to disk (architecture: 'returned to caller + logged')."""
    LOG_DIR.mkdir(exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = LOG_DIR / f"triage-{stamp}.json"
    path.write_text(
        json.dumps(
            {"issue_url": issue_url, "report": response.model_dump()}, indent=2
        ),
        encoding="utf-8",
    )
    logger.info("report logged to %s", path)
