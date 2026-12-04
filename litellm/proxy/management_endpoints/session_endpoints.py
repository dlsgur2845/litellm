"""
UI session revocation.

POST /session/logout — revoke the UI session key this request authenticated with.
POST /session/refresh — push that key's expiry out and reissue its session JWT.
revoke_ui_session_keys — revoke every UI session key a user holds (password writes, new sign-ins).

Logging out of the dashboard was purely client-side (cookies cleared, redirect);
the DB-backed virtual key minted at login stayed valid until
LITELLM_UI_SESSION_DURATION elapsed, so a captured token kept working access
after logout, and changing a password did not invalidate existing sessions.

Deliberately NOT reusing /key/delete: its `can_modify_verification_token`
ownership checks can reject low-privilege roles, and a self-revoke endpoint
that takes no body cannot be aimed at other keys.
"""

from typing import TYPE_CHECKING, Annotated, Final, cast

import jwt
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import TypeAdapter, ValidationError

from litellm._logging import verbose_proxy_logger
from litellm.constants import UI_SESSION_TOKEN_TEAM_ID
from litellm.proxy._types import (
    CommonProxyErrors,
    HTTPExceptionErrorDetail,
    LiteLLM_VerificationToken,
    SessionLogoutResponse,
    SessionRefreshRequest,
    SessionRefreshResponse,
    UserAPIKeyAuth,
    hash_token,
)
from litellm.proxy.auth.auth_checks import delete_cache_key_objects
from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
from litellm.proxy.management_endpoints.key_management_endpoints import (  # noqa: F401  # legacy module exports
    _persist_deleted_verification_tokens,  # pyright: ignore[reportPrivateUsage,reportUnusedImport]  # backwards-compatible package export
    persist_deleted_verification_tokens,
)
from litellm.repositories.verification_token_repository import (
    VerificationTokenRepository,
)

if TYPE_CHECKING:
    from prisma import types as prisma_types

    from litellm.types.proxy.ui_sso import ReturnedUITokenObject

router: Final = APIRouter()

_TOKEN_LIST: Final = TypeAdapter(list[str])
_SESSION_CLAIMS: Final = TypeAdapter(dict[str, object])


def _error_detail(message: str) -> HTTPExceptionErrorDetail:
    detail: Final[HTTPExceptionErrorDetail] = {"error": message}
    return detail


async def revoke_ui_session_keys(
    user_id: str,
    user_api_key_dict: UserAPIKeyAuth,
    *,
    keep_hashed_token: str | None = None,
    litellm_changed_by: str | None = None,
    reason: str = "a password change",
) -> int:
    """Revoke every UI session key belonging to ``user_id``, except
    ``keep_hashed_token`` (the caller's own session on a self-service password
    change; the other password-write paths and a new sign-in revoke all).

    Best-effort: the password write or sign-in this runs for has already been
    decided, so a revocation failure is logged loudly rather than failing the
    request — the unrevoked keys still expire at LITELLM_UI_SESSION_DURATION.

    Returns the number of sessions revoked.
    """
    from litellm.proxy.proxy_server import prisma_client, proxy_logging_obj, user_api_key_cache

    if prisma_client is None:
        return 0

    try:
        where_user_sessions: Final[prisma_types.LiteLLM_VerificationTokenWhereInput] = {
            "user_id": user_id,
            "team_id": UI_SESSION_TOKEN_TEAM_ID,
        }
        rows: Final = cast(  # cast-ok: find_many returns prisma rows shaped like the pydantic model
            "tuple[LiteLLM_VerificationToken, ...]",
            tuple(await VerificationTokenRepository(prisma_client).table.find_many(where=where_user_sessions)),
        )
        revoked_rows: Final = tuple(row for row in rows if row.token is not None and row.token != keep_hashed_token)
        if not revoked_rows:
            return 0
        revoked_tokens: Final = _TOKEN_LIST.validate_python(tuple(row.token for row in revoked_rows))

        await persist_deleted_verification_tokens(
            keys=revoked_rows,
            prisma_client=prisma_client,
            user_api_key_dict=user_api_key_dict,
            litellm_changed_by=litellm_changed_by,
        )
        where_revoked: Final[prisma_types.LiteLLM_VerificationTokenWhereInput] = {"token": {"in": revoked_tokens}}
        await VerificationTokenRepository(prisma_client).table.delete_many(where=where_revoked)
        await delete_cache_key_objects(
            hashed_tokens=revoked_tokens,
            user_api_key_cache=user_api_key_cache,
            proxy_logging_obj=proxy_logging_obj,
        )
        verbose_proxy_logger.info(
            "Revoked %s UI session key(s) for user_id=%s after %s",
            len(revoked_tokens),
            user_id,
            reason,
        )
        return len(revoked_tokens)
    except Exception:  # noqa: BLE001  # the password write committed; revocation must not undo that
        verbose_proxy_logger.exception(
            "Failed to revoke UI session keys for user_id=%s; existing sessions remain valid until they expire",
            user_id,
        )
        return 0


@router.post(
    "/session/logout",
    tags=("UI Session",),
)
async def session_logout(
    response: Response,
    user_api_key_dict: Annotated[UserAPIKeyAuth, Depends(user_api_key_auth)],
) -> SessionLogoutResponse:
    """
    Revoke the UI session key this request authenticated with.

    Only accepts UI session keys (minted by dashboard login); any other
    credential is refused, so this can never be used to delete arbitrary keys.
    Revokes only the presented session, not the user's other sessions.
    Idempotent: logging out an already-revoked session succeeds.
    """
    from litellm.proxy.proxy_server import prisma_client, proxy_logging_obj, user_api_key_cache

    if prisma_client is None:
        raise HTTPException(
            status_code=500,
            detail=_error_detail(CommonProxyErrors.db_not_connected_error.value),
        )

    if user_api_key_dict.team_id != UI_SESSION_TOKEN_TEAM_ID:
        raise HTTPException(
            status_code=403,
            detail=_error_detail("Only UI session tokens can be revoked through this endpoint."),
        )

    hashed_token: Final = user_api_key_dict.token
    revoked = False
    if hashed_token is not None:
        where_token: Final[prisma_types.LiteLLM_VerificationTokenWhereUniqueInput] = {"token": hashed_token}
        row: Final = await VerificationTokenRepository(prisma_client).table.find_unique(where=where_token)
        # A missing row means the session is already revoked (or an
        # EXPERIMENTAL_UI_LOGIN blob token); logout is idempotent either way.
        if row is not None:
            caller_row: Final = cast(  # cast-ok: find_unique returns a prisma row shaped like the pydantic model
                "LiteLLM_VerificationToken", row
            )
            await persist_deleted_verification_tokens(
                keys=(caller_row,),
                prisma_client=prisma_client,
                user_api_key_dict=user_api_key_dict,
            )
            await VerificationTokenRepository(prisma_client).table.delete_many(where=where_token)
            revoked = True
        await delete_cache_key_objects(
            hashed_tokens=(hashed_token,),
            user_api_key_cache=user_api_key_cache,
            proxy_logging_obj=proxy_logging_obj,
        )

    # The server set this cookie at login (set_session_token_cookie); clear it
    # here too so logout works even if the client-side clear is skipped.
    response.delete_cookie("token")
    return SessionLogoutResponse(
        message="Session revoked." if revoked else "Session already revoked.",
    )


@router.post(
    "/session/refresh",
    tags=("UI Session",),
)
async def session_refresh(
    data: SessionRefreshRequest,
    user_api_key_dict: Annotated[UserAPIKeyAuth, Depends(user_api_key_auth)],
) -> SessionRefreshResponse:
    """
    Slide the UI session this request authenticated with.

    Pushes the session key's expiry LITELLM_UI_SESSION_DURATION into the future
    and returns the session JWT reissued with the matching ``exp``. The key
    itself is unchanged, so requests already in flight keep working. Only the
    session that owns the presented JWT can renew it: the JWT must be signed by
    this proxy, unexpired, and carry the key this request authenticated with.
    """
    from litellm.proxy.auth.login_utils import encode_ui_session_jwt, ui_session_expiry
    from litellm.proxy.proxy_server import master_key, prisma_client, proxy_logging_obj, user_api_key_cache

    if prisma_client is None or master_key is None:
        raise HTTPException(
            status_code=500,
            detail=_error_detail(CommonProxyErrors.db_not_connected_error.value),
        )

    if user_api_key_dict.team_id != UI_SESSION_TOKEN_TEAM_ID:
        raise HTTPException(
            status_code=403,
            detail=_error_detail("Only UI session tokens can be renewed through this endpoint."),
        )

    try:
        claims: Final = _SESSION_CLAIMS.validate_python(jwt.decode(data.token, master_key, algorithms=["HS256"]))
    except (jwt.InvalidTokenError, ValidationError) as e:
        raise HTTPException(status_code=401, detail=_error_detail("Session token is invalid or expired.")) from e

    hashed_token: Final = user_api_key_dict.token
    session_key: Final = claims.get("key")
    if hashed_token is None or not isinstance(session_key, str) or hash_token(session_key) != hashed_token:
        raise HTTPException(
            status_code=401,
            detail=_error_detail("Session token does not belong to the session making this request."),
        )

    expires_at: Final = ui_session_expiry()
    where_token: Final[prisma_types.LiteLLM_VerificationTokenWhereInput] = {"token": hashed_token}
    await VerificationTokenRepository(prisma_client).table.update_many(
        where=where_token,
        data={"expires": expires_at},
    )
    await delete_cache_key_objects(
        hashed_tokens=(hashed_token,),
        user_api_key_cache=user_api_key_cache,
        proxy_logging_obj=proxy_logging_obj,
    )
    return SessionRefreshResponse(
        token=encode_ui_session_jwt(
            cast("ReturnedUITokenObject", claims),  # cast-ok: claims this proxy signed from a ReturnedUITokenObject
            master_key,
            expires_at,
        )
    )
