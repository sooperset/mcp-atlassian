"""Confluence Cloud auth matrix tests across direct and gateway authentication."""

from __future__ import annotations

import uuid
from dataclasses import replace

import pytest

from mcp_atlassian.confluence import ConfluenceFetcher
from mcp_atlassian.confluence.config import ConfluenceConfig
from mcp_atlassian.exceptions import ScopeViolationError

from .conftest import AuthVariant, CloudInstanceInfo, CloudResourceTracker

pytestmark = pytest.mark.cloud_e2e


@pytest.fixture(params=["basic", "cloud_id_gateway", "byo_oauth"])
def confluence_auth(
    request: pytest.FixtureRequest,
    auth_variants: list[AuthVariant],
) -> ConfluenceConfig:
    """Parametrized fixture yielding ConfluenceConfig per auth method."""
    name = request.param
    for variant in auth_variants:
        if variant.name == name:
            return variant.confluence_config
    pytest.skip(f"Auth variant '{name}' not available")


@pytest.fixture
def authed_confluence(
    confluence_auth: ConfluenceConfig,
) -> ConfluenceFetcher:
    """Create a ConfluenceFetcher from the parametrized auth config."""
    return ConfluenceFetcher(config=confluence_auth)


class TestConfluenceReadOperations:
    """Confluence read operations tested across all auth methods."""

    def test_get_page(
        self,
        authed_confluence: ConfluenceFetcher,
        cloud_instance: CloudInstanceInfo,
    ) -> None:
        page = authed_confluence.get_page_content(cloud_instance.test_page_id)
        assert page is not None
        assert page.id == cloud_instance.test_page_id

    def test_space_filter(
        self,
        confluence_auth: ConfluenceConfig,
        cloud_instance: CloudInstanceInfo,
    ) -> None:
        config = replace(confluence_auth, spaces_filter=cloud_instance.space_key)
        fetcher = ConfluenceFetcher(config=config)
        try:
            fetcher.ensure_content_allowed(cloud_instance.test_page_id)
            config.spaces_filter = "OTHER_" + cloud_instance.space_key
            with pytest.raises(ScopeViolationError):
                fetcher.ensure_content_allowed(cloud_instance.test_page_id)
        finally:
            fetcher.close()

    def test_search(
        self,
        authed_confluence: ConfluenceFetcher,
        cloud_instance: CloudInstanceInfo,
    ) -> None:
        results = authed_confluence.search(
            cql=f"space={cloud_instance.space_key} AND type=page",
            limit=5,
        )
        assert isinstance(results, list)
        assert len(results) > 0

    def test_get_spaces(
        self,
        authed_confluence: ConfluenceFetcher,
        cloud_instance: CloudInstanceInfo,
    ) -> None:
        spaces = authed_confluence.get_spaces()
        assert isinstance(spaces, dict)
        assert "results" in spaces
        space_keys = [s["key"] for s in spaces["results"]]
        assert cloud_instance.space_key in space_keys


class TestConfluenceWriteOperations:
    """Confluence write operations tested across all auth methods."""

    def test_create_and_delete_page(
        self,
        authed_confluence: ConfluenceFetcher,
        cloud_instance: CloudInstanceInfo,
        resource_tracker: CloudResourceTracker,
    ) -> None:
        uid = uuid.uuid4().hex[:8]
        page = authed_confluence.create_page(
            space_key=cloud_instance.space_key,
            title=f"Cloud E2E Auth Matrix Test {uid}",
            body="<p>Created by auth matrix test.</p>",
        )
        resource_tracker.add_confluence_page(page.id)
        assert page.title == f"Cloud E2E Auth Matrix Test {uid}"

    def test_update_page(
        self,
        authed_confluence: ConfluenceFetcher,
        cloud_instance: CloudInstanceInfo,
        resource_tracker: CloudResourceTracker,
    ) -> None:
        uid = uuid.uuid4().hex[:8]
        page = authed_confluence.create_page(
            space_key=cloud_instance.space_key,
            title=f"Cloud E2E Update Test {uid}",
            body="<p>Will be updated.</p>",
        )
        resource_tracker.add_confluence_page(page.id)

        updated = authed_confluence.update_page(
            page_id=page.id,
            title=f"Cloud E2E Update Test {uid}",
            body="<p>Updated content.</p>",
        )
        assert updated.version and page.version
        assert updated.version.number == page.version.number + 1
        previous = authed_confluence.get_page_history(page.id, page.version.number)
        assert "Will be updated" in previous.content
        found = authed_confluence.get_page_by_title(
            cloud_instance.space_key, updated.title
        )
        assert found and found.id == page.id
        assert found.space and found.space.key == cloud_instance.space_key
        assert found.space.name == page.space.name

    def test_update_page_section(
        self,
        authed_confluence: ConfluenceFetcher,
        cloud_instance: CloudInstanceInfo,
        resource_tracker: CloudResourceTracker,
    ) -> None:
        uid = uuid.uuid4().hex[:8]
        page = authed_confluence.create_page(
            space_key=cloud_instance.space_key,
            title=f"Cloud E2E Section Update Test {uid}",
            body=(
                "# Summary\n\nKeep summary.\n\n"
                "## Target Section\n\nOld target body.\n\n"
                "## Next Section\n\nKeep next."
            ),
        )
        resource_tracker.add_confluence_page(page.id)

        updated = authed_confluence.update_page_section(
            page_id=page.id,
            heading_text="Target Section",
            new_content="New target body.",
            is_minor_edit=True,
            version_comment="Cloud e2e section update",
        )
        assert updated is not None

        retrieved = authed_confluence.get_page_content(page.id)
        assert "New target body" in (retrieved.content or "")
        assert "Old target body" not in (retrieved.content or "")
        assert "Keep summary" in (retrieved.content or "")
        assert "Keep next" in (retrieved.content or "")

    def test_add_comment(
        self,
        authed_confluence: ConfluenceFetcher,
        cloud_instance: CloudInstanceInfo,
        resource_tracker: CloudResourceTracker,
    ) -> None:
        uid = uuid.uuid4().hex[:8]
        page = authed_confluence.create_page(
            space_key=cloud_instance.space_key,
            title=f"Cloud E2E Comment Test {uid}",
            body="<p>For comment testing.</p>",
        )
        resource_tracker.add_confluence_page(page.id)

        comment = authed_confluence.add_comment(
            page_id=page.id,
            content=f"Test comment {uid}",
        )
        assert comment is not None
