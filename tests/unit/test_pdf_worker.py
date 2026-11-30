from __future__ import annotations

import operator
import os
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
