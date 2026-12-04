"""Password-strength policy enforcement for locally-managed proxy users.

Applied at every path that persists a new or changed password for a DB-backed
user (``/user/update``, ``/user/bulk_update``, and the invitation onboarding
claim flow), so the strength bar is configured in one place instead of
per-endpoint.

On top of the configurable length and character-class bar, a password may not
contain a run of sequential or repeated characters, a word from the
``PASSWORD_BLACKLIST`` environment variable, or the account's own id or email.

Also screens new passwords against known data breaches via the
haveibeenpwned.com (HIBP) k-anonymity range API: only the first 5 characters
of the password's SHA-1 hash ever leave the proxy, and the check fails open
(allows the password) when HIBP is unreachable.
"""

import asyncio
import hashlib
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from litellm._logging import verbose_proxy_logger
from litellm._version import version
from litellm.constants import HIBP_RANGE_API_BASE
from litellm.litellm_core_utils.offline_mode import is_offline_mode
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler, get_async_httpx_client
from litellm.proxy._types import ProxyErrorTypes, ProxyException
from litellm.types.llms.custom_http import httpxSpecialProvider

HIBP_TIMEOUT_SECONDS: Final = 5.0

DEFAULT_MIN_LENGTH: Final = 12
MIN_ALLOWED_LENGTH: Final = 8

PASSWORD_BLACKLIST_ENV: Final = "PASSWORD_BLACKLIST"
DEFAULT_PASSWORD_BLACKLIST: Final = "admin,password"
RUN_LENGTH: Final = 4
MIN_IDENTITY_FRAGMENT_LENGTH: Final = 4
_SEQUENCES: Final = ("0123456789", "9876543210", "abcdefghijklmnopqrstuvwxyz", "zyxwvutsrqponmlkjihgfedcba")


def _has_uppercase(password: str) -> bool:
    return any(ch.isupper() for ch in password)


def _has_lowercase(password: str) -> bool:
    return any(ch.islower() for ch in password)


def _has_digit(password: str) -> bool:
    return any(ch.isdigit() for ch in password)


def _has_special_character(password: str) -> bool:
    """Unicode-aware: a letter or digit from ANY script counts as
    alphanumeric, not just ASCII, so an accented letter (e.g. the second
    character of "Passwörd1234") cannot be miscounted as the required
    special character the way an ASCII-only `[^A-Za-z0-9]` regex would."""
    return any(not ch.isalnum() for ch in password)


def _windows(text: str) -> tuple[str, ...]:
    return tuple(text[start : start + RUN_LENGTH] for start in range(len(text) - RUN_LENGTH + 1))


def _has_sequential_run(password: str) -> bool:
    """``RUN_LENGTH`` or more keyboard-trivial neighbours in a row, ascending or descending (1234, dcba)."""
    return any(any(window in sequence for sequence in _SEQUENCES) for window in _windows(password.lower()))


def _has_repeated_run(password: str) -> bool:
    return any(len(set(window)) == 1 for window in _windows(password))


def blacklisted_words() -> tuple[str, ...]:
    configured: Final = os.getenv(PASSWORD_BLACKLIST_ENV, DEFAULT_PASSWORD_BLACKLIST)
    return tuple(word.strip().lower() for word in configured.split(",") if word.strip())


def _identity_fragments(user_id: str | None, user_email: str | None) -> tuple[str, ...]:
    """What names the account: its id, its email, and the email's local part when long enough to be telling."""
    local_part: Final = user_email.split("@", 1)[0] if user_email else ""
    candidates: Final = (user_id, user_email, local_part if len(local_part) >= MIN_IDENTITY_FRAGMENT_LENGTH else None)
    return tuple(candidate.lower() for candidate in candidates if candidate)


@dataclass(frozen=True, slots=True)
class PasswordPolicy:
    min_length: int
    require_uppercase: bool
    require_lowercase: bool
    require_numbers: bool
    require_special_characters: bool


def _configured_min_length(general_settings: Mapping[str, object]) -> int:
    """The configured minimum, floored at MIN_ALLOWED_LENGTH so a nonpositive
    or too-low override (a typo, or `0`/`false` coercing through) cannot
    silently disable the length requirement rather than merely relaxing it."""
    min_length_setting: Final = general_settings.get("password_policy_min_length")
    if isinstance(min_length_setting, bool) or not isinstance(min_length_setting, (int, float)):
        return DEFAULT_MIN_LENGTH
    return max(MIN_ALLOWED_LENGTH, int(min_length_setting))


def get_password_policy(general_settings: Mapping[str, object]) -> PasswordPolicy:
    return PasswordPolicy(
        min_length=_configured_min_length(general_settings),
        require_uppercase=general_settings.get("password_policy_require_uppercase", True) is not False,
        require_lowercase=general_settings.get("password_policy_require_lowercase", True) is not False,
        require_numbers=general_settings.get("password_policy_require_numbers", True) is not False,
        require_special_characters=(
            general_settings.get("password_policy_require_special_characters", True) is not False
        ),
    )


def _policy_violations(
    password: str,
    policy: PasswordPolicy,
    user_id: str | None = None,
    user_email: str | None = None,
) -> tuple[str, ...]:
    lowered: Final = password.lower()
    checks: Final = (
        (len(password) < policy.min_length, f"be at least {policy.min_length} characters long"),
        (policy.require_uppercase and not _has_uppercase(password), "include an uppercase letter"),
        (policy.require_lowercase and not _has_lowercase(password), "include a lowercase letter"),
        (not any(ch.isalpha() for ch in password), "include a letter"),
        (policy.require_numbers and not _has_digit(password), "include a number"),
        (policy.require_special_characters and not _has_special_character(password), "include a special character"),
        (
            _has_sequential_run(password),
            f"not contain {RUN_LENGTH} or more sequential characters (e.g. 1234, abcd)",
        ),
        (_has_repeated_run(password), f"not repeat one character {RUN_LENGTH} or more times in a row"),
        (any(word in lowered for word in blacklisted_words()), "not contain a commonly used word"),
        (
            any(fragment in lowered for fragment in _identity_fragments(user_id, user_email)),
            "not contain the account's user ID or email",
        ),
    )
    return tuple(message for failed, message in checks if failed)


def validate_password_policy(
    password: str,
    general_settings: Mapping[str, object],
    *,
    user_id: str | None = None,
    user_email: str | None = None,
) -> None:
    """Raise ``ProxyException`` (400) if ``password`` fails the configured policy.

    ``user_id`` and ``user_email`` name the account the password is for, when the caller knows it,
    so a password built from the account's own name is refused."""
    policy: Final = get_password_policy(general_settings)
    violations: Final = _policy_violations(password, policy, user_id, user_email)
    if not violations:
        return
    raise ProxyException(
        message="Password does not meet the required policy: must " + ", ".join(violations) + ".",
        type=ProxyErrorTypes.validation_error,
        param="password",
        code=400,
    )


def get_hibp_client() -> AsyncHTTPHandler:
    return get_async_httpx_client(
        llm_provider=httpxSpecialProvider.PasswordBreachCheck,
        params={"timeout": HIBP_TIMEOUT_SECONDS},
    )


def _is_suffix_in_range_response(response_body: str, hash_suffix: str) -> bool:
    for line in response_body.upper().splitlines():
        entry_suffix, _, count = line.strip().partition(":")
        if entry_suffix == hash_suffix:
            return int(count.strip() or "0") > 0
    return False


async def _is_password_breached(password: str, client: AsyncHTTPHandler) -> bool:
    # usedforsecurity=False: SHA-1 is only a lookup key into the HIBP dataset, so no security property rests on it
    sha1_hex: Final = hashlib.sha1(password.encode("utf-8"), usedforsecurity=False).hexdigest().upper()
    headers: Final = {
        "Add-Padding": "true",
        "User-Agent": f"litellm-proxy/{version}",
    }
    try:
        response: Final = await client.get(
            f"{HIBP_RANGE_API_BASE}/{sha1_hex[:5]}",
            headers=headers,
        )
        response.raise_for_status()
        breached: Final = _is_suffix_in_range_response(response.text, sha1_hex[5:])
    except Exception as e:  # noqa: BLE001  # fail-open: any HIBP failure skips the check, never breaks the caller
        verbose_proxy_logger.warning("Breached-password check skipped, HIBP lookup failed: %s", e)
        return False
    return breached


def is_breach_check_enabled(general_settings: Mapping[str, object]) -> bool:
    return not is_offline_mode() and general_settings.get("password_policy_check_breached_passwords", True) is not False


async def is_password_breached(
    password: str,
    general_settings: Mapping[str, object],
    client: AsyncHTTPHandler | None = None,
) -> bool:
    """False when the check is disabled, the password is absent from the HIBP
    corpus, or HIBP is unreachable (fail open)."""
    if not is_breach_check_enabled(general_settings):
        return False
    return await _is_password_breached(password, client if client is not None else get_hibp_client())


def breached_password_error() -> ProxyException:
    return ProxyException(
        message=(
            "This password appears in known data breaches and cannot be used. Please choose a different password."
        ),
        type=ProxyErrorTypes.validation_error,
        param="password",
        code=400,
    )


async def validate_password_not_breached(
    password: str,
    general_settings: Mapping[str, object],
    client: AsyncHTTPHandler | None = None,
) -> None:
    """Raise ``ProxyException`` (400) if ``password`` appears in a known data breach.

    Fails open: an unreachable or misbehaving HIBP allows the password."""
    if not await is_password_breached(password, general_settings, client):
        return
    raise breached_password_error()


def _strength_verdict(password: str, general_settings: Mapping[str, object]) -> ProxyException | None:
    try:
        validate_password_policy(password, general_settings)
    except ProxyException as e:
        return e
    return None


async def validate_passwords_bulk(
    passwords: Sequence[str],
    general_settings: Mapping[str, object],
    client: AsyncHTTPHandler | None = None,
) -> Mapping[str, ProxyException | None]:
    """Per-unique-password policy verdicts for a batch: the ProxyException to
    surface, or None when the password is acceptable.

    Deduplicates first, then issues every needed HIBP lookup concurrently, so a
    batch caller pays one HIBP timeout window in the worst case instead of one
    per password (each lookup still fails open independently)."""
    unique_passwords: Final = tuple(dict.fromkeys(passwords))
    strength_verdicts: Final[Mapping[str, ProxyException | None]] = MappingProxyType(
        {password: _strength_verdict(password, general_settings) for password in unique_passwords}
    )
    to_screen: Final = tuple(password for password in unique_passwords if strength_verdicts[password] is None)
    breached_flags: Final = await asyncio.gather(
        *(is_password_breached(password, general_settings, client) for password in to_screen)
    )
    breached_passwords: Final = frozenset(password for password, breached in zip(to_screen, breached_flags) if breached)
    return MappingProxyType(
        {
            password: breached_password_error() if password in breached_passwords else strength_verdicts[password]
            for password in unique_passwords
        }
    )
