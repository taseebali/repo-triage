"""Pydantic models for the /triage request and response."""

from typing import Literal, Optional

from pydantic import BaseModel, Field


class TriageRequest(BaseModel):
    issue_url: str = Field(..., description="GitHub issue (or PR) URL")
    repo_url: Optional[str] = Field(
        None,
        description="Repo URL; inferred from issue_url if omitted",
    )


class TriageReport(BaseModel):
    """The structured report the agent must produce (PROJECT.md section 1)."""

    likely_root_cause: str
    affected_files: list[str]
    suggested_fix_approach: str
    confidence: Literal["low", "medium", "high"]
    reasoning_trace: list[str]


class TriageResponse(TriageReport):
    """Report plus run metadata the eval script needs (avg tool calls per case)."""

    tool_calls_used: int
    budget_exhausted: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
