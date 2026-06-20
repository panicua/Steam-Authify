from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class ConfirmationItem(BaseModel):
    id: str
    nonce: str
    type: int
    type_name: str
    creator_id: str
    headline: str
    summary: list[str] = []
    icon: str | None = None
    created_at: datetime | None = None


class ConfirmationListResponse(BaseModel):
    account_id: int
    account_name: str
    confirmations: list[ConfirmationItem]
    fetched_at: datetime


class ConfirmationActionRequest(BaseModel):
    # max_length is a fixed abuse ceiling; the effective (configurable) limit is
    # enforced in the endpoint via settings.STEAM_CONFIRMATION_BATCH_MAX.
    confirmation_ids: list[str] = Field(min_length=1, max_length=500)
    action: Literal["accept", "decline"]


class ConfirmationResult(BaseModel):
    id: str
    success: bool
    error: str | None = None


class ConfirmationActionResponse(BaseModel):
    results: list[ConfirmationResult]


class BatchJobStartResponse(BaseModel):
    """Returned when a bulk confirmation job is accepted for background processing."""
    job_id: str
    account_id: int
    status: str
    total: int


class BatchJobStatusResponse(BaseModel):
    """Progress snapshot polled by the frontend while a batch job runs."""
    job_id: str
    account_id: int
    status: str  # pending | running | done
    total: int
    completed: int
    succeeded: int
    failed: int
    error: str | None = None
    results: list[ConfirmationResult] = []


class SessionLoginRequest(BaseModel):
    password: str = Field(min_length=1)


class SessionStatusResponse(BaseModel):
    has_session: bool
    is_valid: bool | None = None
    expires_at: datetime | None = None
