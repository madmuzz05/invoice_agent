"""Proses terpisah untuk kerja PyMuPDF/OCR (baca PDF, OCR Tesseract, render, forensik).

Kenapa proses, bukan thread:
- PyMuPDF memegang GIL selama panggilan C (OCR satu halaman bisa ±1 detik atau lebih).
  Di thread, event loop tetap tertahan sehingga request /upload & /health timeout dan
  commit SQLite tertunda ("database is locked").
- PyMuPDF tidak thread-safe; beberapa thread fitz bersamaan bisa membuat proses crash.
- Crash (segfault) atau lonjakan memori hanya mematikan worker, bukan server API.
  Worker didaur ulang berkala supaya memori MuPDF/Tesseract dikembalikan ke OS.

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

from web.config import PDF_WORKER_MAX_TASKS, PDF_WORKERS

logger = logging.getLogger(__name__)

T = TypeVar("T")

_lock = threading.Lock()
_executor: ProcessPoolExecutor | None = None


def _get_executor() -> ProcessPoolExecutor:
    global _executor
    with _lock:
        if _executor is None:
            _executor = ProcessPoolExecutor(
                max_workers=PDF_WORKERS,
                # spawn: worker bersih, tidak mewarisi thread/event loop proses API.
                mp_context=multiprocessing.get_context("spawn"),
                max_tasks_per_child=PDF_WORKER_MAX_TASKS,
            )
        return _executor


def _discard_executor(broken: ProcessPoolExecutor) -> None:
    global _executor
    with _lock:
        if _executor is broken:
            _executor = None
    broken.shutdown(wait=False, cancel_futures=True)


async def run_in_pdf_worker(func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Jalankan `func(*args, **kwargs)` di worker PDF tanpa memblokir event loop.

    Bila pool rusak (worker mati mendadak), pool dibuat ulang dan tugas diulang
    sekali: job lain yang kebetulan berjalan di pool yang sama tetap selesai,
    sedangkan file yang memang membuat MuPDF crash akan gagal lagi dan diteruskan.
    """
    call = functools.partial(func, *args, **kwargs)
    loop = asyncio.get_running_loop()
    for attempt in (1, 2):
        executor = _get_executor()
        try:
            return await loop.run_in_executor(executor, call)
        except BrokenProcessPool:
            _discard_executor(executor)
            if attempt == 2:
                raise
            logger.error(
                "Worker PDF mati saat menjalankan %s, pool dibuat ulang dan tugas diulang.",
                getattr(func, "__name__", func),
            )
    raise RuntimeError("unreachable")


def shutdown_pdf_worker() -> None:
    global _executor
    with _lock:
        executor, _executor = _executor, None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)
