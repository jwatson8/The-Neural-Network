"""Request-time user age resolution from our database, then the course User API."""

import json
import logging
import os
import socket
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from pydantic import ValidationError

from src.database.interactions import users
from src.database.schemas import UserUpdate

LOGGER = logging.getLogger(__name__)

MAX_CHUNK = 4096
MAX_BODY = 64 * 1024
USER_FIELDS = ('age', 'occupation', 'gender', 'self_description_likes', 'self_description_dislikes')


class UserNotFoundError(LookupError):
    """The User API has no record for the requested user."""


class LookupNotConfiguredError(RuntimeError):
    """USER_LOOKUP_URL_TEMPLATE is not set for the API service."""


@dataclass(frozen=True)
class AgeResolution:
    age: int | None
    source: str  # db | api | api_no_age | not_found | timeout | error | unconfigured
    lookup_ms: float


def fetch_user(user_id: str, timeout: float) -> Mapping:
    """Return one user's record from the course User API."""
    template = os.getenv('USER_LOOKUP_URL_TEMPLATE')
    if not template:
        raise LookupNotConfiguredError
    headers = {'Accept': 'application/json'}
    bearer_token = os.getenv('USER_API_BEARER_TOKEN')
    if bearer_token:
        headers['Authorization'] = 'Bearer ' + bearer_token
    request = Request(template.format(user_id=quote(user_id, safe='')), headers=headers)
    # urlopen's timeout bounds each socket operation, not the whole call, so a
    # slowly streamed body is also cut off at an overall deadline.
    deadline = time.monotonic() + timeout
    try:
        with urlopen(request, timeout=timeout) as response:
            body = bytearray()
            while chunk := response.read1(MAX_CHUNK):
                body += chunk
                if len(body) > MAX_BODY:
                    raise ValueError('User API response is too large')
                if time.monotonic() > deadline:
                    raise TimeoutError('User API response exceeded its deadline')
            payload = json.loads(body)
    except HTTPError as error:
        if error.code == 404:
            raise UserNotFoundError from None
        if error.code == 400:
            try:
                if json.loads(error.read(4096)) == {'message': 'user not found'}:
                    raise UserNotFoundError from None
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass
        raise
    except json.JSONDecodeError as error:
        if not error.doc.strip():
            raise UserNotFoundError from None
        raise
    if isinstance(payload, dict) and isinstance(payload.get('user'), dict):
        payload = payload['user']
    if not isinstance(payload, dict) or not payload:
        raise UserNotFoundError
    return payload


def _is_timeout(error: BaseException) -> bool:
    if isinstance(error, (TimeoutError, socket.timeout)):
        return True
    return isinstance(error, URLError) and isinstance(error.reason, (TimeoutError, socket.timeout))


def _parse_age(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, int) and 0 <= value <= 150:
        return value
    return None


def _user_changes(record: Mapping, age: int | None) -> dict:
    changes = {}
    if age is not None:
        changes['age'] = age
    for field in USER_FIELDS[1:]:
        value = record.get(field)
        if isinstance(value, str):
            changes[field] = value
    return changes


def resolve_age(
    user_id: str,
    *,
    known_absent: bool = False,
    lookup: Callable[[str], Mapping] | None = None,
    timeout: float = 0.1,
    ensure_user: Callable[[], object] | None = None,
) -> AgeResolution:
    """Return the user's age, looking it up and saving it when our DB has none.

    ``known_absent`` skips the DB read (the caller already knows there is no age).
    ``ensure_user`` creates a missing row: it runs for every outcome except a
    definite "not found", before details are saved, so unknown IDs leave no row
    while a slow or failing API never costs a real user their row.
    Any lookup failure returns ``age=None``; callers serve that as under 13.
    """
    started = time.perf_counter()

    def finish(age, source):
        return AgeResolution(age, source, (time.perf_counter() - started) * 1000)

    if not known_absent:
        user = users.get(user_id)
        if user is not None and user.age is not None:
            return finish(user.age, 'db')
    try:
        record = (lookup or (lambda uid: fetch_user(uid, timeout)))(user_id)
    except UserNotFoundError:
        return finish(None, 'not_found')
    except LookupNotConfiguredError:
        if ensure_user is not None:
            ensure_user()
        return finish(None, 'unconfigured')
    except Exception as error:
        if ensure_user is not None:
            ensure_user()
        if _is_timeout(error):
            return finish(None, 'timeout')
        LOGGER.warning('user_age_lookup_failed user_id=%s error_type=%s', user_id, type(error).__name__)
        return finish(None, 'error')
    if ensure_user is not None:
        ensure_user()
    age = _parse_age(record.get('age'))
    changes = _user_changes(record, age)
    try:
        UserUpdate(**changes)
    except ValidationError:
        # Keep the age even if a descriptive field is out of bounds.
        LOGGER.warning('user_details_invalid user_id=%s', user_id)
        changes = {'age': age} if age is not None else {}
    if changes:
        try:
            users.update(user_id, **changes)
        except Exception as error:
            LOGGER.warning('user_details_save_failed user_id=%s error_type=%s', user_id, type(error).__name__)
    return finish(age, 'api' if age is not None else 'api_no_age')
