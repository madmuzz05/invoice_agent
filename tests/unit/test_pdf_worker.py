from __future__ import annotations

import asyncio
import operator
import os
import time
from concurrent.futures.process import BrokenProcessPool

import pytest
from web.services import pdf_worker


@pytest.fixture(autouse=True)
def _fresh_pool():
    pdf_worker.shutdown_pdf_worker()
    yield
    pdf_worker.shutdown_pdf_worker()


async def test_runs_function_in_worker_process():
    pid = await pdf_worker.run_in_pdf_worker(os.getpid)
    assert pid != os.getpid()
    assert await pdf_worker.run_in_pdf_worker(operator.add, 2, 3) == 5


async def test_worker_crash_is_raised_and_pool_recovers():
    # Worker mati mendadak (seperti segfault/OOM) → pool rusak; diulang sekali lalu diteruskan.
    with pytest.raises(BrokenProcessPool):
        await pdf_worker.run_in_pdf_worker(os._exit, 1)
    # Pool dibuat ulang otomatis untuk tugas berikutnya.
    assert await pdf_worker.run_in_pdf_worker(operator.mul, 4, 5) == 20


async def test_pool_recycling_under_parallel_load_does_not_deadlock(monkeypatch):
    # Regresi: max_tasks_per_child membuat pool menggantung saat worker keluar di
    # tengah tugas paralel. Daur ulang (pool diganti) harus tetap menyelesaikan semua.
    monkeypatch.setattr(pdf_worker, "PDF_WORKER_MAX_TASKS", 2)
    results = await asyncio.wait_for(
        asyncio.gather(*(pdf_worker.run_in_pdf_worker(time.sleep, 0.01) for _ in range(40))),
        60,
    )
    assert len(results) == 40


async def test_hung_task_times_out_and_pool_recovers(monkeypatch):
    monkeypatch.setattr(pdf_worker, "PDF_WORKER_TIMEOUT_SECONDS", 2)
    with pytest.raises(TimeoutError):
        await pdf_worker.run_in_pdf_worker(time.sleep, 60)
    # Worker yang menggantung dimatikan; pool baru melayani tugas berikutnya.
    assert await pdf_worker.run_in_pdf_worker(operator.add, 1, 1) == 2
