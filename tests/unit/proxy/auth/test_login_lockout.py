"""
Tests for the per-account sign-in lockout in `litellm.proxy.auth.login_lockout`.

The database is a hand-written stand-in for the Prisma user table, so the tests read what the
lockout stores without mocking any litellm code.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from litellm.proxy._types import ProxyErrorTypes, ProxyException
from litellm.proxy.auth.login_lockout import (
    FAILED_ATTEMPTS_KEY,
    LOCKED_UNTIL_KEY,
    LockoutPolicy,
    clear_after_successful_sign_in,
    count_failure,
    lockout_policy,
    record_failed_sign_in,
    refuse_if_locked,
    user_metadata,
    without_lockout,
)

NOW = datetime(2026, 1, 5, 9, 0, 0, tzinfo=timezone.utc)
POLICY = LockoutPolicy(max_attempts=3, lockout=timedelta(minutes=2))


class FakeUserTable:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.updates: list[dict] = []

    async def update(self, where: dict, data: dict) -> None:
        if self.fail:
            raise ConnectionError("database is down")
        self.updates.append({"where": where, "data": data})

    def stored_metadata(self) -> dict:
        return json.loads(self.updates[-1]["data"]["metadata"])


def _prisma(table: FakeUserTable) -> SimpleNamespace:
    return SimpleNamespace(db=SimpleNamespace(litellm_usertable=table))


@pytest.fixture
def lockout_env(monkeypatch):
    monkeypatch.setenv("MAX_LOGIN_ATTEMPTS", "3")
    monkeypatch.setenv("LOGIN_LOCKOUT_MINUTES", "2")


def test_lockout_is_off_until_max_login_attempts_is_set(monkeypatch):
    monkeypatch.delenv("MAX_LOGIN_ATTEMPTS", raising=False)
    assert lockout_policy() is None


@pytest.mark.parametrize("configured", ["", "0", "-3", "five", "2.5"])
def test_a_max_login_attempts_that_is_not_a_positive_integer_leaves_lockout_off(monkeypatch, configured):
    monkeypatch.setenv("MAX_LOGIN_ATTEMPTS", configured)
    assert lockout_policy() is None


def test_policy_reads_both_settings(lockout_env):
    assert lockout_policy() == POLICY


@pytest.mark.parametrize("configured", [None, "0", "soon"])
def test_lockout_lasts_fifteen_minutes_when_the_duration_is_unset_or_unusable(monkeypatch, configured):
    monkeypatch.setenv("MAX_LOGIN_ATTEMPTS", "5")
    if configured is None:
        monkeypatch.delenv("LOGIN_LOCKOUT_MINUTES", raising=False)
    else:
        monkeypatch.setenv("LOGIN_LOCKOUT_MINUTES", configured)
    assert lockout_policy() == LockoutPolicy(max_attempts=5, lockout=timedelta(minutes=15))


@pytest.mark.parametrize(
    "raw, expected",
    [
        ({"team": "a"}, {"team": "a"}),
        ('{"team": "a"}', {"team": "a"}),
        (None, {}),
        ("not json", {}),
        ('["a", "list"]', {}),
        (42, {}),
    ],
)
def test_user_metadata_reads_a_decoded_column_or_json_text_and_nothing_else(raw, expected):
    assert dict(user_metadata(raw)) == expected


def test_a_wrong_password_below_the_limit_is_counted_and_reports_what_is_left():
    failed = count_failure({"team": "a", FAILED_ATTEMPTS_KEY: 1}, POLICY, NOW)

    assert dict(failed.metadata) == {"team": "a", FAILED_ATTEMPTS_KEY: 2}
    assert failed.notice == "Remaining attempts: 1"


def test_the_wrong_password_that_reaches_the_limit_locks_the_account_and_restarts_the_count():
    failed = count_failure({"team": "a", FAILED_ATTEMPTS_KEY: 2}, POLICY, NOW)

    assert dict(failed.metadata) == {
        "team": "a",
        FAILED_ATTEMPTS_KEY: 0,
        LOCKED_UNTIL_KEY: (NOW + POLICY.lockout).isoformat(),
    }
    assert failed.notice == "Account locked for 2 minutes."


def test_a_limit_of_one_locks_on_the_first_wrong_password():
    failed = count_failure({}, LockoutPolicy(max_attempts=1, lockout=timedelta(minutes=15)), NOW)

    assert failed.metadata[LOCKED_UNTIL_KEY] == (NOW + timedelta(minutes=15)).isoformat()


@pytest.mark.parametrize(
    "seconds_left, minutes_reported",
    [(120, 2), (61, 2), (60, 1), (1, 1)],
)
def test_a_locked_account_is_refused_with_the_time_left_rounded_up(seconds_left, minutes_reported):
    metadata = {LOCKED_UNTIL_KEY: (NOW + timedelta(seconds=seconds_left)).isoformat()}

    with pytest.raises(ProxyException) as exc_info:
        refuse_if_locked(metadata, NOW)

    assert exc_info.value.code == "403"
    assert exc_info.value.param == "account_locked"
    assert exc_info.value.type == ProxyErrorTypes.auth_error
    assert f"Try again in {minutes_reported} minutes" in exc_info.value.message


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {LOCKED_UNTIL_KEY: None},
        {LOCKED_UNTIL_KEY: NOW.isoformat()},
        {LOCKED_UNTIL_KEY: (NOW - timedelta(seconds=1)).isoformat()},
        {LOCKED_UNTIL_KEY: "not a timestamp"},
        {LOCKED_UNTIL_KEY: 1767603600},
    ],
)
def test_an_account_with_no_lock_an_expired_lock_or_an_unreadable_one_may_sign_in(metadata):
    refuse_if_locked(metadata, NOW)


def test_a_lock_stored_without_a_timezone_is_read_as_utc():
    naive_lock = (NOW + timedelta(minutes=1)).replace(tzinfo=None).isoformat()

    with pytest.raises(ProxyException):
        refuse_if_locked({LOCKED_UNTIL_KEY: naive_lock}, NOW)


def test_without_lockout_removes_only_the_lockout_keys():
    cleared = without_lockout({"team": "a", FAILED_ATTEMPTS_KEY: 2, LOCKED_UNTIL_KEY: NOW.isoformat()})

    assert cleared is not None
    assert dict(cleared) == {"team": "a"}


@pytest.mark.parametrize("metadata", [{}, {"team": "a"}, {FAILED_ATTEMPTS_KEY: 0, LOCKED_UNTIL_KEY: None}])
def test_without_lockout_reports_nothing_to_clear(metadata):
    assert without_lockout(metadata) is None


async def test_a_failed_sign_in_is_saved_on_the_user_row_and_keeps_the_rest_of_the_metadata(lockout_env):
    table = FakeUserTable()

    notice = await record_failed_sign_in(_prisma(table), "user-1", {"team": "a"}, NOW)

    assert notice == "Remaining attempts: 2"
    assert table.updates[-1]["where"] == {"user_id": "user-1"}
    assert table.stored_metadata() == {"team": "a", FAILED_ATTEMPTS_KEY: 1}


async def test_three_failed_sign_ins_in_a_row_lock_the_account(lockout_env):
    table = FakeUserTable()
    metadata: dict = {}
    for _ in range(3):
        notice = await record_failed_sign_in(_prisma(table), "user-1", metadata, NOW)
        metadata = table.stored_metadata()

    assert notice == "Account locked for 2 minutes."
    with pytest.raises(ProxyException):
        refuse_if_locked(metadata, NOW + timedelta(seconds=119))
    refuse_if_locked(metadata, NOW + timedelta(seconds=120))


async def test_failed_sign_ins_are_not_counted_while_lockout_is_off(monkeypatch):
    monkeypatch.delenv("MAX_LOGIN_ATTEMPTS", raising=False)
    table = FakeUserTable()

    notice = await record_failed_sign_in(_prisma(table), "user-1", {FAILED_ATTEMPTS_KEY: 1}, NOW)

    assert notice == ""
    assert table.updates == []


async def test_a_successful_sign_in_clears_the_count_and_the_lock():
    table = FakeUserTable()

    await clear_after_successful_sign_in(
        _prisma(table), "user-1", {"team": "a", FAILED_ATTEMPTS_KEY: 2, LOCKED_UNTIL_KEY: NOW.isoformat()}
    )

    assert table.stored_metadata() == {"team": "a"}


async def test_a_successful_sign_in_with_nothing_to_clear_writes_nothing():
    table = FakeUserTable()

    await clear_after_successful_sign_in(_prisma(table), "user-1", {"team": "a"})

    assert table.updates == []


async def test_a_database_failure_while_saving_never_fails_the_sign_in(lockout_env):
    broken = _prisma(FakeUserTable(fail=True))

    assert await record_failed_sign_in(broken, "user-1", {}, NOW) == "Remaining attempts: 2"
    await clear_after_successful_sign_in(broken, "user-1", {FAILED_ATTEMPTS_KEY: 1})
