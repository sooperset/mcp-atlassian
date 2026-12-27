"""Seeded pytest order, with optional process partitions for the frozen environment."""

import os
import random
from collections import defaultdict

import pytest


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Shuffle files and cases while keeping expensive scoped fixtures together."""
    rng = random.Random(int(os.environ["FLAKY_SEED"]))  # noqa: S311
    workers = int(os.environ.get("FLAKY_WORKERS", "1"))
    worker = int(os.environ.get("FLAKY_WORKER", "0"))
    if not 0 <= worker < workers:
        raise ValueError("Invalid worker index")
    files: dict[str, list[pytest.Item]] = defaultdict(list)
    for item in items:
        files[item.nodeid.split("::", 1)[0]].append(item)
    paths = sorted(files)
    rng.shuffle(paths)
    items.clear()
    for i, path in enumerate(paths):
        cases = files[path]
        rng.shuffle(cases)
        # Spread the expensive conversion cases across processes. Keep the
        # hash-seed fixture in test_jira_server on a single worker.
        if path.endswith(("test_linear_time.py", "test_conversion_growth.py")):
            items.extend(cases[worker::workers])
        elif i % workers == worker:
            items.extend(cases)
