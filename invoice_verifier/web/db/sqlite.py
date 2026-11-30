from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from web.config import SQLITE_BUSY_TIMEOUT_SECONDS, SQLITE_DB_PATH
from web.services.job_errors import JOB_INTERRUPTED

logger = logging.getLogger(__name__)

_DB_PATH = Path(SQLITE_DB_PATH)

_DDL = """
CREATE TABLE IF NOT EXISTS upload_jobs (
    trx_id        TEXT PRIMARY KEY,
    status        TEXT NOT NULL DEFAULT 'progress',
    filename      TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    result_json   TEXT,
    error_message TEXT,
    error_code    TEXT
);
CREATE INDEX IF NOT EXISTS idx_upload_jobs_status ON upload_jobs(status);
"""


def _connect() -> aiosqlite.Connection:
    """Koneksi dengan busy timeout: saat DB sedang dikunci penulis lain, tunggu
    hingga SQLITE_BUSY_TIMEOUT_SECONDS alih-alih langsung "database is locked"."""
    return aiosqlite.connect(_DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)


async def init_db() -> None:
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    async with _connect() as db:
        # WAL: pembaca tidak memblokir penulis (dan sebaliknya); persisten di file DB.
        await db.execute("PRAGMA journal_mode=WAL")
        await db.executescript(_DDL)
        await _ensure_columns(db)
        await db.commit()
    logger.info("SQLite DB initialized at %s", _DB_PATH)
    await _recover_stale_jobs()


async def _ensure_columns(db) -> None:
    """Tambah kolom baru pada DB lama (CREATE TABLE IF NOT EXISTS tidak menambahkannya)."""
    async with db.execute("PRAGMA table_info(upload_jobs)") as cursor:
        columns = {row[1] for row in await cursor.fetchall()}
    if "error_code" not in columns:
        await db.execute("ALTER TABLE upload_jobs ADD COLUMN error_code TEXT")


async def _recover_stale_jobs() -> None:
    """Mark jobs that were left in 'progress' from a previous process as failed."""
    now = datetime.now(UTC).isoformat()
    async with _connect() as db:
        result = await db.execute(
            "UPDATE upload_jobs SET status='fail', updated_at=?, error_message=?,"
            " error_code=? WHERE status='progress'",
            (now, "Proses terputus akibat server restart.", JOB_INTERRUPTED),
        )
        await db.commit()
        if result.rowcount:
            logger.warning("Recovered %d stale progress job(s) on startup", result.rowcount)


async def create_job(trx_id: str, filename: str) -> None:
    now = datetime.now(UTC).isoformat()
    async with _connect() as db:
        await db.execute(
            "INSERT INTO upload_jobs (trx_id, status, filename, created_at, updated_at)"
            " VALUES (?, 'progress', ?, ?, ?)",
            (trx_id, filename, now, now),
        )
        await db.commit()


async def get_job(trx_id: str) -> dict | None:
    async with _connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT trx_id, status, filename, created_at, updated_at, result_json,"
            " error_message, error_code FROM upload_jobs WHERE trx_id = ?",
            (trx_id,),
        ) as cursor:
            row = await cursor.fetchone()
    if row is None:
        return None
    record = dict(row)
    if record.get("result_json"):
        try:
            record["result_json"] = json.loads(record["result_json"])
        except (json.JSONDecodeError, TypeError):
            record["result_json"] = None
    return record


async def update_job(
    trx_id: str,
    status: str,
    result_json: dict | None = None,
    error_message: str | None = None,
    error_code: str | None = None,
) -> None:
    now = datetime.now(UTC).isoformat()
    result_str = json.dumps(result_json) if result_json is not None else None
    async with _connect() as db:
        await db.execute(
            "UPDATE upload_jobs SET status=?, updated_at=?, result_json=?, error_message=?,"
            " error_code=? WHERE trx_id=?",
            (status, now, result_str, error_message, error_code, trx_id),
        )
        await db.commit()
