"""Tiny thread-pool helper with progress output, used by every stage."""

from __future__ import annotations

import os
import signal
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Iterator, TypeVar

T = TypeVar("T")
R = TypeVar("R")

#: Set on Ctrl-C so long waits (e.g. the AI layer's "Claude unavailable"
#: pause) end immediately instead of holding the process open.
STOP = threading.Event()


def stop_on_hangup() -> None:
    """Closing the terminal window (or ``kill``) stops a run the way Ctrl-C does.

    By default either would end Python at once and leave the Claude and Codex
    processes it started, which run in their own groups, working on your plans.
    """

    def stop(signum, _frame):
        STOP.set()
        if signum == signal.SIGHUP:  # the terminal is gone: printing would fail
            sys.stdout = sys.stderr = open(os.devnull, "w")  # noqa: SIM115
        raise KeyboardInterrupt

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGHUP, stop)
        signal.signal(signal.SIGTERM, stop)


def run_pool(
    items: list[T],
    work_fn: Callable[[T], R],
    *,
    workers: int = 10,
    label: str = "items",
    progress_every: int = 50,
    describe: Callable[[T], str] | None = None,
) -> Iterator[tuple[T, R | Exception]]:
    """Run ``work_fn`` against each item in parallel, yielding (item, result | exc).

    Errors are caught and returned as the result so callers decide how to react;
    they are also printed inline.
    """
    if not items:
        return
    total = len(items)
    from . import report

    report.detail(f"  Processing {total} {label} with {workers} workers...")
    done = 0
    pool = ThreadPoolExecutor(max_workers=workers)
    interrupted = False
    try:
        futs = {pool.submit(work_fn, it): it for it in items}
        for fut in as_completed(futs):
            done += 1
            it = futs[fut]
            exc = fut.exception()
            if exc is not None:
                desc = describe(it) if describe else repr(it)
                print(f"  [{done}/{total}] {desc}: ERROR: {exc}", flush=True)
                yield it, exc  # type: ignore[misc]
            else:
                yield it, fut.result()
            if done % progress_every == 0:
                report.detail(f"  Progress: {done}/{total}")
    except KeyboardInterrupt:
        interrupted = True
        STOP.set()
        raise
    except GeneratorExit:
        # The caller stopped iterating early: drop queued work, don't wait.
        interrupted = True
        raise
    finally:
        pool.shutdown(wait=not interrupted, cancel_futures=interrupted)
