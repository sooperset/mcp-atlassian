import pytest

from src.mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor
from tests.unit.preprocessing.test_linear_time import _time_budget
from tests.utils.timing import budget


@pytest.fixture
def storage() -> ConfluencePreprocessor:
    return ConfluencePreprocessor("https://example.invalid/wiki")


def test_storage_task_marker_run(storage: ConfluencePreprocessor) -> None:
    text = "\ue000" * 66_664 + "\n\n- [ ] "
    assert len(text.encode()) == 200_000
    with _time_budget(budget(2, 20)):
        html = storage.markdown_to_confluence_storage(text, apply_task_lists=False)
    assert "\ue000" * 66_664 in html
    assert "[ ]" in html and "<ac:task-list" not in html


def test_storage_private_character_reference(storage: ConfluencePreprocessor) -> None:
    html = storage.markdown_to_confluence_storage(
        "A&#57344;B\n\n- [ ] keep", apply_task_lists=False
    )
    assert "A\ue000B" in html
    assert "[ ] keep" in html
