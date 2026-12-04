"""Clear a dashboard user's sign-in lockout by hand (see ``login_lockout``).

    python -m litellm.proxy.auth.unblock_user <user_id_or_email>

Connects with ``DATABASE_URL``, or builds it from ``APP_USER``, ``APP_PASSWORD``, ``APP_DB``,
``DB_HOST`` (default localhost) and ``DB_PORT`` (default 5432) when that is unset.
"""

import asyncio
import json
import os
import sys
from typing import Final
from urllib.parse import quote

from prisma import Prisma

from litellm.proxy.auth.login_lockout import user_metadata, without_lockout

USAGE: Final = "Usage: python -m litellm.proxy.auth.unblock_user <user_id_or_email>"


def database_url_from_app_env() -> str | None:
    user: Final = os.getenv("APP_USER")
    password: Final = os.getenv("APP_PASSWORD")
    database: Final = os.getenv("APP_DB")
    if not user or not password or not database:
        return None
    host: Final = os.getenv("DB_HOST", "localhost")
    port: Final = os.getenv("DB_PORT", "5432")
    return f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}/{database}"


async def unblock_user(db: Prisma, user_identifier: str) -> str:
    """Remove the lockout from the user with this id or email, and say what happened."""
    user: Final = await db.litellm_usertable.find_unique(
        where={"user_id": user_identifier}
    ) or await db.litellm_usertable.find_first(where={"user_email": {"equals": user_identifier, "mode": "insensitive"}})
    if user is None:
        return f"User not found: {user_identifier}"
    cleared: Final = without_lockout(user_metadata(user.metadata))
    if cleared is None:
        return f"User {user.user_id} ({user.user_email}) is not locked."
    await db.litellm_usertable.update(where={"user_id": user.user_id}, data={"metadata": json.dumps(dict(cleared))})
    return f"User {user.user_id} ({user.user_email}) unblocked."


async def _run(user_identifier: str) -> str:
    db: Final = Prisma()
    await db.connect()
    try:
        return await unblock_user(db, user_identifier)
    finally:
        await db.disconnect()


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(USAGE, file=sys.stderr)  # noqa: T201  # command-line tool
        return 2
    if not os.getenv("DATABASE_URL"):
        database_url: Final = database_url_from_app_env()
        if database_url is None:
            print("DATABASE_URL is not set, and neither are APP_USER, APP_PASSWORD and APP_DB.", file=sys.stderr)  # noqa: T201  # command-line tool
            return 1
        os.environ["DATABASE_URL"] = database_url
    print(asyncio.run(_run(argv[1])))  # noqa: T201  # command-line tool
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
