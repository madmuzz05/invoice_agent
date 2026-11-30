"""Proses terpisah untuk kerja PyMuPDF/OCR (baca PDF, OCR Tesseract, render, forensik).

Kenapa proses, bukan thread:
- PyMuPDF memegang GIL selama panggilan C (OCR satu halaman bisa ±1 detik atau lebih).
  Di thread, event loop tetap tertahan sehingga request /upload & /health timeout dan
  commit SQLite tertunda ("database is locked").
- PyMuPDF tidak thread-safe; beberapa thread fitz bersamaan bisa membuat proses crash.
- Crash (segfault) atau lonjakan memori hanya mematikan worker, bukan server API.

Daur ulang worker (melepas memori MuPDF/Tesseract) dilakukan dengan mengganti pool
setelah sekian tugas, BUKAN lewat `max_tasks_per_child`: opsi itu deadlock di CPython
saat ada tugas paralel ketika worker keluar (gh-115634) — pool berhenti mengambil
tugas, semua job menggantung tanpa error.

Fungsi yang dijalankan harus top-level (bisa di-pickle), argumen & hasilnya juga.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import multiprocessing
import threading
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Any, TypeVar

from web.config import PDF_WORKER_MAX_TASKS, PDF_WORKER_TIMEOUT_SECONDS, PDF_WORKERS

logger = logging.getLogger(__name__)

T = TypeVar("T")

_lock = threading.Lock()
_executor: ProcessPoolExecutor | None = None
_submitted = 0
# Batas tugas yang sedang berjalan = jumlah worker, supaya timeout mengukur waktu
# kerja (bukan antre) dan pool lama yang sedang didaur ulang tidak menambah beban.
_slots: asyncio.Semaphore | None = None
_slots_loop: asyncio.AbstractEventLoop | None = None


def _get_slots() -> asyncio.Semaphore:
    global _slots, _slots_loop
    loop = asyncio.get_running_loop()
    if _slots is None or _slots_loop is not loop:
        _slots, _slots_loop = asyncio.Semaphore(PDF_WORKERS), loop
    return _slots


def _get_executor() -> ProcessPoolExecutor:
    global _executor, _submitted
    with _lock:
        if _executor is not None and _submitted >= PDF_WORKER_MAX_TASKS * PDF_WORKERS:
            # Pool lama menyelesaikan tugas yang sudah masuk lalu worker-nya keluar.
            _executor.shutdown(wait=False)
            _executor = None
        if _executor is None:
            _executor = ProcessPoolExecutor(
                max_workers=PDF_WORKERS,
                # spawn: worker bersih, tidak mewarisi thread/event loop proses API.
                mp_context=multiprocessing.get_context("spawn"),
            )
            _submitted = 0
        _submitted += 1
        return _executor


def _discard_executor(broken: ProcessPoolExecutor) -> None:
    global _executor
    with _lock:
        if _executor is broken:
            _executor = None
    broken.shutdown(wait=False, cancel_futures=True)


def _kill_executor(executor: ProcessPoolExecutor) -> None:
    """Matikan paksa worker pool (mis. OCR menggantung). Tugas lain yang sedang
    berjalan di pool ini mendapat BrokenProcessPool dan diulang di pool baru."""
    processes = list((getattr(executor, "_processes", None) or {}).values())
    _discard_executor(executor)
    for process in processes:
        try:
            process.kill()
        except Exception:
            logger.debug("Gagal mematikan worker PDF %s", process.pid, exc_info=True)


async def run_in_pdf_worker(func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Jalankan `func(*args, **kwargs)` di worker PDF tanpa memblokir event loop.

    Bila pool rusak (worker mati mendadak), pool dibuat ulang dan tugas diulang
    sekali: job lain yang kebetulan berjalan di pool yang sama tetap selesai,
    sedangkan file yang memang membuat MuPDF crash akan gagal lagi dan diteruskan.
    Tugas yang melebihi PDF_WORKER_TIMEOUT_SECONDS dihentikan (worker dimatikan)
    dan TimeoutError diteruskan, supaya job tidak menggantung selamanya.
    """
    call = functools.partial(func, *args, **kwargs)
    name = getattr(func, "__name__", func)
    loop = asyncio.get_running_loop()
    async with _get_slots():
        for attempt in (1, 2):
            executor = _get_executor()
            try:
                return await asyncio.wait_for(
                    loop.run_in_executor(executor, call), PDF_WORKER_TIMEOUT_SECONDS
                )
            except TimeoutError:
                logger.error(
                    "Worker PDF menjalankan %s lebih dari %.0f detik, worker dimatikan.",
                    name, PDF_WORKER_TIMEOUT_SECONDS,
                )
                _kill_executor(executor)
                raise TimeoutError(
                    f"Pembacaan dokumen ({name}) melebihi {PDF_WORKER_TIMEOUT_SECONDS:.0f} detik."
                ) from None
            except BrokenProcessPool:
                _discard_executor(executor)
                if attempt == 2:
                    raise
                logger.error(
                    "Worker PDF mati saat menjalankan %s, pool dibuat ulang dan tugas diulang.",
                    name,
                )
    raise RuntimeError("unreachable")


def shutdown_pdf_worker() -> None:
    global _executor
    with _lock:
        executor, _executor = _executor, None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)
