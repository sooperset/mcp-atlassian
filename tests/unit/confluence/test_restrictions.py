"""Unit tests for Confluence page restriction operations."""

from unittest.mock import MagicMock, patch

import pytest

from mcp_atlassian.confluence.config import ConfluenceConfig
from mcp_atlassian.confluence.restrictions import RestrictionsMixin
from mcp_atlassian.utils.oauth import OAuthConfig


@pytest.fixture
def restrictions_mixin(confluence_client):
    """Return a RestrictionsMixin with a mocked Confluence client."""
    with patch(
        "mcp_atlassian.confluence.restrictions.ConfluenceClient.__init__"
    ) as mock_init:
        mock_init.return_value = None
        mixin = RestrictionsMixin()
        mixin.confluence = confluence_client.confluence
        mixin.config = confluence_client.config
        mixin.preprocessor = confluence_client.preprocessor
        return mixin


@pytest.fixture
def restrictions_mixin_server_dc(confluence_client):
    """Return a RestrictionsMixin configured as Server/DC."""
    with patch(
        "mcp_atlassian.confluence.restrictions.ConfluenceClient.__init__"
    ) as mock_init:
        mock_init.return_value = None
        mixin = RestrictionsMixin()
        mixin.confluence = confluence_client.confluence
        # Use a MagicMock config so is_cloud can be set freely
        mixin.config = MagicMock()
        mixin.config.is_cloud = False
        mixin.config.url = "https://example.test/wiki"
        mixin.preprocessor = confluence_client.preprocessor
        return mixin


@pytest.fixture
def restrictions_mixin_cloud_oauth(confluence_client):
    """Return a RestrictionsMixin configured for Confluence Cloud OAuth."""
    with patch(
        "mcp_atlassian.confluence.restrictions.ConfluenceClient.__init__"
    ) as mock_init:
        mock_init.return_value = None
        mixin = RestrictionsMixin()
        mixin.confluence = confluence_client.confluence
        mixin.confluence.url = "https://api.atlassian.com/ex/confluence/cloud-123"
        mixin.config = ConfluenceConfig(
            url="https://example.atlassian.net/wiki",
            auth_type="oauth",
            oauth_config=OAuthConfig(
                client_id="client-id",
                client_secret="client-secret",
                redirect_uri="http://localhost/callback",
                scope="read:confluence-content.all write:confluence-content",
                cloud_id="cloud-123",
            ),
        )
        mixin.preprocessor = confluence_client.preprocessor
        return mixin


class TestGetPageRestrictions:
    def test_get_restrictions_parses_users_and_groups(
        self, restrictions_mixin_server_dc: RestrictionsMixin
    ) -> None:
        """get_page_restrictions extracts user account IDs and group names."""
        restrictions_mixin = restrictions_mixin_server_dc
        restrictions_mixin.confluence.get.return_value = {
            "read": {
                "restrictions": {
                    "user": {
                        "results": [
                            {"accountId": "user-111"},
                            {"accountId": "user-222"},
                        ]
                    },
                    "group": {
                        "results": [
                            {"name": "developers"},
                        ]
                    },
                }
            },
            "update": {
                "restrictions": {
                    "user": {"results": [{"accountId": "user-111"}]},
                    "group": {"results": []},
                }
            },
        }

        result = restrictions_mixin.get_page_restrictions("123")

        restrictions_mixin.confluence.get.assert_called_once_with(
            "https://example.test/wiki/rest/api/content/123/restriction/byOperation",
            absolute=True,
        )
        assert result["read"]["users"] == ["user-111", "user-222"]
        assert result["read"]["groups"] == ["developers"]
        assert result["update"]["users"] == ["user-111"]
        assert result["update"]["groups"] == []

    def test_get_restrictions_empty_response(self, restrictions_mixin):
        """get_page_restrictions handles an empty / unrestricted page gracefully."""
        restrictions_mixin.confluence._session.get.return_value.json.return_value = {
            "results": []
        }

        result = restrictions_mixin.get_page_restrictions("456")

        assert result == {
            "read": {"users": [], "groups": []},
            "update": {"users": [], "groups": []},
        }

    def test_get_restrictions_api_error(self, restrictions_mixin):
        """get_page_restrictions raises on API failure."""
        restrictions_mixin.confluence._session.get.side_effect = Exception("API error")

        with pytest.raises(Exception, match="Failed to get restrictions for page 789"):
            restrictions_mixin.get_page_restrictions("789")

    def test_cloud_permissions_follow_cursor_and_resolve_group_once(
        self, restrictions_mixin_cloud_oauth: RestrictionsMixin
    ) -> None:
        mixin = restrictions_mixin_cloud_oauth
        group = {"principalType": "group", "principalId": "g1"}
        user = {"principalType": "user", "principalId": "u1"}
        first, second = MagicMock(), MagicMock()
        first.json.return_value = {
            "results": [
                {"operation": "read", "principal": user},
                {"operation": "read", "principal": group},
            ],
            "_links": {"next": "/relative?cursor=abc%2B123"},
        }
        second.json.return_value = {
            "results": [{"operation": "update", "principal": group}]
        }
        get = mixin.confluence._session.get
        get.side_effect = [first, second]
        mixin.confluence.get.return_value = {"id": "g1", "name": "engineering"}

        assert mixin.get_page_restrictions("123") == {
            "read": {"users": ["u1"], "groups": ["engineering"]},
            "update": {"users": [], "groups": ["engineering"]},
        }
        base = "https://api.atlassian.com/ex/confluence/cloud-123"
        assert [c.args[0] for c in get.call_args_list] == [
            f"{base}/api/v2/pages/123/permissions"
        ] * 2
        assert get.call_args.kwargs["params"]["cursor"] == "abc+123"
        mixin.confluence.get.assert_called_once_with(
            f"{base}/wiki/rest/api/group/by-id", params={"id": "g1"}, absolute=True
        )

    def test_malformed_permissions_do_not_report_open_access(
        self, restrictions_mixin: RestrictionsMixin
    ) -> None:
        restrictions_mixin.confluence._session.get.return_value.json.return_value = {}
        with pytest.raises(Exception, match="Failed to get restrictions"):
            restrictions_mixin.get_page_restrictions("123")


class TestSetPageRestrictions:
    def test_cloud_replaces_permissions_by_id(
        self, restrictions_mixin: RestrictionsMixin
    ) -> None:
        lookup = restrictions_mixin.confluence.get
        lookup.side_effect = [
            {
                "results": [{"id": "other", "name": "viewers-2"}],
                "_links": {"next": "?start=1"},
            },
            {"results": [{"id": "g1", "name": "viewers"}]},
        ]
        put = restrictions_mixin.confluence._session.put

        result = restrictions_mixin.set_page_restrictions(
            "123",
            read_users=["u1"],
            read_groups=["viewers"],
            edit_groups=["viewers"],
        )

        assert lookup.call_count == 2
        lookup.assert_called_with(
            "https://example.atlassian.net/wiki/rest/api/group/picker",
            params={"query": "viewers", "start": 1, "limit": 200},
            absolute=True,
        )
        user = {"principalType": "user", "principalId": "u1"}
        group = {"principalType": "group", "principalId": "g1"}
        put.assert_called_once_with(
            "https://example.atlassian.net/wiki/api/v2/pages/123/permissions",
            json={
                "permissions": [
                    {"operation": "read", "principals": [user, group]},
                    {"operation": "update", "principals": [group]},
                ]
            },
        )
        put.return_value.raise_for_status.assert_called_once_with()
        assert result == {
            "read": {"users": ["u1"], "groups": ["viewers"]},
            "update": {"users": [], "groups": ["viewers"]},
        }

    def test_unknown_group_does_not_overwrite_permissions(
        self, restrictions_mixin: RestrictionsMixin
    ) -> None:
        restrictions_mixin.confluence.get.return_value = {
            "results": [{"id": "g1", "name": "viewers-other"}]
        }
        with pytest.raises(Exception, match="group"):
            restrictions_mixin.set_page_restrictions("123", read_groups=["viewers"])
        restrictions_mixin.confluence._session.put.assert_not_called()

    def test_set_restrictions_empty_clears_all(
        self, restrictions_mixin: RestrictionsMixin
    ) -> None:
        result = restrictions_mixin.set_page_restrictions("123")
        put = restrictions_mixin.confluence._session.put
        assert put.call_args.kwargs["json"] == {"permissions": []}
        assert result == {
            "read": {"users": [], "groups": []},
            "update": {"users": [], "groups": []},
        }

    def test_set_restrictions_server_dc_uses_username(
        self, restrictions_mixin_server_dc
    ):
        """set_page_restrictions uses 'username' key for Server/DC instances."""
        restrictions_mixin = restrictions_mixin_server_dc
        restrictions_mixin.confluence._session.put.return_value = MagicMock()

        restrictions_mixin.set_page_restrictions("123", edit_users=["jdoe"])

        payload = restrictions_mixin.confluence._session.put.call_args.kwargs["json"]
        assert restrictions_mixin.confluence._session.put.call_args.args[0] == (
            "https://example.test/wiki/rest/api/content/123/restriction"
        )
        update_op = next(o for o in payload if o["operation"] == "update")
        user_entry = update_op["restrictions"]["user"][0]
        assert "username" in user_entry
        assert "accountId" not in user_entry
        assert user_entry["username"] == "jdoe"

    def test_set_restrictions_api_error(self, restrictions_mixin):
        """set_page_restrictions raises on PUT failure."""
        restrictions_mixin.confluence._session.put.side_effect = Exception(
            "network error"
        )

        with pytest.raises(Exception, match="Failed to set restrictions for page 999"):
            restrictions_mixin.set_page_restrictions("999", read_users=["u1"])

    def test_set_restrictions_cloud_oauth(
        self, restrictions_mixin_cloud_oauth: RestrictionsMixin
    ) -> None:
        mixin = restrictions_mixin_cloud_oauth
        mixin.set_page_restrictions("123", edit_users=["u1"])
        mixin.confluence._session.put.assert_called_once_with(
            "https://api.atlassian.com/ex/confluence/cloud-123/api/v2/pages/123/permissions",
            json={
                "permissions": [
                    {
                        "operation": "update",
                        "principals": [{"principalType": "user", "principalId": "u1"}],
                    }
                ]
            },
        )
