from __future__ import annotations

import asyncio
import logging
import shutil
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, UploadFile
from fastapi import File as FastAPIFile
from fastapi.responses import JSONResponse

from web.config import MAX_UPLOAD_MB, PINTER_TRX_TTL_DAYS, UPLOAD_DIR
from web.db.sqlite import create_job, get_job, update_job
from web.dependencies import get_runner_service
from web.models.v1_upload import ExtractResponse, UploadResponse, V1ApiError
from web.security import verify_api_key
from web.services.job_errors import (
    EXTRACTION_FAILED,
    INVALID_LLM_OUTPUT,
    classify_error,
    http_status_for,
)
from web.services.jobs import JobStatus
from web.services.rate_limit import enforce_upload_rate_limit

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/pinter", tags=["pinter"])

_MAX_BYTES = MAX_UPLOAD_MB * 1024 * 1024
_background_tasks: set[asyncio.Task] = set()
# Jeda retry (detik) saat menyimpan hasil job ke SQLite gagal.
_PERSIST_RETRY_DELAYS_SECONDS = (1.0, 3.0, 10.0)

ALLOWED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg"}


def _validate_magic_bytes(ext: str, file_bytes: bytes) -> bool:
    if ext == ".pdf":
        return len(file_bytes) >= 5 and file_bytes[:4] == b"%PDF"
    if ext == ".png":
        return len(file_bytes) >= 8 and file_bytes[:8] == b"\x89PNG\r\n\x1a\n"
    if ext in (".jpg", ".jpeg"):
        return len(file_bytes) >= 3 and file_bytes[:3] == b"\xff\xd8\xff"
    return False


@router.post(
    "/upload",
    response_model=UploadResponse,
    summary="Upload dokumen invoice (PDF / gambar) untuk diekstraksi",
    description=(
        "PISmart mengirim file PDF atau gambar (PNG, JPG, JPEG) via multipart/form-data. "
        "Response langsung mengembalikan trx_id — proses ekstraksi berjalan di background. "
        "Gunakan GET /api/pinter/extract?trx_id={trx_id} untuk mengambil hasil."
    ),
)
async def upload_document(
    file: UploadFile = FastAPIFile(...),
    runner_service=Depends(get_runner_service),
    _auth: None = Depends(verify_api_key),
    _ratelimit: None = Depends(enforce_upload_rate_limit),
) -> UploadResponse:
    file_bytes = await _read_validated_file(file)

    trx_id = str(uuid.uuid4())
    filename = Path(file.filename or "").name
    dest_path = _persist_upload(trx_id, filename, file_bytes)

    try:
        await create_job(trx_id, filename)
    except Exception as e:
        shutil.rmtree(dest_path.parent, ignore_errors=True)
        logger.error("Gagal simpan job ke DB untuk trx %s: %s", trx_id, e)
        raise V1ApiError(
            500, "Terjadi kesalahan internal. Silakan coba lagi.", "INTERNAL_ERROR"
        ) from e

    logger.info("trx %s: dokumen diterima, memulai document_agent", trx_id)

    runner_service.create_job(
        job_id=trx_id,
        file_path=str(dest_path.resolve()),
        filename=filename,
    )
    _schedule_background(_run_and_persist(trx_id, runner_service))

    return UploadResponse(
        trx_id=trx_id,
        status="progress",
        message="Dokumen diterima dan sedang diproses.",
    )


@router.get(
    "/extract",
    response_model=ExtractResponse,
    summary="Ambil hasil ekstraksi berdasarkan trx_id (query param)",
    description=(
        "Poll endpoint ini setelah POST /upload. "
        "status='progress' artinya masih berjalan. "
        "status='success' artinya data hasil ekstraksi tersedia di field 'data'. "
        "status='fail' artinya ekstraksi gagal. "
        "status='fail' dikembalikan dengan HTTP status error sesuai error_code: "
        "500 EXTRACTION_FAILED, 502 INVALID_LLM_OUTPUT/LLM_UNAVAILABLE/LLM_AUTH_FAILED, "
        "503 LLM_RATE_LIMITED/JOB_INTERRUPTED, 504 LLM_TIMEOUT. "
        f"trx_id kedaluwarsa setelah {PINTER_TRX_TTL_DAYS} hari (error TRX_EXPIRED)."
    ),
    responses={
        code: {"model": ExtractResponse, "description": "Ekstraksi gagal (status='fail')"}
        for code in (500, 502, 503, 504)
    },
)
async def get_extract(
    trx_id: str,
    _auth: None = Depends(verify_api_key),
) -> ExtractResponse | JSONResponse:
    try:
        record = await get_job(trx_id)
    except Exception as e:
        logger.error("Gagal baca DB untuk trx %s: %s", trx_id, e)
        raise V1ApiError(500, "Terjadi kesalahan internal.", "INTERNAL_ERROR") from e

    if record is None:
        raise V1ApiError(404, "Transaction ID tidak ditemukan.", "TRX_NOT_FOUND")

    if _is_expired(record.get("created_at")):
        raise V1ApiError(410, "Transaction ID sudah kedaluwarsa.", "TRX_EXPIRED")

    response = _build_extract_response(trx_id, record)
    if response.status == "fail":
        return JSONResponse(
            status_code=http_status_for(response.error_code),
            content=response.model_dump(),
        )
    return response


async def _read_validated_file(file: UploadFile) -> bytes:
    if not file.filename:
        raise V1ApiError(400, "Field 'file' wajib diisi.", "MISSING_FILE")

    ext = Path(file.filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise V1ApiError(
            400,
            "File harus berformat PDF atau gambar (PNG, JPG, JPEG).",
            "INVALID_FILE_TYPE",
        )

    file_bytes = await file.read()
    if len(file_bytes) > _MAX_BYTES:
        raise V1ApiError(
            413,
            f"Ukuran file melebihi batas maksimum {MAX_UPLOAD_MB} MB.",
            "FILE_TOO_LARGE",
        )
    if not _validate_magic_bytes(ext, file_bytes):
        raise V1ApiError(
            400,
            "File harus berformat PDF atau gambar (PNG, JPG, JPEG).",
            "INVALID_FILE_TYPE",
        )
    return file_bytes


_read_validated_pdf = _read_validated_file


def _persist_upload(trx_id: str, filename: str, file_bytes: bytes) -> Path:
    dest_dir = UPLOAD_DIR / trx_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / filename

    if not dest_path.resolve().is_relative_to(UPLOAD_DIR.resolve()):
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise V1ApiError(400, "Nama file tidak valid.", "INVALID_FILE_TYPE")

    try:
        dest_path.write_bytes(file_bytes)
    except OSError as e:
        shutil.rmtree(dest_dir, ignore_errors=True)
        logger.error("Gagal tulis file untuk trx %s: %s", trx_id, e)
        raise V1ApiError(
            500, "Terjadi kesalahan internal. Silakan coba lagi.", "INTERNAL_ERROR"
        ) from e
    return dest_path


def _schedule_background(coro) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


async def _update_job_with_retry(trx_id: str, **fields) -> None:
    """update_job dengan retry: kegagalan tulis sesaat (mis. DB terkunci) tidak boleh
    membuang hasil ekstraksi yang sudah jadi."""
    for attempt, delay in enumerate((*_PERSIST_RETRY_DELAYS_SECONDS, None), start=1):
        try:
            await update_job(trx_id, **fields)
            return
        except Exception:
            if delay is None:
                raise
            logger.warning(
                "trx %s: simpan status '%s' gagal (percobaan %d), ulangi dalam %.0f detik.",
                trx_id, fields.get("status"), attempt, delay, exc_info=True,
            )
            await asyncio.sleep(delay)


async def _run_and_persist(trx_id: str, runner_service) -> None:
    try:
        await runner_service.run_job(trx_id)
    except Exception as exc:
        logger.exception("run_job gagal untuk trx %s", trx_id)
        await _update_job_with_retry(
            trx_id, status="fail", error_message=str(exc), error_code=classify_error(exc)
        )
        return

    job = runner_service.get_job(trx_id)
    if job and job.status == JobStatus.DONE:
        fields = {"status": "success", "result_json": job.result}
    else:
        fields = {
            "status": "fail",
            "error_message": (job.error if job else None) or "Verifikasi gagal.",
            "error_code": (job.error_code if job else None) or EXTRACTION_FAILED,
        }
    try:
        await _update_job_with_retry(trx_id, **fields)
    except Exception:
        # Status tetap 'progress' di DB: PISmart terus polling, dan saat restart job
        # ditandai JOB_INTERRUPTED sehingga di-upload ulang (tidak dihitung retry).
        logger.exception("trx %s: hasil job tidak bisa disimpan ke DB", trx_id)


def _build_extract_response(trx_id: str, record: dict) -> ExtractResponse:
    status = record["status"]

    if status == "progress":
        return ExtractResponse(
            trx_id=trx_id,
            status="progress",
            message="Dokumen sedang diproses.",
            data=None,
        )

    if status == "fail":
        return ExtractResponse(
            trx_id=trx_id,
            status="fail",
            message=record.get("error_message") or "Ekstraksi gagal.",
            data=None,
            error_code=record.get("error_code") or EXTRACTION_FAILED,
        )

    result_json = record.get("result_json")
    if result_json is None:
        return ExtractResponse(
            trx_id=trx_id,
            status="fail",
            message="Ekstraksi selesai tanpa hasil valid. Silakan upload ulang dokumen.",
            data=None,
            error_code=INVALID_LLM_OUTPUT,
        )

    return ExtractResponse(
        trx_id=trx_id,
        status="success",
        message="Ekstraksi berhasil.",
        data=result_json,
    )


def _is_expired(created_at: str | None) -> bool:
    if not created_at:
        return False
    try:
        created = datetime.fromisoformat(created_at)
    except ValueError:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return datetime.now(UTC) - created > timedelta(days=PINTER_TRX_TTL_DAYS)
