"""Process isolation for conversion timing tests."""

import multiprocessing
from collections.abc import Callable, Iterator
from typing import Any

import pytest


@pytest.fixture(scope="package")
def run_conversion() -> Iterator[Callable[..., Any]]:
    """Reuse imports in one child, keeping a hard timeout for each input."""
    context = multiprocessing.get_context("spawn")
    pool = context.Pool(1)

    def run(func: Callable[..., Any], *args: object, timeout: int) -> Any:
        nonlocal pool
        try:
            return pool.apply_async(func, args).get(timeout=timeout)
        except multiprocessing.TimeoutError:
            # A stuck regex must not block the next case.
            pool.terminate()
            pool.join()
            pool = context.Pool(1)
            raise

    yield run
    pool.terminate()
    pool.join()
