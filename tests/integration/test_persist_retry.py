from __future__ import annotations

import sqlite3

import aiosqlite
import web.api.v1_upload as upload_api
from web.db.sqlite import _DB_PATH, create_job, get_job
from web.services.jobs import Job, JobStatus


class _DoneRunner:
    def __init__(self, job: Job) -> None:
        self._job = job

    async def run_job(self, job_id: str) -> None:
        self._job.status = JobStatus.DONE
        self._job.result = {"summary": "ok"}

    def get_job(self, job_id: str) -> Job:
        return self._job


async def test_db_uses_wal_journal():
    async with aiosqlite.connect(_DB_PATH) as db, db.execute("PRAGMA journal_mode") as cur:
        assert (await cur.fetchone())[0].lower() == "wal"


async def test_success_result_survives_transient_db_lock(monkeypatch):
    trx_id = "persist-retry-1"
    await create_job(trx_id, "a.pdf")
    monkeypatch.setattr(upload_api, "_PERSIST_RETRY_DELAYS_SECONDS", (0, 0))

    real_update = upload_api.update_job
    calls = []

    async def flaky_update(*args, **kwargs):
        calls.append(kwargs.get("status"))
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        await real_update(*args, **kwargs)

    monkeypatch.setattr(upload_api, "update_job", flaky_update)
    job = Job(job_id=trx_id, filename="a.pdf", file_path="")
    await upload_api._run_and_persist(trx_id, _DoneRunner(job))

    record = await get_job(trx_id)
    # Sebelumnya hasil sukses ditimpa jadi 'fail' dengan pesan "database is locked".
    assert calls == ["success", "success"]
    assert record["status"] == "success"
    assert record["result_json"] == {"summary": "ok"}
