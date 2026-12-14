"""Tests for CONFLUENCE_SPACES_FILTER resolution in ScopeMixin and search."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from requests import Response
from requests.exceptions import HTTPError

from mcp_atlassian.confluence import ConfluenceConfig, ConfluenceFetcher
from mcp_atlassian.exceptions import ScopeViolationError

BASE = "https://example.atlassian.net/wiki"


def _fetcher(
    spaces_filter: str | None = "ALLOWED", auth_type: str = "basic"
) -> ConfluenceFetcher:
    kwargs: dict[str, Any] = {"username": "u", "api_token": "t"}
    if auth_type == "oauth":
        kwargs = {"oauth_config": MagicMock(cloud_id="c")}
    fetcher = ConfluenceFetcher(
        config=ConfluenceConfig(
            url=BASE, auth_type=auth_type, spaces_filter=spaces_filter, **kwargs
        )
    )
    backend = MagicMock()
    backend.url = BASE
    fetcher.confluence = backend
    return fetcher


def _route(fetcher: ConfluenceFetcher, responses: dict[str, Any]) -> list[str]:
    seen: list[str] = []

    def get(url: str, params: Any = None) -> Any:
        seen.append(url)
        payload = responses.get(url)
        if payload is None:
            response = Response()
            response.status_code = 404
            raise HTTPError(response=response)
        if isinstance(payload, Exception):
            raise payload
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)

    fetcher.confluence._session.get.side_effect = get
    return seen


def test_no_filter_makes_no_api_calls() -> None:
    fetcher = _fetcher(None)
    fetcher.ensure_content_allowed("1")
    fetcher.ensure_space_allowed("ANY")
    assert fetcher.confluence.method_calls == []


def test_v1_content_resolves_space() -> None:
    fetcher = _fetcher()
    _route(fetcher, {f"{BASE}/rest/api/content/1": {"space": {"key": "allowed"}}})
    fetcher.ensure_content_allowed("1")
    _route(fetcher, {f"{BASE}/rest/api/content/2": {"space": {"key": "SECRET"}}})
    with pytest.raises(ScopeViolationError, match="CONFLUENCE_SPACES_FILTER"):
        fetcher.ensure_content_allowed("2")


def test_lookup_failure_denies() -> None:
    fetcher = _fetcher()
    _route(fetcher, {})
    with pytest.raises(ScopeViolationError, match="could not be verified"):
        fetcher.ensure_content_allowed("404")


def test_v2_attachment_resolves_through_parent_page() -> None:
    fetcher = _fetcher(auth_type="oauth")
    seen = _route(
        fetcher,
        {
            f"{BASE}/api/v2/attachments/att9": {"pageId": "77"},
            f"{BASE}/api/v2/pages/77": {"spaceId": "5"},
            f"{BASE}/api/v2/spaces/5": {"key": "SECRET"},
        },
    )
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_content_allowed("att9")
    assert f"{BASE}/api/v2/pages/att9" in seen  # tried before attachments


def test_v2_server_error_is_not_skipped() -> None:
    fetcher = _fetcher(auth_type="oauth")
    response = Response()
    response.status_code = 500
    _route(fetcher, {f"{BASE}/api/v2/pages/1": HTTPError(response=response)})
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_content_allowed("1")


def test_space_id_without_key_denies() -> None:
    # ConfluenceV2Adapter falls back to the ID when the key lookup fails; the
    # scope check must not.
    fetcher = _fetcher()
    _route(fetcher, {f"{BASE}/api/v2/spaces/5": {"id": "5"}})
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_space_id_allowed("5")


def test_global_template_is_allowed_space_template_is_checked() -> None:
    fetcher = _fetcher()
    _route(
        fetcher,
        {
            f"{BASE}/rest/api/template/g1": {"templateId": "g1"},
            f"{BASE}/rest/api/template/s1": {"space": {"key": "SECRET"}},
            f"{BASE}/rest/api/template/page": {"results": [{"templateId": "g1"}]},
        },
    )
    fetcher.ensure_template_allowed("g1")
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_template_allowed("s1")


@pytest.mark.parametrize(
    "response",
    [
        {"templateId": "t1"},
        {"templateId": "t1", "space": None},
        {"templateId": "t1", "space": {}},
        {"templateId": "t1", "space": {"id": 9}},
        {"templateId": "t1", "_expandable": {"space": "/rest/api/space/SECRET"}},
    ],
)
def test_template_without_visible_space_must_be_a_listed_global_template(
    response: dict[str, Any],
) -> None:
    fetcher = _fetcher()
    _route(
        fetcher,
        {
            f"{BASE}/rest/api/template/t1": response,
            f"{BASE}/rest/api/template/page": {"results": [{"templateId": "g1"}]},
        },
    )
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_template_allowed("t1")


def test_template_in_allowlisted_space_is_allowed() -> None:
    fetcher = _fetcher()
    _route(
        fetcher,
        {f"{BASE}/rest/api/template/t1": {"space": {"key": "ALLOWED"}}},
    )
    fetcher.ensure_template_allowed("t1")


def test_search_rejects_unbalanced_cql_under_filter() -> None:
    fetcher = _fetcher()
    with pytest.raises(Exception, match="CQL query rejected"):
        fetcher.search("type = page) OR (space = SECRET")
    fetcher.confluence.cql.assert_not_called()


def test_caller_spaces_filter_cannot_inject_cql() -> None:
    fetcher = _fetcher()
    fetcher.confluence.cql.return_value = {"results": []}
    fetcher.search("type = page", spaces_filter="NOPE) OR (space = SECRET")
    cql = fetcher.confluence.cql.call_args.kwargs["cql"]
    assert cql == (
        '((type = page) AND (space = ALLOWED)) AND (space = "NOPE) OR (space = SECRET")'
    )


# --- comment bodies -------------------------------------------------------------

_CANARY = "SECRET-CANARY-7f3a"
_INCLUDE = (
    '<ac:structured-macro ac:name="include"><ac:parameter ac:name="">'
    '<ac:link><ri:page ri:space-key="SECRET" ri:content-title="S"/></ac:link>'
    "</ac:parameter></ac:structured-macro>"
)


def _comment_backend(fetcher: ConfluenceFetcher) -> MagicMock:
    backend = fetcher.confluence
    backend.get_page_by_id.return_value = {"id": "100", "space": {"key": "ALLOWED"}}

    def comments(content_id: str, expand: str, **kwargs: Any) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if "body.view" in expand:
            body["view"] = {"value": f"<p>Payroll export: {_CANARY}</p>"}
        if "body.storage" in expand:
            body["storage"] = {"value": _INCLUDE}
        return {
            "results": [
                {
                    "id": "1",
                    "body": body,
                    "extensions": {"location": "inline"},
                    "version": {"number": 1},
                }
            ],
            "_links": {},
        }

    backend.get_page_comments.side_effect = comments
    return backend


@pytest.mark.parametrize("method", ["get_page_comments", "get_inline_comments"])
def test_comment_bodies_are_not_server_rendered_under_allowlist(method: str) -> None:
    fetcher = _fetcher(auth_type="basic")
    fetcher.config.url = "https://confluence.example.test"
    _comment_backend(fetcher)

    comments = getattr(fetcher, method)("100")

    assert comments
    assert _CANARY not in repr([c.to_simplified_dict() for c in comments])
    assert all(
        "body.view" not in call.kwargs["expand"]
        for call in fetcher.confluence.get_page_comments.call_args_list
    )


def test_comment_bodies_rendered_without_allowlist() -> None:
    fetcher = _fetcher(None)
    fetcher.config.url = "https://confluence.example.test"
    _comment_backend(fetcher)

    comments = fetcher.get_page_comments("100")

    assert _CANARY in repr([c.to_simplified_dict() for c in comments])


@pytest.mark.parametrize(
    "call", ["add_comment", "reply_to_comment", "add_inline_comment"]
)
def test_cloud_v2_comment_write_bodies_kept_under_allowlist(call: str) -> None:
    fetcher = _fetcher(auth_type="oauth")
    created = {
        "id": "9",
        "status": "current",
        "body": {"storage": {"value": "<p>Hello there</p>"}},
        "version": {"createdAt": "2024-01-01T00:00:00Z"},
    }
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: created)
    fetcher.confluence._session.post.return_value = response
    fetcher.confluence._session.get.return_value = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {"id": "100", "spaceId": "1", "key": "ALLOWED"},
    )

    if call == "add_comment":
        comment = fetcher.add_comment("100", "<p>Hello there</p>")
    elif call == "reply_to_comment":
        comment = fetcher.reply_to_comment("8", "<p>Hello there</p>")
    else:
        comment = fetcher.add_inline_comment("100", "<p>Hello there</p>", "sel")

    assert comment is not None
    assert "Hello there" in comment.body


# --- personal space filter (~* and ~) ----------------------------------------


def test_personal_space_wildcard_allows_personal_spaces_and_denies_global() -> None:
    fetcher = _fetcher(spaces_filter="~*")
    _route(
        fetcher,
        {
            f"{BASE}/rest/api/space/~jdoe": {"key": "~jdoe", "type": "personal"},
            f"{BASE}/rest/api/space/~5b10ac8d82e05b22cc7d4ef5": {
                "key": "~5b10ac8d82e05b22cc7d4ef5",
                "type": "personal",
            },
            f"{BASE}/rest/api/space/123456": {"key": "123456", "type": "personal"},
            f"{BASE}/rest/api/space/CUSTOMKEY": {
                "key": "CUSTOMKEY",
                "type": "personal",
            },
            f"{BASE}/rest/api/space/SECRET": {"key": "SECRET", "type": "global"},
            f"{BASE}/rest/api/space/~notpersonal": {
                "key": "~notpersonal",
                "type": "global",
            },
        },
    )
    fetcher.ensure_space_allowed("~jdoe")
    fetcher.ensure_space_allowed(" ~5b10ac8d82e05b22cc7d4ef5 ")
    fetcher.ensure_space_allowed("123456")
    fetcher.ensure_space_allowed("CUSTOMKEY")

    for denied in ("SECRET", "~notpersonal", "~missing", "~", " ~ ", "~*", " ~* "):
        with pytest.raises(ScopeViolationError, match="CONFLUENCE_SPACES_FILTER"):
            fetcher.ensure_space_allowed(denied)


def test_personal_space_wildcard_v1_rejects_mismatched_or_missing_key() -> None:
    fetcher = _fetcher(spaces_filter="~*")
    _route(
        fetcher,
        {
            f"{BASE}/rest/api/space/~alice": {"key": "~bob", "type": "personal"},
            f"{BASE}/rest/api/space/~nokey": {"type": "personal"},
        },
    )
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_space_allowed("~alice")
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_space_allowed("~nokey")


def test_personal_space_wildcard_combined_with_explicit_spaces() -> None:
    fetcher = _fetcher(spaces_filter=" DEV , TEAM , ~* ")
    seen = _route(
        fetcher,
        {
            f"{BASE}/rest/api/space/~anyone": {"key": "~anyone", "type": "personal"},
            f"{BASE}/rest/api/space/OTHER": {"key": "OTHER", "type": "global"},
        },
    )
    # Explicit keys are allowed without space metadata lookups
    fetcher.ensure_space_allowed("DEV")
    fetcher.ensure_space_allowed("team")
    assert seen == []

    fetcher.ensure_space_allowed("~anyone")
    with pytest.raises(ScopeViolationError, match="CONFLUENCE_SPACES_FILTER"):
        fetcher.ensure_space_allowed("OTHER")


def test_personal_space_wildcard_content_v2_space_id_and_template_parity() -> None:
    fetcher = _fetcher(spaces_filter="DEV,~*", auth_type="oauth")
    _route(
        fetcher,
        {
            f"{BASE}/api/v2/pages/10": {"spaceId": "42"},
            f"{BASE}/api/v2/spaces/42": {"key": "~alice", "type": "personal"},
            f"{BASE}/api/v2/pages/11": {"spaceId": "99"},
            f"{BASE}/api/v2/spaces/99": {"key": "SECRET", "type": "global"},
            f"{BASE}/api/v2/pages/12": {"spaceId": "100"},
            f"{BASE}/api/v2/spaces/100": {"key": "123456", "type": "personal"},
            f"{BASE}/rest/api/template/t-pers": {
                "space": {"key": "~alice", "type": "personal"}
            },
            f"{BASE}/rest/api/template/t-glob": {
                "space": {"key": "~alice", "type": "global"}
            },
        },
    )
    fetcher.ensure_content_allowed("10")
    fetcher.ensure_content_allowed("12")
    fetcher.ensure_space_id_allowed("42")
    fetcher.ensure_space_id_allowed("100")
    fetcher.ensure_template_allowed("t-pers")
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_content_allowed("11")
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_space_id_allowed("99")
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_template_allowed("t-glob")


def test_personal_space_wildcard_v2_direct_space_key_lookup() -> None:
    fetcher = _fetcher(spaces_filter="~*", auth_type="oauth")
    seen = _route(
        fetcher,
        {
            f"{BASE}/api/v2/spaces": {
                "results": [
                    {"id": "1", "key": "OTHER", "type": "global"},
                    {"id": "2", "key": "123456", "type": "personal"},
                ]
            }
        },
    )
    fetcher.ensure_space_allowed("123456")
    assert seen == [f"{BASE}/api/v2/spaces"]
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_space_allowed("OTHER")
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_space_allowed("MISSING")


@pytest.mark.parametrize(
    "space_payload",
    [
        {"key": "~alice"},
        {"key": "~alice", "type": None},
        {"key": "~alice", "type": ""},
        {"key": "~alice", "type": 123},
        {"key": "~alice", "type": "global"},
    ],
)
def test_personal_space_wildcard_rejects_missing_malformed_or_non_personal_type(
    space_payload: dict[str, Any],
) -> None:
    fetcher = _fetcher(spaces_filter="~*", auth_type="oauth")
    _route(
        fetcher,
        {
            f"{BASE}/api/v2/pages/1": {"spaceId": "10"},
            f"{BASE}/api/v2/spaces/10": space_payload,
            # Direct v2 space lookup omits or returns the same unverified type
            f"{BASE}/api/v2/spaces": {"results": [space_payload]},
        },
    )
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_content_allowed("1")
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_space_allowed("~alice")


def test_wildcard_and_current_user_combined_rejects_authoritative_global_type() -> None:
    for spaces_filter in ("~*,~", "~,~*"):
        fetcher = _fetcher(spaces_filter=spaces_filter)
        _route(
            fetcher,
            {
                f"{BASE}/rest/api/content/1": {
                    "space": {"key": "~alice", "type": "global"}
                },
                f"{BASE}/rest/api/space/~alice": {"key": "~alice", "type": "global"},
                f"{BASE}/rest/api/user/current": {
                    "type": "known",
                    "personalSpace": {"key": "~alice", "type": "personal"},
                },
            },
        )
        with pytest.raises(ScopeViolationError):
            fetcher.ensure_content_allowed("1")
        with pytest.raises(ScopeViolationError):
            fetcher.ensure_space_allowed("~alice")


def test_current_user_personal_space_cloud_basic_and_caching() -> None:
    fetcher = _fetcher(spaces_filter="~")
    seen = _route(
        fetcher,
        {
            f"{BASE}/rest/api/user/current": {
                "type": "known",
                "accountId": "5b10ac8d82e05b22cc7d4ef5",
                "personalSpace": {
                    "key": "~5b10ac8d82e05b22cc7d4ef5",
                    "type": "personal",
                },
            }
        },
    )
    fetcher.ensure_space_allowed("~5b10ac8d82e05b22cc7d4ef5")
    # Case-insensitive check and cached lookup (still only one API call)
    fetcher.ensure_space_allowed("~5B10AC8D82E05B22CC7D4EF5")
    assert len(seen) == 1
    assert fetcher.confluence._session.get.call_args.kwargs == {
        "params": {"expand": "personalSpace"}
    }

    with pytest.raises(ScopeViolationError, match="CONFLUENCE_SPACES_FILTER"):
        fetcher.ensure_space_allowed("~other")
    with pytest.raises(ScopeViolationError, match="CONFLUENCE_SPACES_FILTER"):
        fetcher.ensure_space_allowed("DEV")
    for invalid_token in (
        "~",
        "~*",
        "bad\nkey",
        "\t~alice",
        "~alice\n",
        "~alice\r",
        "\u00a0",
        "\u00a0~\u00a0",
        "\u00a0~*\u00a0",
    ):
        with pytest.raises(ScopeViolationError, match="CONFLUENCE_SPACES_FILTER"):
            fetcher.ensure_space_allowed(invalid_token)


@pytest.mark.parametrize(
    "bad_key",
    [
        "\t~alice",
        "~alice\n",
        "~alice\r",
        "~ali\nce",
        "~alice\x00",
        "\u00a0",
        "\u00a0~\u00a0",
        "\u00a0~*\u00a0",
    ],
)
def test_current_user_rejects_and_never_caches_control_char_keys(bad_key: str) -> None:
    fetcher = _fetcher(spaces_filter="~")
    _route(
        fetcher,
        {
            f"{BASE}/rest/api/user/current": {
                "type": "known",
                "personalSpace": {"key": bad_key, "type": "personal"},
            }
        },
    )
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_space_allowed("~alice")
    assert fetcher._cached_personal_space_key is None


def test_current_user_missing_personal_space_type_verifies_via_space_endpoint() -> None:
    # Omitted personalSpace.type verifies via /rest/api/space/<key> -> personal allows
    fetcher_ok = _fetcher(spaces_filter="~")
    seen_ok = _route(
        fetcher_ok,
        {
            f"{BASE}/rest/api/user/current": {
                "type": "known",
                "personalSpace": {"key": "~alice"},
            },
            f"{BASE}/rest/api/space/~alice": {"key": "~alice", "type": "personal"},
        },
    )
    fetcher_ok.ensure_space_allowed("~alice")
    assert seen_ok == [
        f"{BASE}/rest/api/user/current",
        f"{BASE}/rest/api/space/~alice",
    ]
    assert fetcher_ok._cached_personal_space_key == "~alice"

    # Omitted personalSpace.type where space endpoint returns global -> deny & no cache
    fetcher_bad = _fetcher(spaces_filter="~")
    _route(
        fetcher_bad,
        {
            f"{BASE}/rest/api/user/current": {
                "type": "known",
                "personalSpace": {"key": "~alice"},
            },
            f"{BASE}/rest/api/space/~alice": {"key": "~alice", "type": "global"},
        },
    )
    with pytest.raises(ScopeViolationError):
        fetcher_bad.ensure_space_allowed("~alice")
    assert fetcher_bad._cached_personal_space_key is None


@pytest.mark.parametrize("personal_key", ["123456", "CUSTOMKEY"])
def test_current_user_personal_space_accepts_non_tilde_keys(personal_key: str) -> None:
    fetcher = _fetcher(spaces_filter="~")
    _route(
        fetcher,
        {
            f"{BASE}/rest/api/user/current": {
                "type": "known",
                "personalSpace": {"key": personal_key, "type": "personal"},
            }
        },
    )
    fetcher.ensure_space_allowed(personal_key)
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_space_allowed("OTHER")


def test_current_user_rejects_contradictory_and_anonymous_responses() -> None:
    # Contradictory personalSpace.type == global must deny and must not cache
    fetcher_bad_ps = _fetcher(spaces_filter="~")
    _route(
        fetcher_bad_ps,
        {
            f"{BASE}/rest/api/user/current": {
                "type": "known",
                "personalSpace": {"key": "~alice", "type": "global"},
            }
        },
    )
    with pytest.raises(ScopeViolationError):
        fetcher_bad_ps.ensure_space_allowed("~alice")
    assert fetcher_bad_ps._cached_personal_space_key is None

    # Anonymous user must deny and must not cache
    fetcher_anon = _fetcher(spaces_filter="~")
    _route(
        fetcher_anon,
        {
            f"{BASE}/rest/api/user/current": {
                "type": "anonymous",
                "personalSpace": {"key": "~anon", "type": "personal"},
            }
        },
    )
    with pytest.raises(ScopeViolationError):
        fetcher_anon.ensure_space_allowed("~anon")
    assert fetcher_anon._cached_personal_space_key is None

    # Contradictory content space.type == global must deny under ~ even if key matches
    fetcher_content_global = _fetcher(spaces_filter="~")
    _route(
        fetcher_content_global,
        {
            f"{BASE}/rest/api/content/5": {
                "space": {"key": "~alice", "type": "global"}
            },
            f"{BASE}/rest/api/user/current": {
                "type": "known",
                "personalSpace": {"key": "~alice", "type": "personal"},
            },
        },
    )
    with pytest.raises(ScopeViolationError):
        fetcher_content_global.ensure_content_allowed("5")


def test_current_user_personal_space_cloud_oauth_and_server_dc_variants() -> None:
    from mcp_atlassian.utils.oauth import OAuthConfig

    # Cloud OAuth uses the Atlassian gateway:
    # https://api.atlassian.com/ex/confluence/<cloudId>/wiki/rest/api/user/current
    gateway_base = "https://api.atlassian.com/ex/confluence/cloud-xyz"
    oauth_cfg = OAuthConfig(
        client_id="cid",
        client_secret="csec",
        redirect_uri="https://localhost/cb",
        scope="read:confluence-user",
        cloud_id="cloud-xyz",
        access_token="tok",
    )
    oauth_fetcher = ConfluenceFetcher(
        config=ConfluenceConfig(
            url="https://example.atlassian.net/wiki",
            auth_type="oauth",
            oauth_config=oauth_cfg,
            spaces_filter="~",
        )
    )
    oauth_fetcher.confluence._session = MagicMock()
    oauth_seen = _route(
        oauth_fetcher,
        {
            f"{gateway_base}/wiki/rest/api/user/current": {
                "accountId": "oauth-user",
                "personalSpace": {"key": "~oauth-user", "type": "personal"},
            },
            f"{gateway_base}/api/v2/pages/1": {"spaceId": "7"},
            f"{gateway_base}/api/v2/spaces/7": {
                "key": "~oauth-user",
                "type": "personal",
            },
        },
    )
    oauth_fetcher.ensure_content_allowed("1")
    assert oauth_seen == [
        f"{gateway_base}/api/v2/pages/1",
        f"{gateway_base}/api/v2/spaces/7",
        f"{gateway_base}/wiki/rest/api/user/current",
    ]

    # Server/DC PAT, Basic, OAuth, and context-path URLs omit /wiki
    dc_configs = [
        (
            "https://confluence.internal",
            {"auth_type": "pat", "personal_token": "pat-123"},
        ),
        (
            "https://confluence.internal",
            {"auth_type": "basic", "username": "jdoe", "api_token": "pw"},
        ),
        (
            "https://confluence.internal/confluence",
            {
                "auth_type": "oauth",
                "oauth_config": MagicMock(is_data_center=True, cloud_id=None),
            },
        ),
    ]
    for dc_base, auth_kwargs in dc_configs:
        dc_fetcher = ConfluenceFetcher(
            config=ConfluenceConfig(
                url=dc_base,
                spaces_filter="DEV, ~",
                **auth_kwargs,
            )
        )
        dc_backend = MagicMock()
        dc_backend.url = dc_base
        dc_fetcher.confluence = dc_backend
        dc_seen = _route(
            dc_fetcher,
            {
                f"{dc_base}/rest/api/user/current": {
                    "username": "jdoe",
                    "personalSpace": {"key": "~jdoe", "type": "personal"},
                }
            },
        )
        dc_fetcher.ensure_space_allowed("DEV")
        assert dc_seen == []

        dc_fetcher.ensure_space_allowed("~jdoe")
        assert dc_seen == [f"{dc_base}/rest/api/user/current"]
        with pytest.raises(ScopeViolationError):
            dc_fetcher.ensure_space_allowed("~someoneelse")


def test_current_user_personal_space_denies_when_missing_or_error_and_retries() -> None:
    fetcher = _fetcher(spaces_filter="~")
    # 1) HTTP 500 fails closed and is not cached
    response = Response()
    response.status_code = 500
    _route(fetcher, {f"{BASE}/rest/api/user/current": HTTPError(response=response)})
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_space_allowed("~u1")
    assert fetcher._cached_personal_space_key is None

    # 2) Missing personalSpace fails closed and is not cached
    _route(fetcher, {f"{BASE}/rest/api/user/current": {"accountId": "u1"}})
    with pytest.raises(ScopeViolationError):
        fetcher.ensure_space_allowed("~u1")
    assert fetcher._cached_personal_space_key is None

    # 3) Subsequent valid response succeeds and caches
    _route(
        fetcher,
        {
            f"{BASE}/rest/api/user/current": {
                "accountId": "u1",
                "personalSpace": {"key": "~u1", "type": "personal"},
            }
        },
    )
    fetcher.ensure_space_allowed("~u1")
    assert fetcher._cached_personal_space_key == "~u1"


def test_whitespace_only_spaces_filter_is_unfiltered() -> None:
    fetcher = _fetcher(spaces_filter="  ,  ")
    fetcher.ensure_space_allowed("ANY")
    fetcher.ensure_space_allowed("~anyone")
    assert fetcher.confluence.method_calls == []


def test_current_user_personal_space_isolated_across_fetchers() -> None:
    alice = _fetcher(spaces_filter="~")
    _route(
        alice,
        {
            f"{BASE}/rest/api/user/current": {
                "personalSpace": {"key": "~alice", "type": "personal"}
            }
        },
    )
    bob = _fetcher(spaces_filter="~")
    _route(
        bob,
        {
            f"{BASE}/rest/api/user/current": {
                "personalSpace": {"key": "~bob", "type": "personal"}
            }
        },
    )

    alice.ensure_space_allowed("~alice")
    bob.ensure_space_allowed("~bob")
    with pytest.raises(ScopeViolationError):
        alice.ensure_space_allowed("~bob")
    with pytest.raises(ScopeViolationError):
        bob.ensure_space_allowed("~alice")


def test_session_default_timeout_applies_to_scope_session() -> None:
    from requests import Response as RequestsResponse

    fake_resp = RequestsResponse()
    fake_resp.status_code = 200
    fake_resp._content = (
        b'{"type": "known", "personalSpace": {"key": "~alice", "type": "personal"}}'
    )
    with patch(
        "mcp_atlassian.utils.ssrf_adapter.SsrfPinningAdapter.send",
        return_value=fake_resp,
    ) as mock_send:
        fetcher = ConfluenceFetcher(
            config=ConfluenceConfig(
                url=BASE,
                auth_type="basic",
                username="u",
                api_token="t",
                spaces_filter="~",
                timeout=12,
            )
        )
        fetcher.ensure_space_allowed("~alice")
    assert mock_send.call_args.kwargs["timeout"] == 12
