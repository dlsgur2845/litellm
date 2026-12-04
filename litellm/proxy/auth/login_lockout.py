"""Account lockout for dashboard users who sign in with a password stored in the database.

``login_throttle`` limits failures per source address. This counts them per account, in the user
row's ``metadata``, so the limit holds across source addresses, workers and restarts. After
``MAX_LOGIN_ATTEMPTS`` wrong passwords in a row the account refuses every sign-in, right or wrong,
for ``LOGIN_LOCKOUT_MINUTES``. Leaving ``MAX_LOGIN_ATTEMPTS`` unset stops the counting, and a lock
that is already written still runs out on its own. ``python -m litellm.proxy.auth.unblock_user``
clears a lock by hand. Sign-ins with the env admin credentials have no user row and are never locked.
"""

import json
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Final

from pydantic import TypeAdapter, ValidationError

from litellm._logging import verbose_proxy_logger
from litellm.proxy._types import ProxyErrorTypes, ProxyException
from litellm.proxy.utils import PrismaClient
from litellm.repositories.user_repository import UserRepository

MAX_LOGIN_ATTEMPTS_ENV: Final = "MAX_LOGIN_ATTEMPTS"
LOGIN_LOCKOUT_MINUTES_ENV: Final = "LOGIN_LOCKOUT_MINUTES"
DEFAULT_LOCKOUT_MINUTES: Final = 15

FAILED_ATTEMPTS_KEY: Final = "failed_login_attempts"
LOCKED_UNTIL_KEY: Final = "login_locked_until"

_METADATA: Final = TypeAdapter(dict[str, object])


@dataclass(frozen=True, slots=True)
class LockoutPolicy:
    max_attempts: int
    lockout: timedelta


@dataclass(frozen=True, slots=True)
class FailedSignIn:
    metadata: Mapping[str, object]
    notice: str


def _positive_int(raw: str | None) -> int | None:
    if raw is None or not raw.strip().isdigit():
        return None
    return int(raw) or None


def lockout_policy() -> LockoutPolicy | None:
    max_attempts: Final = _positive_int(os.getenv(MAX_LOGIN_ATTEMPTS_ENV))
    if max_attempts is None:
        return None
    minutes: Final = _positive_int(os.getenv(LOGIN_LOCKOUT_MINUTES_ENV)) or DEFAULT_LOCKOUT_MINUTES
    return LockoutPolicy(max_attempts=max_attempts, lockout=timedelta(minutes=minutes))


def user_metadata(raw_metadata: object) -> Mapping[str, object]:
    """The user row's metadata as a mapping, whether the column came back decoded or as JSON text."""
    try:
        if isinstance(raw_metadata, str):
            return MappingProxyType(_METADATA.validate_json(raw_metadata))
        return MappingProxyType(_METADATA.validate_python(raw_metadata or {}))
    except ValidationError:
        return MappingProxyType({})


def _locked_until(metadata: Mapping[str, object]) -> datetime | None:
    stored: Final = metadata.get(LOCKED_UNTIL_KEY)
    if not isinstance(stored, str):
        return None
    try:
        parsed: Final = datetime.fromisoformat(stored)
    except ValueError:
        verbose_proxy_logger.warning("Ignoring unreadable %s value %r", LOCKED_UNTIL_KEY, stored)
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def refuse_if_locked(metadata: Mapping[str, object], now: datetime) -> None:
    """Raise ``ProxyException`` (403) while the account's lock is still running."""
    locked_until: Final = _locked_until(metadata)
    if locked_until is None or now >= locked_until:
        return
    minutes_left: Final = math.ceil((locked_until - now).total_seconds() / 60)
    raise ProxyException(
        message=f"Account locked due to too many failed attempts. Try again in {minutes_left} minutes.",
        type=ProxyErrorTypes.auth_error,
        param="account_locked",
        code=403,
    )


def count_failure(metadata: Mapping[str, object], policy: LockoutPolicy, now: datetime) -> FailedSignIn:
    """The metadata to store after one more wrong password, and what to tell the person signing in.

    Reaching the limit starts the lock and zeroes the count, so counting starts fresh once the lock runs out."""
    stored_attempts: Final = metadata.get(FAILED_ATTEMPTS_KEY)
    attempts: Final = (stored_attempts if isinstance(stored_attempts, int) else 0) + 1
    if attempts < policy.max_attempts:
        return FailedSignIn(
            metadata=MappingProxyType({**metadata, FAILED_ATTEMPTS_KEY: attempts}),
            notice=f"Remaining attempts: {policy.max_attempts - attempts}",
        )
    return FailedSignIn(
        metadata=MappingProxyType(
            {**metadata, FAILED_ATTEMPTS_KEY: 0, LOCKED_UNTIL_KEY: (now + policy.lockout).isoformat()}
        ),
        notice=f"Account locked for {int(policy.lockout.total_seconds() // 60)} minutes.",
    )


def without_lockout(metadata: Mapping[str, object]) -> Mapping[str, object] | None:
    """The metadata with the count and lock removed, or None when there is nothing to remove."""
    if not metadata.get(FAILED_ATTEMPTS_KEY) and not metadata.get(LOCKED_UNTIL_KEY):
        return None
    return MappingProxyType(
        {key: value for key, value in metadata.items() if key not in (FAILED_ATTEMPTS_KEY, LOCKED_UNTIL_KEY)}
    )


async def _save_metadata(prisma_client: PrismaClient, user_id: str, metadata: Mapping[str, object]) -> None:
    try:
        await UserRepository(prisma_client).table.update(
            where={"user_id": user_id},
            data={"metadata": json.dumps(dict(metadata), default=str)},
        )
    except Exception as e:  # noqa: BLE001  # lockout bookkeeping must never turn a sign-in into a 500
        verbose_proxy_logger.error("Could not save sign-in lockout state for user %s: %s", user_id, e)


async def record_failed_sign_in(
    prisma_client: PrismaClient | None,
    user_id: str,
    metadata: Mapping[str, object],
    now: datetime,
) -> str:
    """Count one wrong password against the account and return the notice for the rejection message."""
    policy: Final = lockout_policy()
    if policy is None:
        return ""
    failed: Final = count_failure(metadata, policy, now)
    if prisma_client is not None:
        await _save_metadata(prisma_client, user_id, failed.metadata)
    return failed.notice


async def clear_after_successful_sign_in(
    prisma_client: PrismaClient | None,
    user_id: str,
    metadata: Mapping[str, object],
) -> None:
    cleared: Final = without_lockout(metadata)
    if cleared is None or prisma_client is None:
        return
    await _save_metadata(prisma_client, user_id, cleared)
