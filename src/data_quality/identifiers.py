"""Identifier formats shared by every place that can create a user row."""

import re

# Course user IDs are positive integers. Anything else (text, signs, spaces,
# leading zeros) can never match a course user, so it must not become a row.
_CANONICAL_USER_ID = re.compile(r"[1-9][0-9]{0,254}")


def is_canonical_user_id(user_id: object) -> bool:
    """Return whether user_id is a positive ASCII integer without leading zeros."""
    return isinstance(user_id, str) and _CANONICAL_USER_ID.fullmatch(user_id) is not None
