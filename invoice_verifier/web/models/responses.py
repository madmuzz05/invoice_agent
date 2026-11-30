from __future__ import annotations

from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: str
    jobs_active: int
    jobs_running: int = 0
    jobs_pending: int = 0
