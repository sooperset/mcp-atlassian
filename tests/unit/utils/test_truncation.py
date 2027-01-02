"""Tests for the collection read-truncation helpers."""

from types import SimpleNamespace

import pytest

from mcp_atlassian.utils.truncation import (
    TruncatedList,
    is_truncated,
    mark_truncated,
    merge_truncation,
    more_certainly_exist,
)


def test_truncated_list_keeps_items_and_marks_certainty():
    items = TruncatedList(["a", "b"], certain=True)

    assert isinstance(items, list)
    assert list(items) == ["a", "b"]
    assert is_truncated(items)
    assert more_certainly_exist(items)
    assert items.certain is True


def test_mark_truncated_sets_flag_and_certainty():
    marked = mark_truncated([1, 2], certain=False)

    assert isinstance(marked, TruncatedList)
    assert list(marked) == [1, 2]
    assert is_truncated(marked)
    assert not more_certainly_exist(marked)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ([1, 2], False),
        (None, False),
        ("truncated", False),
        (SimpleNamespace(truncated=False, certain=True), False),
        (SimpleNamespace(truncated="yes", certain=True), False),
        (TruncatedList([1], certain=True), True),
        (SimpleNamespace(truncated=True, certain=False), True),
    ],
)
def test_is_truncated_requires_exact_true_marker(value, expected):
    assert is_truncated(value) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ([1, 2], False),
        (SimpleNamespace(truncated=False, certain=True), False),
        (TruncatedList([1], certain=False), False),
        (TruncatedList([1], certain=True), True),
        (SimpleNamespace(truncated=True, certain=True), True),
        (SimpleNamespace(truncated=True, certain="yes"), False),
        (SimpleNamespace(truncated=True, certain=1), False),
    ],
)
def test_more_certainly_exist_requires_truncated_and_certain(value, expected):
    assert more_certainly_exist(value) is expected


def test_merge_truncation_returns_original_items_when_no_part_truncated():
    items = ["a", "b"]

    merged = merge_truncation(items, ["x"], None, SimpleNamespace(truncated=False))

    assert merged is items
    assert not is_truncated(merged)


def test_merge_truncation_marks_uncertain_when_only_uncertain_parts():
    merged = merge_truncation(
        ["a"],
        mark_truncated(["x"], certain=False),
        SimpleNamespace(truncated=True, certain=False),
    )

    assert isinstance(merged, TruncatedList)
    assert list(merged) == ["a"]
    assert is_truncated(merged)
    assert merged.certain is False
    assert not more_certainly_exist(merged)


def test_merge_truncation_keeps_certainty_when_any_part_is_certain():
    merged = merge_truncation(
        ["a", "b"],
        mark_truncated(["x"], certain=False),
        mark_truncated(["y"], certain=True),
    )

    assert isinstance(merged, TruncatedList)
    assert list(merged) == ["a", "b"]
    assert is_truncated(merged)
    assert merged.certain is True
    assert more_certainly_exist(merged)


def test_merge_truncation_ignores_dict_markers():
    items = ["a"]

    merged = merge_truncation(items, {"truncated": True, "certain": True})

    assert merged is items
    assert not is_truncated(merged)


def test_merge_truncation_accepts_non_list_parts():
    parts = [
        None,
        "unrelated",
        SimpleNamespace(truncated=True, certain=True),
        TruncatedList([2], certain=False),
    ]

    merged = merge_truncation([], *parts)

    assert isinstance(merged, TruncatedList)
    assert merged.certain is True
