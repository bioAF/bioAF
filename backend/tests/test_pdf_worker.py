"""Native PDF work (PDFium) runs in short-lived worker processes with enforced limits.

Literature uploads, background extraction and Plot Archive thumbnails parse or render untrusted PDFs. Each runs in
its own process: at most a pool's ``max_concurrent`` at once, excess work waits a bounded time and is then refused,
the input and output are capped, a wall-time deadline kills the worker, and a cancelled caller kills and reaps it.
A hanging or crashing native call therefore cannot hold API threads or take down the API process.

Stand-in worker scripts provide the slow, crashing, flooding and signal-killed cases; real PDFs prove the real
workers' output, including result types.
"""

from __future__ import annotations

import asyncio
import io
import os
import sys
import time
from datetime import date

import pytest
from PIL import Image

from app.services import pdf_worker
from app.services.literature import upload_service
from app.services.thumbnail_service import ThumbnailService
from app.services import thumbnail_service
from tests.support.pdf_documents import Page, black_square, build_pdf

_SLOW = (
    "-c",
    "import sys, os, time; sys.stdin.buffer.read(); open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(30)",
)
_CRASH = ("-c", "import sys; sys.stdin.buffer.read(); sys.stderr.write('native fault'); sys.exit(3)")
# Death by signal. SIGKILL rather than os.abort(): the pool treats every signal alike, and SIGABRT
# makes macOS open a crash-reporter dialog for each run of the suite.
_ABORT = ("-c", "import os, signal, sys; sys.stdin.buffer.read(); os.kill(os.getpid(), signal.SIGKILL)")
_FLOOD = ("-c", "import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(b'x' * 5_000_000); sys.stdout.flush()")
_ECHO = ("-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()[::-1])")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _wait_gone(pidfile) -> int:
    deadline = time.monotonic() + 5
    while not pidfile.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    pid = int(pidfile.read_text())
    while _alive(pid) and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    return pid


async def _started(pidfile) -> None:
    deadline = time.monotonic() + 5
    while not (pidfile.exists() and pidfile.read_text()) and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert pidfile.exists()


def _pool(args, **limits) -> pdf_worker.PdfWorkerPool:
    settings = {
        "max_concurrent": 2,
        "queue_wait_seconds": 0.0,
        "timeout_seconds": 30.0,
        "max_output_bytes": 1_000_000,
        "max_input_bytes": 1_000_000,
    }
    settings.update(limits)
    return pdf_worker.PdfWorkerPool(name=f"test-{id(args)}-{time.monotonic_ns()}", args=args, **settings)


# -- the runner --


@pytest.mark.asyncio
async def test_the_worker_gets_the_input_and_its_output_is_returned():
    assert await _pool(_ECHO).run(b"abc") == b"cba"


@pytest.mark.asyncio
async def test_a_failed_worker_is_an_error_carrying_its_stderr():
    with pytest.raises(pdf_worker.PdfWorkerError, match="native fault"):
        await _pool(_CRASH).run(b"%PDF-1.4")


@pytest.mark.asyncio
async def test_a_signal_killed_worker_is_an_error():
    with pytest.raises(pdf_worker.PdfWorkerError):
        await _pool(_ABORT).run(b"%PDF-1.4")


@pytest.mark.asyncio
async def test_an_overrunning_worker_is_killed_at_its_deadline(tmp_path):
    pidfile = tmp_path / "pid"
    pool = _pool((*_SLOW, str(pidfile)), timeout_seconds=0.5)
    started = time.monotonic()
    with pytest.raises(pdf_worker.PdfWorkerError, match="time"):
        await pool.run(b"%PDF-1.4")
    assert time.monotonic() - started < 5
    assert not _alive(await _wait_gone(pidfile))
    assert pool.running == 0


@pytest.mark.asyncio
async def test_output_beyond_the_cap_kills_the_worker():
    pool = _pool(_FLOOD, max_output_bytes=100_000)
    with pytest.raises(pdf_worker.PdfWorkerError, match="output"):
        await pool.run(b"%PDF-1.4")
    assert pool.running == 0


@pytest.mark.asyncio
async def test_input_beyond_the_cap_is_refused_without_a_worker(tmp_path):
    pidfile = tmp_path / "pid"
    pool = _pool((*_SLOW, str(pidfile)), max_input_bytes=10)
    with pytest.raises(pdf_worker.PdfWorkerError, match="input"):
        await pool.run(b"x" * 11)
    await asyncio.sleep(0.2)
    assert not pidfile.exists()


@pytest.mark.asyncio
async def test_a_cancelled_caller_kills_and_reaps_the_worker(tmp_path):
    pidfile = tmp_path / "pid"
    pool = _pool((*_SLOW, str(pidfile)))
    task = asyncio.create_task(pool.run(b"%PDF-1.4"))
    await _started(pidfile)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not _alive(await _wait_gone(pidfile))
    assert pool.running == 0


@pytest.mark.asyncio
async def test_work_beyond_the_limit_waits_a_bounded_time_then_is_refused(tmp_path):
    pool = _pool((*_SLOW, str(tmp_path / "pid")), max_concurrent=1, queue_wait_seconds=0.3)
    first = asyncio.create_task(pool.run(b"%PDF-1.4"))
    await _started(tmp_path / "pid")
    started = time.monotonic()
    with pytest.raises(pdf_worker.PdfWorkerBusy):
        await pool.run(b"%PDF-1.4")
    assert 0.25 < time.monotonic() - started < 3
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    assert pool.running == 0


@pytest.mark.asyncio
async def test_a_waiting_caller_runs_once_a_slot_frees(tmp_path):
    pool = _pool((*_SLOW, str(tmp_path / "pid")), max_concurrent=1, queue_wait_seconds=5)
    first = asyncio.create_task(pool.run(b"%PDF-1.4"))
    await _started(tmp_path / "pid")
    pool.args = _ECHO
    second = asyncio.create_task(pool.run(b"ab"))
    await asyncio.sleep(0.2)
    assert not second.done()
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    assert await asyncio.wait_for(second, 5) == b"ba"
    assert pool.running == 0


@pytest.mark.asyncio
async def test_capacity_recovers_after_cancelled_and_timed_out_work(tmp_path):
    pool = _pool((*_SLOW, str(tmp_path / "pid")), max_concurrent=2, timeout_seconds=0.5)
    cancelled = asyncio.create_task(pool.run(b"%PDF-1.4"))
    await _started(tmp_path / "pid")
    cancelled.cancel()
    timed_out = await asyncio.gather(cancelled, pool.run(b"%PDF-1.4"), return_exceptions=True)
    assert isinstance(timed_out[0], asyncio.CancelledError)
    assert isinstance(timed_out[1], pdf_worker.PdfWorkerError)
    assert pool.running == 0
    pool.args = _ECHO
    assert await asyncio.gather(pool.run(b"12"), pool.run(b"34")) == [b"21", b"43"]


# -- literature upload extraction --


_ARTICLE = (
    "doi.org/10.5555/worker-1\nAbstract: Single-cell profiling of 24 pancreatic tumours shows that subclonal "
    "populations differ\nin their response to TGF-beta signalling, which suggests therapeutic windows for\n"
    "combination targeting in the clinic.\nIntroduction follows."
)


def _article() -> bytes:
    return build_pdf(
        _ARTICLE, metadata={"Title": "Worker Study", "Author": "Chen, Sarah", "CreationDate": "D:20240512093000Z"}
    )


@pytest.mark.asyncio
async def test_upload_prefill_parses_in_a_worker_and_keeps_result_types():
    result = await upload_service.extract_basic(_article())
    assert result["title"] == "Worker Study"
    assert result["authors"] == [{"given": "Sarah", "family": "Chen"}]
    assert result["doi"] == "10.5555/worker-1"
    assert result["publication_date"] == date(2024, 5, 12)
    assert result["page_count"] == 1
    assert result["full_text"].startswith("[Page 1]")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args", [_CRASH, _ABORT, _FLOOD, ("-c", "print('not json')")], ids=["exit", "abort", "flood", "junk"]
)
async def test_upload_prefill_falls_back_to_the_empty_result_when_the_worker_fails(monkeypatch, args):
    monkeypatch.setattr(upload_service.UPLOAD_PARSES, "args", args)
    monkeypatch.setattr(upload_service.UPLOAD_PARSES, "max_output_bytes", 100_000)
    result = await upload_service.extract_basic(_article())
    assert result["title"] is None
    assert result["publication_date"] is None
    assert result["page_count"] == 0
    assert upload_service.UPLOAD_PARSES.running == 0


@pytest.mark.asyncio
async def test_upload_prefill_falls_back_when_the_worker_overruns(monkeypatch, tmp_path):
    pidfile = tmp_path / "pid"
    monkeypatch.setattr(upload_service.UPLOAD_PARSES, "args", (*_SLOW, str(pidfile)))
    monkeypatch.setattr(upload_service.UPLOAD_PARSES, "timeout_seconds", 0.5)
    result = await upload_service.extract_basic(_article())
    assert result["page_count"] == 0
    assert not _alive(await _wait_gone(pidfile))


@pytest.mark.asyncio
async def test_a_cancelled_upload_kills_its_parse_worker(monkeypatch, tmp_path):
    pidfile = tmp_path / "pid"
    monkeypatch.setattr(upload_service.UPLOAD_PARSES, "args", (*_SLOW, str(pidfile)))
    task = asyncio.create_task(upload_service.extract_basic(_article()))
    await _started(pidfile)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not _alive(await _wait_gone(pidfile))
    assert upload_service.UPLOAD_PARSES.running == 0


@pytest.mark.asyncio
async def test_upload_prefill_falls_back_when_parsing_stays_saturated(monkeypatch, tmp_path):
    pool = upload_service.UPLOAD_PARSES
    monkeypatch.setattr(pool, "args", (*_SLOW, str(tmp_path / "pid")))
    monkeypatch.setattr(pool, "queue_wait_seconds", 0.3)
    held = [asyncio.create_task(pool.run(b"%PDF-1.4")) for _ in range(pool.max_concurrent)]
    await _started(tmp_path / "pid")
    await asyncio.sleep(0.2)
    result = await upload_service.extract_basic(_article())
    assert result["page_count"] == 0
    for t in held:
        t.cancel()
    await asyncio.gather(*held, return_exceptions=True)
    monkeypatch.setattr(pool, "args", upload_service.UPLOAD_PARSES_ARGS)
    assert (await upload_service.extract_basic(_article()))["title"] == "Worker Study"


@pytest.mark.asyncio
async def test_upload_parse_limits_are_concrete():
    pool = upload_service.UPLOAD_PARSES
    assert pool.max_concurrent == 2
    assert pool.timeout_seconds == 60
    assert pool.max_input_bytes == pdf_worker.MAX_PDF_INPUT_BYTES
    assert pool.max_output_bytes == 16 * 1024 * 1024


# -- plot thumbnails --


@pytest.mark.asyncio
async def test_a_thumbnail_is_rendered_in_a_worker():
    png = await ThumbnailService.render_in_worker(
        build_pdf(Page(width=200, height=100, drawing=black_square(0, 0, 50)))
    )
    image = Image.open(io.BytesIO(png))
    assert abs(image.size[0] - 417) <= 1 and abs(image.size[1] - 208) <= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("pdf_bytes", [b"not a pdf", build_pdf()], ids=["garbage", "zero-pages"])
async def test_an_unrenderable_document_has_no_thumbnail(pdf_bytes):
    assert await ThumbnailService.render_in_worker(pdf_bytes) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [_CRASH, _ABORT, _FLOOD], ids=["exit", "abort", "flood"])
async def test_a_failed_thumbnail_worker_means_no_thumbnail(monkeypatch, args):
    monkeypatch.setattr(thumbnail_service.THUMBNAIL_RENDERS, "args", args)
    monkeypatch.setattr(thumbnail_service.THUMBNAIL_RENDERS, "max_output_bytes", 100_000)
    assert await ThumbnailService.render_in_worker(build_pdf("x")) is None
    assert thumbnail_service.THUMBNAIL_RENDERS.running == 0


@pytest.mark.asyncio
async def test_a_cancelled_thumbnail_kills_its_worker(monkeypatch, tmp_path):
    pidfile = tmp_path / "pid"
    monkeypatch.setattr(thumbnail_service.THUMBNAIL_RENDERS, "args", (*_SLOW, str(pidfile)))
    task = asyncio.create_task(ThumbnailService.render_in_worker(build_pdf("x")))
    await _started(pidfile)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not _alive(await _wait_gone(pidfile))
    assert thumbnail_service.THUMBNAIL_RENDERS.running == 0


@pytest.mark.asyncio
async def test_thumbnail_limits_are_concrete():
    pool = thumbnail_service.THUMBNAIL_RENDERS
    assert pool.max_concurrent == 2
    assert pool.timeout_seconds == 60
    assert pool.max_input_bytes == pdf_worker.MAX_PDF_INPUT_BYTES
    assert pool.max_output_bytes == 16 * 1024 * 1024


_FINITE_OUTPUT = ("-c", "import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(b'y' * 1024)")


@pytest.mark.asyncio
async def test_oversized_output_from_an_already_exited_worker_is_the_output_error():
    """The worker can exit before its buffered output is read; reaching the cap then must not raise."""
    import sys

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        *_FINITE_OUTPUT,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    proc.stdin.close()
    await proc.wait()
    assert await pdf_worker._read_capped(proc, 128) is None


@pytest.mark.asyncio
async def test_a_finite_oversized_output_falls_back_and_the_next_job_succeeds(monkeypatch):
    pool = _pool(_FINITE_OUTPUT, max_output_bytes=128)
    with pytest.raises(pdf_worker.PdfWorkerError, match="output"):
        await pool.run(b"%PDF-1.4")
    monkeypatch.setattr(upload_service.UPLOAD_PARSES, "args", _FINITE_OUTPUT)
    monkeypatch.setattr(upload_service.UPLOAD_PARSES, "max_output_bytes", 128)
    assert (await upload_service.extract_basic(_article()))["page_count"] == 0
    monkeypatch.setattr(upload_service.UPLOAD_PARSES, "args", upload_service.UPLOAD_PARSES_ARGS)
    monkeypatch.setattr(upload_service.UPLOAD_PARSES, "max_output_bytes", 16 * 1024 * 1024)
    assert (await upload_service.extract_basic(_article()))["title"] == "Worker Study"
    assert pool.running == 0 and upload_service.UPLOAD_PARSES.running == 0


@pytest.mark.asyncio
async def test_the_parse_worker_keeps_math_symbols_and_genuine_operators():
    pdf = build_pdf(
        Page(
            text="Genuine values: a > 0 and b = 10 > 9",
            runs=(("text", "p"), ("symbol", "0"), ("text", "x and d(z)"), ("symbol", ">"), ("text", "q(x) > 0")),
        )
    )
    text = (await upload_service.parse_in_worker(pdf))["full_text"]
    assert "Genuine values: a > 0 and b = 10 > 9" in text
    assert "p\u2032x and d(z)\u22a4q(x) > 0" in text


# -- memory --

_ALLOCATE = ("-c", "import sys; sys.stdin.buffer.read(); data = bytearray(1536 * 1024 * 1024); print(len(data))")
_LINUX = sys.platform.startswith("linux")


def test_memory_limits_are_concrete():
    mib = 1024 * 1024
    assert pdf_worker.worker_memory_limit(0) == 192 * mib
    assert pdf_worker.worker_memory_limit(10 * mib) == 222 * mib
    assert pdf_worker.MAX_WORKER_MEMORY_BYTES == 768 * mib
    # The largest permitted input still fits the budget on its own.
    largest = pdf_worker.MAX_PDF_INPUT_BYTES
    assert pdf_worker.worker_memory_limit(largest) + largest <= pdf_worker.MAX_WORKER_MEMORY_BYTES


@pytest.mark.asyncio
@pytest.mark.skipif(not _LINUX, reason="RLIMIT_AS can only be lowered on Linux (production and CI)")
async def test_a_worker_that_exceeds_its_memory_limit_fails_and_capacity_recovers():
    pool = _pool(_ALLOCATE, timeout_seconds=30)
    started = time.monotonic()
    with pytest.raises(pdf_worker.PdfWorkerError):
        await pool.run(b"%PDF-1.4")
    assert time.monotonic() - started < 10, "the allocation must fail at the limit, not at the deadline"
    assert pool.running == 0
    assert pdf_worker.reserved_memory() == 0
    pool.args = _ECHO
    assert await pool.run(b"ok") == b"ko"


@pytest.mark.asyncio
@pytest.mark.skipif(not _LINUX, reason="RLIMIT_AS can only be lowered on Linux (production and CI)")
async def test_the_real_parse_worker_runs_within_its_memory_limit():
    assert (await upload_service.parse_in_worker(_article()))["title"] == "Worker Study"


@pytest.mark.asyncio
async def test_work_beyond_the_memory_budget_waits_then_is_refused(monkeypatch, tmp_path):
    mib = 1024 * 1024
    monkeypatch.setattr(pdf_worker, "MAX_WORKER_MEMORY_BYTES", pdf_worker.worker_memory_limit(0) + 1 * mib)
    first_pool = _pool((*_SLOW, str(tmp_path / "pid")))
    second_pool = _pool(_ECHO, queue_wait_seconds=0.3)
    first = asyncio.create_task(first_pool.run(b"%PDF-1.4"))
    await _started(tmp_path / "pid")
    started = time.monotonic()
    with pytest.raises(pdf_worker.PdfWorkerBusy):
        await second_pool.run(b"%PDF-1.4")
    assert 0.25 < time.monotonic() - started < 3
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    assert pdf_worker.reserved_memory() == 0
    assert await second_pool.run(b"ab") == b"ba"


@pytest.mark.asyncio
async def test_open_access_parsing_is_refused_when_the_memory_budget_is_spent(monkeypatch, tmp_path):
    from app.services.literature import fulltext_service

    small = len(b"%PDF-1.4")
    budget = pdf_worker.MAX_WORKER_MEMORY_BYTES
    monkeypatch.setattr(pdf_worker, "MAX_WORKER_MEMORY_BYTES", pdf_worker.worker_memory_limit(small) + small)
    holder = _pool((*_SLOW, str(tmp_path / "pid")))
    held = asyncio.create_task(holder.run(b"%PDF-1.4"))
    await _started(tmp_path / "pid")
    with pytest.raises(fulltext_service.PdfParserBusy):
        await fulltext_service.parse_pdf(_article())
    held.cancel()
    await asyncio.gather(held, return_exceptions=True)
    assert fulltext_service._parses_running == 0
    assert pdf_worker.reserved_memory() == 0
    monkeypatch.setattr(pdf_worker, "MAX_WORKER_MEMORY_BYTES", budget)
    assert (await fulltext_service.parse_pdf(_article()))["doi"] == "10.5555/worker-1"


@pytest.mark.asyncio
async def test_waiting_input_beyond_its_cap_is_refused_at_once(monkeypatch, tmp_path):
    monkeypatch.setattr(pdf_worker, "MAX_WAITING_INPUT_BYTES", 10)
    pool = _pool((*_SLOW, str(tmp_path / "pid")), max_concurrent=1, queue_wait_seconds=5)
    first = asyncio.create_task(pool.run(b"%PDF-1.4"))
    await _started(tmp_path / "pid")
    started = time.monotonic()
    with pytest.raises(pdf_worker.PdfWorkerBusy):
        await pool.run(b"x" * 11)
    assert time.monotonic() - started < 1
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    assert pdf_worker.waiting_input_bytes() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("in_form", [False, True], ids=["page-resources", "form-xobject"])
async def test_the_parse_worker_corrects_each_font_by_its_own_identity(in_form):
    runs = (
        ("text", "p"),
        ("symbol", "0"),
        ("text", " and genuine zero: "),
        ("symbol_mapped", "0"),
        ("text", " d(z)"),
        ("symbol", ">"),
        ("text", "q(x)"),
    )
    text = (await upload_service.parse_in_worker(build_pdf(Page(runs=runs, runs_in_form=in_form))))["full_text"]
    assert "p\u2032 and genuine zero: 0 d(z)\u22a4q(x)" in text


@pytest.mark.asyncio
async def test_input_waiting_for_memory_still_counts_against_the_waiting_cap(monkeypatch, tmp_path):
    small = len(b"%PDF-1.4")
    monkeypatch.setattr(pdf_worker, "MAX_WAITING_INPUT_BYTES", 8)
    monkeypatch.setattr(pdf_worker, "MAX_WORKER_MEMORY_BYTES", pdf_worker.worker_memory_limit(small) + small)
    holder_pool = _pool((*_SLOW, str(tmp_path / "pid")))
    holder = asyncio.create_task(holder_pool.run(b"%PDF-1.4"))
    await _started(tmp_path / "pid")

    other = _pool(_ECHO, max_concurrent=2, queue_wait_seconds=5)  # free slots, but no memory
    first = asyncio.create_task(other.run(b"12345678"))
    await asyncio.sleep(0.2)
    assert not first.done()
    assert pdf_worker.waiting_input_bytes() == 8
    started = time.monotonic()
    with pytest.raises(pdf_worker.PdfWorkerBusy):
        await other.run(b"abcdefgh")
    assert time.monotonic() - started < 1

    holder.cancel()
    await asyncio.gather(holder, return_exceptions=True)
    assert await asyncio.wait_for(first, 5) == b"87654321"
    assert pdf_worker.waiting_input_bytes() == 0
    assert pdf_worker.reserved_memory() == 0
    assert await other.run(b"ab") == b"ba"


@pytest.mark.asyncio
async def test_a_caller_cancelled_while_waiting_for_memory_releases_its_waiting_charge(monkeypatch, tmp_path):
    small = len(b"%PDF-1.4")
    monkeypatch.setattr(pdf_worker, "MAX_WORKER_MEMORY_BYTES", pdf_worker.worker_memory_limit(small) + small)
    holder = asyncio.create_task(_pool((*_SLOW, str(tmp_path / "pid"))).run(b"%PDF-1.4"))
    await _started(tmp_path / "pid")
    waiter = asyncio.create_task(_pool(_ECHO, queue_wait_seconds=5).run(b"12345678"))
    await asyncio.sleep(0.2)
    assert pdf_worker.waiting_input_bytes() == 8
    waiter.cancel()
    await asyncio.gather(waiter, return_exceptions=True)
    assert pdf_worker.waiting_input_bytes() == 0
    holder.cancel()
    await asyncio.gather(holder, return_exceptions=True)
    assert pdf_worker.reserved_memory() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("in_form", [False, True], ids=["page-resources", "form-xobject"])
@pytest.mark.parametrize(
    ("other_font", "expected"),
    [
        ("symbol_shared_prime", "p\u2032 and other: \u2032"),
        ("symbol_shared_zero", "p\u2032 and other: 0"),
    ],
    ids=["explicit-prime", "genuine-zero"],
)
async def test_font_dictionaries_sharing_one_program_each_keep_their_own_mapping(in_form, other_font, expected):
    # Both dictionaries embed the same program (code 48 = prime); only the other one has a /ToUnicode.
    runs = (("text", "p"), ("symbol", "0"), ("text", " and other: "), (other_font, "0"))
    text = (await upload_service.parse_in_worker(build_pdf(Page(runs=runs, runs_in_form=in_form))))["full_text"]
    assert expected in text


@pytest.mark.asyncio
@pytest.mark.parametrize("encryption", ["rc4", "aes128", "aes256"])
@pytest.mark.parametrize("in_form", [False, True], ids=["page-resources", "form-xobject"])
async def test_math_symbols_survive_in_documents_encrypted_with_an_owner_password_only(encryption, in_form):
    # Readable without a password, as many published PDFs are; the font update must be encrypted like the rest.
    runs = (("text", "p"), ("symbol", "0"), ("text", " and genuine zero: "), ("symbol_mapped", "0"))
    pdf = build_pdf(
        Page(text="encrypted", runs=runs, runs_in_form=in_form),
        metadata={"Title": "Owner only"},
        owner_password="owner",
        encryption=encryption,
    )
    result = await upload_service.parse_in_worker(pdf)
    assert result["title"] == "Owner only"
    assert "p′ and genuine zero: 0" in result["full_text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("encryption", ["rc4", "aes128", "aes256"])
async def test_a_password_locked_document_with_math_fonts_still_yields_nothing(encryption):
    runs = (("text", "p"), ("symbol", "0"))
    pdf = build_pdf(Page(text="locked", runs=runs), user_password="user", encryption=encryption)
    result = await upload_service.parse_in_worker(pdf)
    assert result["full_text"] is None and result["title"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("encryption", ["aes128-identity-strings", "aes256-identity-strings"])
async def test_documents_with_different_string_and_stream_filters_are_read(encryption):
    # PDFium refuses /StrF and /StmF that differ; the document still opens without a password elsewhere.
    runs = (("text", "p"), ("symbol", "0"), ("text", " and genuine zero: "), ("symbol_mapped", "0"))
    pdf = build_pdf(
        Page(text="mixed filters", runs=runs, drawing=black_square(50, 50, 100)),
        metadata={"Title": "Mixed filters"},
        owner_password="owner",
        encryption=encryption,
    )
    result = await upload_service.parse_in_worker(pdf)
    assert result["title"] == "Mixed filters"
    assert result["page_count"] == 1
    assert "p\u2032 and genuine zero: 0" in result["full_text"]
    png = await ThumbnailService.render_in_worker(pdf)
    assert png is not None and Image.open(io.BytesIO(png)).size == (990, 1280)
