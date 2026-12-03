"""Authentication, scope policy, and what an unauthenticated caller can see."""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp.server.auth import AccessToken
from fastmcp.utilities.authorization import AuthContext, require_scopes

from subzero.auth import scopes
from subzero.auth.clients import app_for_redirect_uris
from subzero.auth.provider import _identities, build_auth_provider
from subzero.auth.scopes import (
    ALL_SCOPES,
    DEFAULT_SCOPES,
    expand,
    provider_from_client,
    resolve_client_scopes,
)
from subzero.config import Settings


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "database_url": "postgres://unused",
        "auth_mode": "static",
        "static_tokens": {"tok": "me@example.com"},
        "allowed_subjects": ["me@example.com"],
        "classifier": "rules",
        "storage_backend": "local",
    }
    base.update(overrides)
    return Settings(**base)


# ------------------------------------------------------------ scope policy


def test_expand_shorthands() -> None:
    assert expand(["*"]) == set(ALL_SCOPES) - set(scopes.EXEC_SCOPES)
    assert expand(["*", *scopes.EXEC_SCOPES]) == set(ALL_SCOPES)
    assert expand(["*", scopes.AGENTS_EXEC]) == set(ALL_SCOPES) - {scopes.CLI_RUN}
    assert expand(["read"]) == {s for s in ALL_SCOPES if s.endswith(":read")}
    assert expand([scopes.MEMORY_WRITE]) == {scopes.MEMORY_WRITE}


def test_unknown_scopes_are_dropped_not_granted() -> None:
    assert expand(["memory:write", "root:everything", ""]) == {scopes.MEMORY_WRITE}


def test_default_is_read_only() -> None:
    granted = resolve_client_scopes({}, client_id="new-client", app=None)
    assert granted == set(DEFAULT_SCOPES)
    assert not any(s.endswith(":write") for s in granted)


def test_an_unmatched_client_never_gets_exec() -> None:
    """agents:exec is granted by name only: not by the default, "read" or "*"."""
    granted = resolve_client_scopes({}, client_id="new-client", app=None)
    assert scopes.AGENTS_EXEC not in granted
    assert scopes.AGENTS_EXEC not in expand(["read"])
    # The quickstart policy in .env.local.example is {"*": ["*"]}, so a
    # wildcard that carried exec would hand every chat app a shell on the
    # user's machine.
    assert scopes.AGENTS_EXEC not in expand(["*"])
    assert scopes.CLI_RUN not in expand(["*"])
    assert scopes.CLI_RUN not in resolve_client_scopes(
        {"*": ["*"]}, client_id="a-chatgpt-client", app="chatgpt"
    )
    assert scopes.AGENTS_EXEC not in resolve_client_scopes(
        {"*": ["*"]}, client_id="a-chatgpt-client", app="chatgpt"
    )
    assert scopes.AGENTS_EXEC in expand([scopes.AGENTS_EXEC])
    assert scopes.AGENTS_EXEC in expand(["*", scopes.AGENTS_EXEC])
    assert scopes.AGENTS_EXEC in resolve_client_scopes(
        {"my-cli": ["*", scopes.AGENTS_EXEC]}, client_id="my-cli", app=None
    )


def test_exact_client_id_wins_over_app_match() -> None:
    policy = {"abc123": ["memory:read"], "chatgpt": ["*"]}
    granted = resolve_client_scopes(policy, client_id="abc123", app="chatgpt")
    assert granted == {scopes.MEMORY_READ}


def test_app_match() -> None:
    policy = {"grok": ["read"], "*": ["*"]}
    granted = resolve_client_scopes(policy, client_id="xyz", app="grok")
    assert granted == set(expand(["read"]))


def test_wildcard_default_applies_when_nothing_matches() -> None:
    policy = {"*": ["memory:read", "context:read"]}
    granted = resolve_client_scopes(policy, client_id="q", app=None)
    assert granted == {scopes.MEMORY_READ, scopes.CONTEXT_READ}


@pytest.mark.parametrize("app", ["chatgpt", "claude", "gemini", "grok", "muse"])
def test_every_app_gets_the_same_read_surface_under_a_uniform_policy(app: str) -> None:
    """One policy for all five providers: no app silently gains or loses a
    tool. Detection only ever changes result-size defaults, never grants."""
    policy = {"*": ["*"]}
    granted = resolve_client_scopes(policy, client_id=f"{app}-client", app=app)
    assert granted == set(expand(["*"]))
    assert scopes.AGENTS_EXEC not in granted  # remote execution is never wildcarded
    assert scopes.CONTEXT_READ in granted and scopes.MEMORY_WRITE in granted


def test_an_unknown_app_is_read_only() -> None:
    granted = resolve_client_scopes({}, client_id="stranger", app="something-new")
    assert granted == set(DEFAULT_SCOPES)
    assert not any(s.endswith(":write") or s == "email:send" for s in granted)


@pytest.mark.parametrize(
    ("redirect_uris", "expected"),
    [
        (["https://claude.ai/api/mcp/auth_callback"], "claude"),
        (["https://chatgpt.com/connector_platform_oauth_redirect"], "chatgpt"),
        (["https://grok.com/connectors-oauth-exchange-code/"], "grok"),
        (
            [
                "https://oauth-redirect.googleusercontent.com/r/x",
                "https://oauth-redirect-sandbox.googleusercontent.com/a/x",
            ],
            "gemini",
        ),
        (["http://localhost:53682/callback"], None),
        (["https://claude.ai/api/mcp/auth_callback", "http://localhost:1/cb"], None),
        (
            [
                "https://claude.ai/api/mcp/auth_callback",
                "https://grok.com/connectors-oauth-exchange-code/",
            ],
            None,
        ),
        (["https://claude.ai.attacker.example/api/mcp/auth_callback"], None),
        ([], None),
    ],
)
def test_app_comes_from_redirect_uris(redirect_uris: list[str], expected: str | None) -> None:
    assert app_for_redirect_uris(redirect_uris) == expected


def _google_provider(policy: dict[str, list[str]]) -> Any:
    from key_value.aio.stores.memory import MemoryStore

    settings = _settings(
        auth_mode="google",
        base_url="https://memory.example.com",
        oauth_client_id="123.apps.googleusercontent.com",
        oauth_client_secret="secret",
        oauth_signing_key="k" * 64,
        client_scope_policy=policy,
    )
    provider = build_auth_provider(settings, client_storage=MemoryStore())
    provider.get_routes("/mcp")  # initialises the issuer that signs client tokens
    return provider


async def _token_for_client(provider: Any, name: str, redirect_uri: str) -> AccessToken:
    """A verified upstream token as the proxy sees it for a registered client."""
    from mcp.shared.auth import OAuthClientInformationFull
    from pydantic import AnyUrl

    client_id = f"client-{abs(hash((name, redirect_uri)))}"
    await provider.register_client(
        OAuthClientInformationFull(
            client_id=client_id,
            client_name=name,
            redirect_uris=[AnyUrl(redirect_uri)],
            token_endpoint_auth_method="none",
        )
    )
    issued = provider.jwt_issuer.issue_access_token(
        client_id=client_id, scopes=[], jti="j", expires_in=60
    )
    return AccessToken(
        token=issued,
        client_id="google-user-id",
        scopes=["openid", "email"],
        claims={"email": "me@example.com"},
    )


async def test_a_client_named_like_an_app_gets_nothing_extra() -> None:
    """The display name is the client's own claim; only its redirect URI is proof."""
    provider = _google_provider({"chatgpt": ["*"]})
    token = await _token_for_client(provider, "ChatGPT", "http://localhost:4000/cb")
    result = await provider._apply_policy(token)
    assert result is not None
    assert scopes.MEMORY_WRITE not in result.scopes
    assert result.claims["sz_provider"] == "chatgpt"  # audit guess, grants nothing


async def test_a_client_on_the_apps_callback_gets_the_apps_scopes() -> None:
    provider = _google_provider({"chatgpt": ["*"]})
    token = await _token_for_client(
        provider, "Anything", "https://chatgpt.com/connector_platform_oauth_redirect"
    )
    result = await provider._apply_policy(token)
    assert result is not None
    assert scopes.MEMORY_WRITE in result.scopes
    assert result.claims["sz_provider"] == "chatgpt"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("ChatGPT", "chatgpt"),
        ("Claude Desktop", "claude"),
        ("Google Gemini", "gemini"),
        ("Spark", "unknown"),
        ("SparkNotes", "unknown"),
        ("Grok", "grok"),
        ("OpenAI Connector", "chatgpt"),
        ("Anthropic", "claude"),
        ("Some Random Client", "unknown"),
        (None, "unknown"),
    ],
)
def test_provider_attribution(name: str | None, expected: str) -> None:
    assert provider_from_client(name) == expected


# ---------------------------------------------------------- scope checks


def _ctx(granted: list[str]) -> AuthContext:
    token = AccessToken(
        token="t", client_id="c", scopes=granted, expires_at=None, subject="me@example.com"
    )
    return AuthContext(token=token, component=object())  # type: ignore[arg-type]


def test_require_scopes_allows_and_denies() -> None:
    check = require_scopes(scopes.MEMORY_WRITE)
    assert check(_ctx([scopes.MEMORY_WRITE, scopes.MEMORY_READ])) is True
    assert check(_ctx([scopes.MEMORY_READ])) is False


def test_missing_scopes_are_named_for_the_challenge() -> None:
    check = require_scopes(scopes.MEMORY_WRITE, scopes.SESSIONS_WRITE)
    missing = check.missing_scopes(_ctx([scopes.MEMORY_WRITE]))
    assert missing == {scopes.SESSIONS_WRITE}


def test_absent_token_is_denied() -> None:
    check = require_scopes(scopes.CONTEXT_READ)
    assert check(AuthContext(token=None, component=object())) is False  # type: ignore[arg-type]


# ------------------------------------------------------------- allowlist


def test_identities_collects_every_claim_shape() -> None:
    token = AccessToken(
        token="t",
        client_id="c",
        scopes=[],
        expires_at=None,
        subject="sub-123",
        claims={"email": "Me@Example.com", "upstream_claims": {"preferred_username": "me"}},
    )
    assert _identities(token) == {"sub-123", "me@example.com", "me"}


async def test_non_allowlisted_subject_is_rejected() -> None:
    provider = build_auth_provider(_settings(static_tokens={"tok": "intruder@elsewhere.com"}))
    assert await provider.verify_token("tok") is None


async def test_allowlisted_subject_is_accepted_with_policy_scopes() -> None:
    provider = build_auth_provider(
        _settings(client_scope_policy={"*": ["memory:read", "context:read"]})
    )
    token = await provider.verify_token("tok")
    assert token is not None
    assert set(token.scopes) == {scopes.MEMORY_READ, scopes.CONTEXT_READ}


async def test_invalid_token_is_rejected() -> None:
    provider = build_auth_provider(_settings())
    assert await provider.verify_token("not-a-real-token") is None


# --------------------------------------------------- startup refusals


def test_prod_refuses_auth_none() -> None:
    problems = _settings(
        environment="prod", auth_mode="none", base_url="https://x.example.com"
    ).validate_startup()
    assert any("AUTH_MODE=none" in p for p in problems)


def test_prod_refuses_static_tokens() -> None:
    problems = _settings(environment="prod", base_url="https://x.example.com").validate_startup()
    assert any("AUTH_MODE=static" in p for p in problems)


def test_prod_refuses_plain_http() -> None:
    problems = _settings(environment="prod", base_url="http://x.example.com").validate_startup()
    assert any("https" in p for p in problems)


def test_oauth_mode_requires_an_allowlist() -> None:
    problems = _settings(
        auth_mode="google",
        oauth_client_id="id",
        oauth_client_secret="secret",
        allowed_subjects=[],
    ).validate_startup()
    assert any("ALLOWED_SUBJECTS" in p for p in problems)


def test_oauth_mode_requires_credentials() -> None:
    problems = _settings(auth_mode="google").validate_startup()
    assert any("OAUTH_CLIENT_ID" in p for p in problems)


def test_jev_classifier_requires_a_key() -> None:
    problems = _settings(classifier="jev", typesafe_api_key="").validate_startup()
    assert any("TYPESAFE_API_KEY" in p for p in problems)


def test_threshold_ordering_is_enforced() -> None:
    problems = _settings(review_confidence=0.9, auto_route_confidence=0.5).validate_startup()
    assert any("REVIEW_CONFIDENCE" in p for p in problems)


def test_valid_dev_config_has_no_problems() -> None:
    assert _settings().validate_startup() == []


# ---------------------------------------------------------- resource URI


def test_resource_url_is_a_valid_rfc8707_identifier() -> None:
    settings = _settings(base_url="https://ctx.example.com", server_id="")
    assert settings.resource_url == "https://ctx.example.com/mcp"
    assert "#" not in settings.resource_url


def test_high_entropy_server_id_is_part_of_the_resource_uri() -> None:
    settings = _settings(base_url="https://ctx.example.com", server_id="a1b2c3")
    assert settings.mcp_path == "/mcp/a1b2c3"
    assert settings.resource_url == "https://ctx.example.com/mcp/a1b2c3"


def test_oauth_advertises_exactly_the_mcp_endpoint_as_its_resource() -> None:
    """The protected-resource metadata must name the URL clients dial.
    Regression: it used to say <base>/mcp/mcp."""
    from subzero.auth.provider import build_auth_provider
    from subzero.config import Settings

    settings = Settings(
        database_url="postgres://unused",
        environment="prod",
        base_url="https://memory.example.com",
        auth_mode="google",
        oauth_client_id="123.apps.googleusercontent.com",
        oauth_client_secret="secret",
        oauth_signing_key="k" * 64,
        allowed_subjects=["me@example.com"],
        classifier="rules",
    )
    provider = build_auth_provider(settings)
    assert provider is not None
    assert str(provider._get_resource_url(settings.mcp_path)) == "https://memory.example.com/mcp"
    assert settings.resource_url == "https://memory.example.com/mcp"


async def test_google_tokens_keep_the_scopes_fastmcp_requires() -> None:
    """Regression: the policy replaced the token's scopes with capability
    scopes, so FastMCP's required-scope check (openid, userinfo.email) refused
    every Google sign-in after a successful login."""
    from mcp.server.auth.provider import AccessToken

    from subzero.auth.provider import build_auth_provider
    from subzero.config import Settings

    settings = Settings(
        database_url="postgres://unused",
        environment="prod",
        base_url="https://memory.example.com",
        auth_mode="google",
        oauth_client_id="123.apps.googleusercontent.com",
        oauth_client_secret="secret",
        oauth_signing_key="k" * 64,
        allowed_subjects=["me@example.com"],
        client_scope_policy={"*": ["*"]},
        classifier="rules",
    )
    provider = build_auth_provider(settings)
    assert provider is not None and provider.required_scopes
    upstream = AccessToken(
        token="t",
        client_id="google-user-id",
        scopes=list(provider.required_scopes),
        claims={"email": "me@example.com", "sub": "google-user-id"},
    )

    result = await provider._apply_policy(upstream)  # type: ignore[attr-defined]

    assert result is not None
    assert set(provider.required_scopes) <= set(result.scopes)
    assert "memory:read" in result.scopes

    # A capability scope the token claims for itself is still not honoured
    # unless the server-side policy grants it.
    from subzero.auth.scopes import ALL_SCOPES

    narrow = build_auth_provider(
        settings.model_copy(update={"client_scope_policy": {"*": ["read"]}})
    )
    assert narrow is not None
    claimed = upstream.model_copy(update={"scopes": [*upstream.scopes, *ALL_SCOPES]})
    restricted = await narrow._apply_policy(claimed)  # type: ignore[attr-defined]
    assert restricted is not None
    assert "memory:write" not in restricted.scopes
    assert set(provider.required_scopes) <= set(restricted.scopes)

    stranger = upstream.model_copy(update={"claims": {"email": "someone@else.com"}})
    assert await provider._apply_policy(stranger) is None  # type: ignore[attr-defined]


# ------------------------------------------------------------ server instructions


def test_server_instructions_mention_run_cli_conditionally() -> None:
    """The instructions should not tell a caller to use run_cli_on_mbp when
    the tool is hidden from that caller. The text must mention the tool
    conditionally and say what to do when it is not visible."""
    from subzero.server import SERVER_INSTRUCTIONS

    assert "and you see the run_cli_on_mbp tool" in SERVER_INSTRUCTIONS
    assert "If you do not see run_cli_on_mbp" in SERVER_INSTRUCTIONS
    assert "cli:run" in SERVER_INSTRUCTIONS
