"""FastAPI app: POST /triage, the SSE live-trace variant, and the v2 web UI
(static pages + read-only APIs for the eval dashboard and history browser)."""

import datetime
import json
import logging
import os
import queue
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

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

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("triage")

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
STATIC_DIR = Path(__file__).resolve().parent / "static"
EVAL_DIR = Path(__file__).resolve().parent.parent / "eval"

# Caps how many /triage requests can be mid-flight at once (each one holds a
# git clone + a run of Anthropic API calls). Sync endpoints run in FastAPI's
# threadpool, so this must be a threading.Semaphore, not an asyncio one.
MAX_CONCURRENT_TRIAGE = int(os.environ.get("MAX_CONCURRENT_TRIAGE", "3"))
_triage_slots = threading.Semaphore(MAX_CONCURRENT_TRIAGE)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    provider = os.environ.get("LLM_PROVIDER", "openrouter").strip().lower()
    required_key = "OPENROUTER_API_KEY" if provider == "openrouter" else "ANTHROPIC_API_KEY"
    if not os.environ.get(required_key):
        raise RuntimeError(
            f"LLM_PROVIDER={provider!r} but {required_key} is not set. Fill it "
            "in .env or pass it at runtime (docker run --env-file .env ...)."
        )
    yield


app = FastAPI(title="Repo Triage Agent", version="0.2.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.get("/", include_in_schema=False)
def index_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/eval", include_in_schema=False)
def eval_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "eval.html")


@app.get("/history", include_in_schema=False)
def history_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "history.html")


@app.post("/triage", response_model=TriageResponse)
def triage(request: TriageRequest) -> TriageResponse:
    request_id = uuid.uuid4().hex[:8]
    started = time.monotonic()
    logger.info("[%s] request received: %s", request_id, request.issue_url)

    if not _triage_slots.acquire(blocking=False):
        logger.warning("[%s] rejected: %d requests already in flight", request_id, MAX_CONCURRENT_TRIAGE)
        raise HTTPException(
            status_code=503,
            detail=f"Too many concurrent triage runs (max {MAX_CONCURRENT_TRIAGE}); try again shortly.",
        )
    try:
        response = _run_triage_request(request, request_id)
        elapsed = time.monotonic() - started
        logger.info(
            "[%s] done in %.1fs (tool_calls=%d, confidence=%s)",
            request_id, elapsed, response.tool_calls_used, response.confidence,
        )
        return response
    except HTTPException as e:
        elapsed = time.monotonic() - started
        logger.warning("[%s] failed in %.1fs: %s", request_id, elapsed, e.detail)
        raise
    finally:
        _triage_slots.release()


def _run_triage_request(
    request: TriageRequest,
    request_id: str,
    on_event: Optional[Callable[[dict], None]] = None,
) -> TriageResponse:
    try:
        issue = fetch_issue(request.issue_url)
        repo_url = request.repo_url or infer_repo_url(request.issue_url)
    except GitHubError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    logger.info("[%s] cloning %s", request_id, repo_url)
    if on_event:
        on_event({"type": "status", "message": f"Cloning {repo_url}…"})
    try:
        repo_path = clone_repo(repo_url)
    except GitHubError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e

    if on_event:
        on_event({"type": "status", "message": "Investigating…"})
    try:
        result = run_triage(
            issue_title=issue["title"],
            issue_body=issue["body"],
            repo_path=repo_path,
            on_event=on_event,
        )
    except AgentError as e:
        raise HTTPException(status_code=502, detail=f"agent failed: {e}") from e
    finally:
        try:
            cleanup_repo(repo_path)
        except OSError:
            logger.warning("[%s] could not fully clean up %s", request_id, repo_path)

    response = TriageResponse(
        **result.report.model_dump(),
        tool_calls_used=result.tool_calls_used,
        budget_exhausted=result.budget_exhausted,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
    )
    _log_report(request.issue_url, response)
    return response


@app.post("/triage/stream")
async def triage_stream(request: TriageRequest) -> StreamingResponse:
    """SSE variant of /triage: streams tool_call/tool_result events live,
    ending with a `complete` event carrying the full TriageResponse (or an
    `error` event). Drives the web UI's live trace view; the plain POST
    /triage endpoint is unchanged for API/eval callers.
    """
    request_id = uuid.uuid4().hex[:8]
    if not _triage_slots.acquire(blocking=False):
        raise HTTPException(
            status_code=503,
            detail=f"Too many concurrent triage runs (max {MAX_CONCURRENT_TRIAGE}); try again shortly.",
        )

    async def event_generator():
        q: "queue.Queue[dict]" = queue.Queue()
        SENTINEL = object()

        def worker():
            try:
                response = _run_triage_request(request, request_id, on_event=q.put)
                q.put({"type": "complete", "response": response.model_dump()})
            except HTTPException as e:
                q.put({"type": "error", "message": str(e.detail)})
            except Exception as e:  # keep the stream alive; report, don't crash it
                q.put({"type": "error", "message": str(e)})
            finally:
                q.put(SENTINEL)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        try:
            while True:
                item = await run_in_threadpool(q.get)
                if item is SENTINEL:
                    break
                yield f"data: {json.dumps(item)}\n\n"
        finally:
            _triage_slots.release()

    return StreamingResponse(event_generator(), media_type="text/event-stream")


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


@app.get("/api/eval/results")
def api_eval_results() -> dict:
    """Backs the eval dashboard. Reads eval/results.json, written by run_eval.py."""
    path = EVAL_DIR / "results.json"
    if not path.exists():
        raise HTTPException(
            status_code=404,
            detail="No eval results yet — run `python -m eval.run_eval` first.",
        )
    return json.loads(path.read_text(encoding="utf-8"))


@app.get("/api/reports")
def api_list_reports() -> list[dict]:
    """Backs the history browser: metadata for every logged /triage run, newest first."""
    if not LOG_DIR.exists():
        return []
    entries = []
    for path in sorted(LOG_DIR.glob("triage-*.json"), reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        report = data.get("report", {})
        stamp = path.stem.removeprefix("triage-")
        entries.append(
            {
                "filename": path.name,
                "timestamp": stamp,
                "issue_url": data.get("issue_url", ""),
                "confidence": report.get("confidence", "low"),
            }
        )
    return entries


@app.get("/api/reports/{filename}")
def api_get_report(filename: str) -> dict:
    """A single logged report, for the history browser's detail view."""
    path = (LOG_DIR / filename).resolve()
    if path.parent != LOG_DIR.resolve() or not path.is_file():
        raise HTTPException(status_code=404, detail="report not found")
    return json.loads(path.read_text(encoding="utf-8"))
