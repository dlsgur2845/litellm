"""
Tests for POST /session/logout and revoke_ui_session_keys
(litellm/proxy/management_endpoints/session_endpoints.py).
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from fastapi import HTTPException, Response

from litellm.constants import LITELLM_UI_SESSION_DURATION, UI_SESSION_TOKEN_TEAM_ID
from litellm.litellm_core_utils.duration_parser import duration_in_seconds
from litellm.proxy._types import LiteLLM_VerificationToken, SessionRefreshRequest, UserAPIKeyAuth, hash_token
from litellm.proxy.management_endpoints.session_endpoints import (
    revoke_ui_session_keys,
    session_logout,
    session_refresh,
)

HASHED_TOKEN = "hashed-session-token"
USER_ID = "user-123"


def _session_row(token: str = HASHED_TOKEN, user_id: str = USER_ID) -> LiteLLM_VerificationToken:
    return LiteLLM_VerificationToken(token=token, team_id=UI_SESSION_TOKEN_TEAM_ID, user_id=user_id)


def _make_prisma(
    find_unique_row: LiteLLM_VerificationToken | None = None,
    find_many_rows: list[LiteLLM_VerificationToken] | None = None,
) -> MagicMock:
    prisma = MagicMock()
    table = prisma.db.litellm_verificationtoken
    table.find_unique = AsyncMock(return_value=find_unique_row)
    table.find_many = AsyncMock(return_value=find_many_rows or [])
    table.delete_many = AsyncMock(return_value=1)
    return prisma


def _ui_session_caller(token: str | None = HASHED_TOKEN) -> UserAPIKeyAuth:
    return UserAPIKeyAuth(token=token, team_id=UI_SESSION_TOKEN_TEAM_ID, user_id=USER_ID)


def _patched_globals(prisma):
    return (
        patch(  # test-quality-ok: endpoint reads proxy_server module globals; no injection seam
            "litellm.proxy.proxy_server.prisma_client", prisma
        ),
        patch(  # test-quality-ok: endpoint reads proxy_server module globals; no injection seam
            "litellm.proxy.proxy_server.proxy_logging_obj", None
        ),
        patch(  # test-quality-ok: endpoint reads proxy_server module globals; no injection seam
            "litellm.proxy.proxy_server.user_api_key_cache", MagicMock()
        ),
    )


@pytest.mark.asyncio
async def test_session_logout_revokes_presented_session():
    prisma = _make_prisma(find_unique_row=_session_row())
    persist_mock = AsyncMock()
    evict_mock = AsyncMock()
    p1, p2, p3 = _patched_globals(prisma)

    with (
        p1,
        p2,
        p3,
        patch(
            "litellm.proxy.management_endpoints.session_endpoints.persist_deleted_verification_tokens",
            persist_mock,
        ),
        patch(
            "litellm.proxy.management_endpoints.session_endpoints.delete_cache_key_objects",
            evict_mock,
        ),
    ):
        response = await session_logout(
            response=Response(),
            user_api_key_dict=_ui_session_caller(),
        )

    assert response.message == "Session revoked."
    delete_kwargs = prisma.db.litellm_verificationtoken.delete_many.call_args.kwargs
    assert delete_kwargs["where"] == {"token": HASHED_TOKEN}
    # Audit record persisted before the row is gone.
    persist_mock.assert_awaited_once()
    assert persist_mock.await_args.kwargs["keys"][0].token == HASHED_TOKEN
    # Cache evicted + broadcast even on the delete path.
    evict_mock.assert_awaited_once()
    assert tuple(evict_mock.await_args.kwargs["hashed_tokens"]) == (HASHED_TOKEN,)


@pytest.mark.asyncio
async def test_session_logout_clears_token_cookie():
    prisma = _make_prisma(find_unique_row=_session_row())
    fastapi_response = Response()
    p1, p2, p3 = _patched_globals(prisma)

    with (
        p1,
        p2,
        p3,
        patch(
            "litellm.proxy.management_endpoints.session_endpoints.persist_deleted_verification_tokens",
            AsyncMock(),
        ),
        patch(
            "litellm.proxy.management_endpoints.session_endpoints.delete_cache_key_objects",
            AsyncMock(),
        ),
    ):
        await session_logout(
            response=fastapi_response,
            user_api_key_dict=_ui_session_caller(),
        )

    set_cookie_headers = [v.decode() for k, v in fastapi_response.raw_headers if k == b"set-cookie"]
    assert any(h.startswith('token="";') or h.startswith("token=;") for h in set_cookie_headers)


@pytest.mark.asyncio
async def test_session_logout_refuses_non_ui_session_key():
    """The endpoint must not become a generic key-deletion oracle: a normal
    virtual key (no UI team id) is refused outright."""
    prisma = _make_prisma()
    p1, p2, p3 = _patched_globals(prisma)

    with p1, p2, p3:
        with pytest.raises(HTTPException) as exc_info:
            await session_logout(
                response=Response(),
                user_api_key_dict=UserAPIKeyAuth(token=HASHED_TOKEN, team_id="some-real-team", user_id=USER_ID),
            )

    assert exc_info.value.status_code == 403
    prisma.db.litellm_verificationtoken.delete_many.assert_not_called()


@pytest.mark.asyncio
async def test_session_logout_is_idempotent_when_row_already_gone():
    prisma = _make_prisma(find_unique_row=None)
    evict_mock = AsyncMock()
    p1, p2, p3 = _patched_globals(prisma)

    with (
        p1,
        p2,
        p3,
        patch(
            "litellm.proxy.management_endpoints.session_endpoints.delete_cache_key_objects",
            evict_mock,
        ),
    ):
        response = await session_logout(
            response=Response(),
            user_api_key_dict=_ui_session_caller(),
        )

    assert response.message == "Session already revoked."
    prisma.db.litellm_verificationtoken.delete_many.assert_not_called()
    # The cache entry may outlive the row; evict regardless.
    evict_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_session_logout_requires_db():
    p2 = patch("litellm.proxy.proxy_server.proxy_logging_obj", None)
    p3 = patch("litellm.proxy.proxy_server.user_api_key_cache", MagicMock())
    with (
        patch(  # test-quality-ok: endpoint reads proxy_server module globals; no injection seam
            "litellm.proxy.proxy_server.prisma_client", None
        ),
        p2,
        p3,
    ):
        with pytest.raises(HTTPException) as exc_info:
            await session_logout(
                response=Response(),
                user_api_key_dict=_ui_session_caller(),
            )

    assert exc_info.value.status_code == 500


@pytest.mark.asyncio
async def test_revoke_ui_session_keys_revokes_all_and_broadcasts():
    rows = [_session_row(token="t1"), _session_row(token="t2"), _session_row(token="t3")]
    prisma = _make_prisma(find_many_rows=rows)
    persist_mock = AsyncMock()
    evict_mock = AsyncMock()
    p1, p2, p3 = _patched_globals(prisma)

    with (
        p1,
        p2,
        p3,
        patch(
            "litellm.proxy.management_endpoints.session_endpoints.persist_deleted_verification_tokens",
            persist_mock,
        ),
        patch(
            "litellm.proxy.management_endpoints.session_endpoints.delete_cache_key_objects",
            evict_mock,
        ),
    ):
        revoked = await revoke_ui_session_keys(
            user_id=USER_ID,
            user_api_key_dict=_ui_session_caller(),
        )

    assert revoked == 3
    find_kwargs = prisma.db.litellm_verificationtoken.find_many.call_args.kwargs
    assert find_kwargs["where"] == {"user_id": USER_ID, "team_id": UI_SESSION_TOKEN_TEAM_ID}
    delete_kwargs = prisma.db.litellm_verificationtoken.delete_many.call_args.kwargs
    assert delete_kwargs["where"] == {"token": {"in": ["t1", "t2", "t3"]}}
    persist_mock.assert_awaited_once()
    evict_mock.assert_awaited_once()
    assert evict_mock.await_args.kwargs["hashed_tokens"] == ["t1", "t2", "t3"]


@pytest.mark.asyncio
async def test_revoke_ui_session_keys_keeps_callers_session():
    rows = [_session_row(token="t1"), _session_row(token=HASHED_TOKEN), _session_row(token="t3")]
    prisma = _make_prisma(find_many_rows=rows)
    p1, p2, p3 = _patched_globals(prisma)

    with (
        p1,
        p2,
        p3,
        patch(
            "litellm.proxy.management_endpoints.session_endpoints.persist_deleted_verification_tokens",
            AsyncMock(),
        ),
        patch(
            "litellm.proxy.management_endpoints.session_endpoints.delete_cache_key_objects",
            AsyncMock(),
        ),
    ):
        revoked = await revoke_ui_session_keys(
            user_id=USER_ID,
            user_api_key_dict=_ui_session_caller(),
            keep_hashed_token=HASHED_TOKEN,
        )

    assert revoked == 2
    delete_kwargs = prisma.db.litellm_verificationtoken.delete_many.call_args.kwargs
    assert delete_kwargs["where"] == {"token": {"in": ["t1", "t3"]}}


@pytest.mark.asyncio
async def test_revoke_ui_session_keys_noop_when_no_sessions():
    prisma = _make_prisma(find_many_rows=[])
    p1, p2, p3 = _patched_globals(prisma)

    with p1, p2, p3:
        revoked = await revoke_ui_session_keys(
            user_id=USER_ID,
            user_api_key_dict=_ui_session_caller(),
        )

    assert revoked == 0
    prisma.db.litellm_verificationtoken.delete_many.assert_not_called()


@pytest.mark.asyncio
async def test_revoke_ui_session_keys_failure_is_swallowed():
    """The password write has already committed when this runs; a revocation
    failure must not fail the caller's request."""
    prisma = _make_prisma(find_many_rows=[_session_row(token="t1")])
    prisma.db.litellm_verificationtoken.delete_many = AsyncMock(side_effect=RuntimeError("db down"))
    p1, p2, p3 = _patched_globals(prisma)

    with (
        p1,
        p2,
        p3,
        patch(
            "litellm.proxy.management_endpoints.session_endpoints.persist_deleted_verification_tokens",
            AsyncMock(),
        ),
    ):
        revoked = await revoke_ui_session_keys(
            user_id=USER_ID,
            user_api_key_dict=_ui_session_caller(),
        )

    assert revoked == 0


@pytest.mark.asyncio
async def test_revoke_ui_session_keys_noop_without_db():
    with patch(  # test-quality-ok: helper reads proxy_server module globals; no injection seam
        "litellm.proxy.proxy_server.prisma_client", None
    ):
        revoked = await revoke_ui_session_keys(
            user_id=USER_ID,
            user_api_key_dict=_ui_session_caller(),
        )

    assert revoked == 0


# ---------------------------------------------------------------------------
# POST /session/refresh
# ---------------------------------------------------------------------------

MASTER_KEY = "sk-test-master-key-for-session-refresh"
SESSION_KEY = "sk-ui-session-key"


def _session_jwt(key: str = SESSION_KEY, expires_in: int = 600, signing_key: str = MASTER_KEY) -> str:
    claims = {
        "user_id": USER_ID,
        "key": key,
        "user_email": "user@example.com",
        "user_role": "proxy_admin",
        "login_method": "username_password",
        "exp": int((datetime.now(timezone.utc) + timedelta(seconds=expires_in)).timestamp()),
        "session_duration_seconds": 1,
    }
    return jwt.encode(claims, signing_key, algorithm="HS256")


def _refresh_prisma() -> MagicMock:
    prisma = MagicMock()
    prisma.db.litellm_verificationtoken.update_many = AsyncMock(return_value=1)
    return prisma


async def _refresh(prisma: MagicMock, caller: UserAPIKeyAuth, token: str, evict_mock: AsyncMock | None = None):
    p1, p2, p3 = _patched_globals(prisma)
    with (
        p1,
        p2,
        p3,
        patch(  # test-quality-ok: endpoint reads proxy_server module globals; no injection seam
            "litellm.proxy.proxy_server.master_key", MASTER_KEY
        ),
        patch(
            "litellm.proxy.management_endpoints.session_endpoints.delete_cache_key_objects",
            evict_mock or AsyncMock(),
        ),
    ):
        return await session_refresh(data=SessionRefreshRequest(token=token), user_api_key_dict=caller)


@pytest.mark.asyncio
async def test_session_refresh_extends_the_session_key_and_reissues_its_jwt():
    prisma = _refresh_prisma()
    evict_mock = AsyncMock()
    presented = _session_jwt()

    response = await _refresh(prisma, _ui_session_caller(hash_token(SESSION_KEY)), presented, evict_mock)

    update_kwargs = prisma.db.litellm_verificationtoken.update_many.call_args.kwargs
    assert update_kwargs["where"] == {"token": hash_token(SESSION_KEY)}
    new_expiry = update_kwargs["data"]["expires"]
    old_claims = jwt.decode(presented, MASTER_KEY, algorithms=["HS256"])
    new_claims = jwt.decode(response.token, MASTER_KEY, algorithms=["HS256"])
    # The key row and the reissued JWT run out at the same instant, later than the old JWT did.
    assert new_claims["exp"] == int(new_expiry.timestamp())
    assert new_claims["exp"] > old_claims["exp"]
    assert new_claims["session_duration_seconds"] == duration_in_seconds(LITELLM_UI_SESSION_DURATION)
    # Same session: every other claim, the key included, is carried over unchanged.
    unchanged = {k: v for k, v in old_claims.items() if k not in ("exp", "session_duration_seconds")}
    assert {k: new_claims[k] for k in unchanged} == unchanged
    # The cached key object still holds the old expiry, so it is evicted.
    evict_mock.assert_awaited_once()
    assert tuple(evict_mock.await_args.kwargs["hashed_tokens"]) == (hash_token(SESSION_KEY),)


@pytest.mark.asyncio
async def test_session_refresh_refuses_non_ui_session_key():
    prisma = _refresh_prisma()

    with pytest.raises(HTTPException) as exc_info:
        await _refresh(
            prisma,
            UserAPIKeyAuth(token=hash_token(SESSION_KEY), team_id="some-real-team", user_id=USER_ID),
            _session_jwt(),
        )

    assert exc_info.value.status_code == 403
    prisma.db.litellm_verificationtoken.update_many.assert_not_called()


@pytest.mark.asyncio
async def test_session_refresh_refuses_a_jwt_that_belongs_to_another_session():
    """A live session must not be able to renew a JWT it does not own, e.g. one captured from an
    earlier session of the same user whose key has since been revoked."""
    prisma = _refresh_prisma()

    with pytest.raises(HTTPException) as exc_info:
        await _refresh(
            prisma,
            _ui_session_caller(hash_token(SESSION_KEY)),
            _session_jwt(key="sk-some-other-session-key"),
        )

    assert exc_info.value.status_code == 401
    prisma.db.litellm_verificationtoken.update_many.assert_not_called()


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(_session_jwt(expires_in=-5), id="expired"),
        pytest.param(_session_jwt(signing_key="sk-not-this-proxys-master-key"), id="signed-with-another-key"),
        pytest.param("not-a-jwt", id="garbage"),
        pytest.param(jwt.encode({"key": SESSION_KEY}, MASTER_KEY, algorithm="HS256")[:-2], id="tampered"),
    ],
)
@pytest.mark.asyncio
async def test_session_refresh_refuses_a_jwt_this_proxy_would_not_accept(token):
    prisma = _refresh_prisma()

    with pytest.raises(HTTPException) as exc_info:
        await _refresh(prisma, _ui_session_caller(hash_token(SESSION_KEY)), token)

    assert exc_info.value.status_code == 401
    prisma.db.litellm_verificationtoken.update_many.assert_not_called()

