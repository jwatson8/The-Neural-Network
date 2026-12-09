"""Fill historical user records (age and descriptive fields) from the course bulk User API.

Contract verified against the course API on 2026-12-02: GET /user/1,2,3 returns
a JSON array of user objects with integer user_id and age fields, plus
occupation, gender, self_description_likes and self_description_dislikes. If any
requested ID is unknown, the whole request fails with HTTP 400
{"message": "user not found"}. The API knew IDs 1..992619 with no gaps.

Before lookups, the job finds the API's largest ID by binary search over
single-ID requests (about 31, paced like any other request), unless
--max-user-id overrides it. The search assumes API IDs run 1..N without gaps.
Only canonical numeric IDs (no sign, no leading zero) up to that maximum are
looked up; other users table IDs are junk stubs and are skipped without a
request. A page that fails with "user not found" is split in halves until the
unknown IDs are isolated and counted as missing users. Candidates are users with
no age or with none of the descriptive fields, i.e. never stored from the API.
Each column is written only while it is NULL; absent, null and invalid values
leave it NULL. Verification samples at most 20 candidates and
never writes. By default, requests are sequential and unpaced, with two retries
on transient failures. Retry waits are capped at 30 seconds, including
Retry-After.
"""

import argparse
import errno
import json
import logging
import os
import re
import socket
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field as dataclass_field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead, RemoteDisconnected
from math import isfinite
from random import uniform
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from src.database.interactions import users

logger = logging.getLogger(__name__)
DEFAULT_API_TIMEOUT = 3.0
DEFAULT_API_RETRIES = 2
MAX_API_RETRIES = 5
MAX_RETRY_DELAY = 30.0
MAX_VERIFY_CANDIDATES = 20
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
PROBE_CEILING = 2**31 - 1
CANONICAL_USER_ID = re.compile(r"[1-9][0-9]*")
NOT_FOUND_BODY = {"message": "user not found"}
TRANSIENT_HTTP_STATUSES = {429, 500, 502, 503, 504}
TRANSIENT_ERRNOS = {
    errno.EAGAIN, errno.ECONNABORTED, errno.ECONNREFUSED, errno.ECONNRESET,
    errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EPIPE, errno.ETIMEDOUT,
}


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Keep each paced attempt to one request and keep the token at its configured URL.
        return None


urlopen = build_opener(_RejectRedirects()).open


class BulkResponseError(ValueError):
    """The response could not be safely matched to the requested users."""


class BatchUserNotFoundError(LookupError):
    """The API rejected the whole request because a requested ID is unknown."""


@dataclass
class BulkAges:
    ages: dict[str, int]
    missing_or_invalid_ages: int
    missing_users: int
    invalid_ages: int = 0
    details: dict[str, dict[str, str]] = dataclass_field(default_factory=dict)
    invalid_details: int = 0


@dataclass
class BackfillStats:
    candidates_scanned: int = 0
    candidates_processed: int = 0
    api_requests: int = 0
    api_retry_attempts: int = 0
    api_request_seconds: float = 0.0
    ages_retrieved: int = 0
    details_retrieved: dict[str, int] = dataclass_field(
        default_factory=lambda: dict.fromkeys(users.DETAIL_FIELDS, 0)
    )
    invalid_details: int = 0
    rows_updated: int = 0
    missing_or_invalid_ages: int = 0
    invalid_ages: int = 0
    missing_users: int = 0
    updates_skipped: int = 0
    failed_batches: int = 0
    ids_skipped_noncanonical: int = 0
    ids_skipped_out_of_range: int = 0
    batches_split: int = 0
    max_user_id: int | None = None
    max_user_id_probed: bool = False


def _template_slot(template: str) -> str:
    slots = [slot for slot in ("{user_ids}", "{user_id}") if slot in template]
    if len(slots) != 1 or template.count(slots[0]) != 1:
        raise ValueError("lookup URL must contain exactly one user_ids or user_id slot")
    slot = slots[0]
    url = urlsplit(template)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError("lookup URL must be an absolute HTTP(S) URL")
    if slot not in url.path and slot not in url.query:
        raise ValueError("lookup URL slot must be in the path or query")
    if url.username is not None or url.password is not None or url.fragment:
        raise ValueError("lookup URL cannot contain credentials or a fragment")
    return slot


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise BulkResponseError("duplicate JSON field")
    return result


def _parse_age(value: object) -> int | None:
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        digits = value.lstrip("0") or "0"
        if len(digits) <= 10:
            value = int(digits)
    if type(value) is int and 0 <= value <= users.MAX_STORED_AGE:
        return value
    return None


def _map_bulk_response(payload: object, requested: set[str]) -> BulkAges:
    if isinstance(payload, dict) and len(requested) == 1:
        # A single-ID request may return one object, possibly wrapped as
        # {"user": {...}}, as the serving lookup in src/service/user_lookup.py expects.
        if payload.keys() == {"user"} and isinstance(payload["user"], dict):
            payload = payload["user"]
        payload = [payload]
    if not isinstance(payload, list):
        raise BulkResponseError("expected a JSON array of users")
    records = payload
    if len(records) > len(requested):
        raise BulkResponseError("users array contains more records than requested")

    ages = {}
    details = {}
    seen = set()
    invalid = 0
    invalid_details = 0
    for record in records:
        if not isinstance(record, dict):
            raise BulkResponseError("invalid user record")
        raw_id = record.get("user_id")
        if type(raw_id) is not int:
            raise BulkResponseError("response identity is missing or is not an integer")
        user_id = str(raw_id)
        if user_id not in requested:
            raise BulkResponseError("response identity was not requested")
        if user_id in seen:
            raise BulkResponseError("response identity is duplicated")
        seen.add(user_id)
        raw_age = record.get("age")
        age = _parse_age(raw_age)
        if age is not None:
            ages[user_id] = age
        elif raw_age is not None:
            invalid += 1
        record_details, bad = users.clean_details(record)
        if record_details:
            details[user_id] = record_details
        invalid_details += bad

    return BulkAges(ages, len(seen) - len(ages), len(requested) - len(seen), invalid,
                    details, invalid_details)


def fetch_bulk_ages(
    user_ids: Sequence[str], *, url_template: str, bearer_token: str | None = None,
    timeout: float = DEFAULT_API_TIMEOUT,
) -> BulkAges:
    """Fetch ages and descriptive fields using the isolated bulk request and response contract."""
    if isinstance(user_ids, str) or not 1 <= len(user_ids) <= users.MAX_AGE_BATCH_SIZE:
        raise ValueError("bulk lookup requires between 1 and 200 IDs")
    if any(not isinstance(user_id, str) or not CANONICAL_USER_ID.fullmatch(user_id)
           for user_id in user_ids):
        raise ValueError("bulk lookup requires canonical numeric string IDs")
    requested = set(user_ids)
    if len(requested) != len(user_ids):
        raise ValueError("bulk lookup requires distinct IDs")
    if not isfinite(timeout) or timeout <= 0:
        raise ValueError("API timeout must be positive and finite")

    slot = _template_slot(url_template)
    encoded_ids = ",".join(quote(user_id, safe="") for user_id in user_ids)
    headers = {"Accept": "application/json"}
    if bearer_token:
        headers["Authorization"] = "Bearer " + bearer_token
    request = Request(url_template.replace(slot, encoded_ids), headers=headers)
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        try:
            if error.code == 400 and json.loads(error.read(4096)) == NOT_FOUND_BODY:
                raise BatchUserNotFoundError from None
        except (ValueError, OSError):
            pass
        finally:
            error.close()
        raise
    if len(body) > MAX_RESPONSE_BYTES:
        raise BulkResponseError("bulk response exceeds the size limit")
    try:
        payload = json.loads(body, object_pairs_hook=_unique_json_object)
    except BulkResponseError:
        raise
    except (ValueError, RecursionError) as error:
        raise BulkResponseError("invalid bulk JSON") from error
    return _map_bulk_response(payload, requested)


def _is_transient(error: Exception) -> bool:
    if isinstance(error, HTTPError):
        return error.code in TRANSIENT_HTTP_STATUSES
    reason = error.reason if isinstance(error, URLError) else error
    if isinstance(reason, (TimeoutError, ConnectionError, RemoteDisconnected, IncompleteRead)):
        return True
    if isinstance(reason, socket.gaierror):
        return reason.errno == socket.EAI_AGAIN
    return isinstance(reason, OSError) and reason.errno in TRANSIENT_ERRNOS


def _retry_after(error: Exception) -> float:
    if not isinstance(error, HTTPError) or error.headers is None:
        return 0.0
    value = error.headers.get("Retry-After", "").strip()
    if value.isascii() and value.isdecimal():
        digits = value.lstrip("0") or "0"
        return min(float(digits), MAX_RETRY_DELAY) if len(digits) <= 2 else MAX_RETRY_DELAY
    if value:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.utcoffset() is not None:
                return max(0.0, min(MAX_RETRY_DELAY, (retry_at - datetime.now(UTC)).total_seconds()))
        except (ValueError, OverflowError):
            pass
    return 0.0


class _BulkLookup:
    def __init__(self, url_template, bearer_token, timeout, retries, max_rate):
        self.url_template = url_template
        self.bearer_token = bearer_token
        self.timeout = timeout
        self.retries = retries
        self.interval = 1 / max_rate if max_rate is not None else 0.0
        self.last_start = None

    def fetch(self, page: list[str], stats: BackfillStats) -> BulkAges:
        for attempt in range(self.retries + 1):
            if self.last_start is not None:
                wait = self.last_start + self.interval - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
            self.last_start = time.monotonic()
            stats.api_requests += 1
            stats.api_retry_attempts += int(attempt > 0)
            try:
                return fetch_bulk_ages(page, url_template=self.url_template,
                                       bearer_token=self.bearer_token, timeout=self.timeout)
            except Exception as error:
                if attempt == self.retries or not _is_transient(error):
                    raise
                ceiling = min(MAX_RETRY_DELAY, 2.0 ** attempt)
                delay = max(uniform(ceiling / 2, ceiling), _retry_after(error))
            finally:
                stats.api_request_seconds += time.monotonic() - self.last_start
            time.sleep(delay)

    def exists(self, user_id: int, stats: BackfillStats) -> bool:
        try:
            self.fetch([str(user_id)], stats)
        except BatchUserNotFoundError:
            return False
        return True

    def probe_max_id(self, stats: BackfillStats) -> int:
        """Binary-search the largest known ID, assuming IDs run 1..N without gaps."""
        if not self.exists(1, stats):
            raise BulkResponseError("max ID probe: the API does not know user 1")
        if self.exists(PROBE_CEILING, stats):
            return PROBE_CEILING
        low, high = 1, PROBE_CEILING  # low is known, high is unknown.
        while high - low > 1:
            middle = (low + high) // 2
            if self.exists(middle, stats):
                low = middle
            else:
                high = middle
        return low

    def fetch_split(self, page: list[str], stats: BackfillStats) -> BulkAges:
        """Fetch a page, halving it on "user not found" to isolate unknown IDs."""
        try:
            return self.fetch(page, stats)
        except BatchUserNotFoundError:
            if len(page) == 1:
                return BulkAges({}, 0, 1)
        stats.batches_split += 1
        middle = len(page) // 2
        left = self.fetch_split(page[:middle], stats)
        right = self.fetch_split(page[middle:], stats)
        return BulkAges(
            {**left.ages, **right.ages},
            left.missing_or_invalid_ages + right.missing_or_invalid_ages,
            left.missing_users + right.missing_users,
            left.invalid_ages + right.invalid_ages,
            {**left.details, **right.details},
            left.invalid_details + right.invalid_details,
        )


def _report(stats: BackfillStats, started: float) -> str:
    elapsed = time.monotonic() - started
    return json.dumps({
        **asdict(stats),
        "missing_ages": stats.missing_or_invalid_ages - stats.invalid_ages,
        "elapsed_seconds": round(elapsed, 3),
        "users_per_second": round(stats.candidates_processed / elapsed, 2) if elapsed else 0,
        "average_api_latency_seconds": (
            round(stats.api_request_seconds / stats.api_requests, 3) if stats.api_requests else 0
        ),
    })


def _validate_request_controls(retries: int, rate: float | None) -> None:
    if type(retries) is not int or not 0 <= retries <= MAX_API_RETRIES:
        raise ValueError("API retries must be between 0 and 5")
    if rate is not None and (not isfinite(rate) or rate <= 0 or not isfinite(1 / rate)):
        raise ValueError("maximum request rate must be positive and finite")


def run_backfill(
    *, batch_size: int = users.MAX_AGE_BATCH_SIZE, limit: int | None = None,
    apply: bool = False, api_timeout: float = DEFAULT_API_TIMEOUT,
    url_template: str | None = None, bearer_token: str | None = None,
    confirm_api_contract: bool = False, verify_api: bool = False,
    api_retries: int = DEFAULT_API_RETRIES, max_requests_per_second: float | None = None,
    max_user_id: int | None = None,
) -> BackfillStats:
    """Scan historical candidates and fill user records when explicitly authorized."""
    if type(batch_size) is not int or not 1 <= batch_size <= users.MAX_AGE_BATCH_SIZE:
        raise ValueError("batch size must be between 1 and 200")
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("limit must be a positive integer")
    if not isfinite(api_timeout) or api_timeout <= 0:
        raise ValueError("API timeout must be positive and finite")
    _validate_request_controls(api_retries, max_requests_per_second)
    if apply and (verify_api or not confirm_api_contract):
        raise ValueError("apply requires contract confirmation and a separate run from verification")
    if max_user_id is not None and (type(max_user_id) is not int or max_user_id < 1):
        raise ValueError("max user ID must be a positive integer")
    lookup = None
    if apply or verify_api:
        if not url_template:
            raise ValueError("API lookup requires a configured URL")
        _template_slot(url_template)
        lookup = _BulkLookup(
            url_template, bearer_token, api_timeout, api_retries, max_requests_per_second
        )
    if verify_api:
        if limit is not None and limit > MAX_VERIFY_CANDIDATES:
            raise ValueError("API verification limit cannot exceed 20 candidates")
        if limit is None:
            limit = MAX_VERIFY_CANDIDATES
    elif not apply and limit is None:
        limit = batch_size

    cutoff = datetime.now(UTC)
    started = time.monotonic()
    after = None
    stats = BackfillStats()
    stage = "candidate_read"
    stats.max_user_id = max_user_id
    try:
        if lookup is not None and max_user_id is None:
            stage = "max_id_probe"
            max_user_id = lookup.probe_max_id(stats)
            stats.max_user_id, stats.max_user_id_probed = max_user_id, True
            logger.info("user_age_max_id_probe max_user_id=%d api_requests=%d",
                        max_user_id, stats.api_requests)
        while limit is None or stats.candidates_scanned < limit:
            stage = "candidate_read"
            size = batch_size if limit is None else min(batch_size, limit - stats.candidates_scanned)
            page = users.list_unfetched_ids(cutoff=cutoff, after=after, limit=size)
            if not page:
                break

            stats.candidates_scanned += len(page)
            eligible = []
            for user_id in page:
                if not CANONICAL_USER_ID.fullmatch(user_id):
                    stats.ids_skipped_noncanonical += 1
                elif max_user_id is not None and int(user_id) > max_user_id:
                    stats.ids_skipped_out_of_range += 1
                else:
                    eligible.append(user_id)
            if lookup is not None and eligible:
                stage = "api_lookup"
                result = lookup.fetch_split(eligible, stats)
                stats.ages_retrieved += len(result.ages)
                for record in result.details.values():
                    for name in record:
                        stats.details_retrieved[name] += 1
                stats.invalid_details += result.invalid_details
                stats.missing_or_invalid_ages += result.missing_or_invalid_ages
                stats.invalid_ages += result.invalid_ages
                stats.missing_users += result.missing_users
                if verify_api:
                    logger.info("user_age_api_sample envelope=array matched_records=%d",
                                len(eligible) - result.missing_users)

                if apply:
                    stage = "database_write"
                    updated = users.fill_missing_details(result.ages, result.details)
                    stats.rows_updated += updated
                    stats.updates_skipped += len(result.ages.keys() | result.details.keys()) - updated

            after = page[-1]
            stats.candidates_processed += len(page)
            logger.info("user_age_backfill_progress %s", _report(stats, started))
    except (Exception, KeyboardInterrupt) as error:
        stats.failed_batches += 1
        status = error.code if isinstance(error, HTTPError) else None
        logger.error("user_age_backfill_failed stage=%s error_type=%s http_status=%s",
                     stage, type(error).__name__, status)
        if isinstance(error, BulkResponseError):
            logger.error("user_age_api_contract_error %s", error)
        raise
    finally:
        logger.info("user_age_backfill_summary apply=%s verify_api=%s %s",
                    apply, verify_api, _report(stats, started))

    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview candidates without API calls.")
    mode.add_argument("--apply", action="store_true",
                      help="Fetch and write missing ages and descriptive fields.")
    mode.add_argument("--verify-api", action="store_true",
                      help="Verify the bulk contract on at most 20 candidates without writes.")
    parser.add_argument("--batch-size", type=int, default=users.MAX_AGE_BATCH_SIZE)
    parser.add_argument("--limit", type=int, help="Maximum number of candidate IDs to examine.")
    parser.add_argument("--api-timeout", type=float, default=DEFAULT_API_TIMEOUT)
    parser.add_argument("--api-retries", type=int, default=DEFAULT_API_RETRIES,
                        help="Transient retries per batch (default 2, maximum 5).")
    parser.add_argument("--max-requests-per-second", type=float,
                        help="Maximum request starts per second, including retries (default unpaced).")
    parser.add_argument("--max-user-id", type=int,
                        help="Override the API's largest ID instead of probing it at startup.")
    parser.add_argument("--confirm-api-contract", action="store_true",
                        help="Confirm the URL and response contract documented by this command.")
    args = parser.parse_args()
    if not 1 <= args.batch_size <= users.MAX_AGE_BATCH_SIZE:
        parser.error("--batch-size must be between 1 and 200")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if not isfinite(args.api_timeout) or args.api_timeout <= 0:
        parser.error("--api-timeout must be positive and finite")
    try:
        _validate_request_controls(args.api_retries, args.max_requests_per_second)
    except ValueError as error:
        parser.error(str(error))
    if args.verify_api and args.limit is not None and args.limit > MAX_VERIFY_CANDIDATES:
        parser.error("--verify-api supports at most 20 candidates")
    # The shared engine can echo SQL with bound user IDs, ages and descriptions.
    if os.getenv("DATABASE_ECHO", "false").lower() == "true":
        parser.error("disable DATABASE_ECHO before running the backfill")

    template = os.getenv("USER_BULK_LOOKUP_URL_TEMPLATE") or os.getenv("USER_LOOKUP_URL_TEMPLATE")
    if args.apply and not args.confirm_api_contract:
        parser.error("--apply requires --confirm-api-contract")
    if args.max_user_id is not None and args.max_user_id < 1:
        parser.error("--max-user-id must be positive")
    if args.apply or args.verify_api:
        if not template:
            parser.error("set USER_BULK_LOOKUP_URL_TEMPLATE or USER_LOOKUP_URL_TEMPLATE")
        try:
            _template_slot(template)
        except ValueError:
            parser.error("invalid lookup URL template")

    logging.basicConfig(level=logging.INFO)
    try:
        run_backfill(batch_size=args.batch_size, limit=args.limit, apply=args.apply,
                     api_timeout=args.api_timeout, url_template=template,
                     bearer_token=os.getenv("USER_API_BEARER_TOKEN"),
                     confirm_api_contract=args.confirm_api_contract, verify_api=args.verify_api,
                     api_retries=args.api_retries,
                     max_requests_per_second=args.max_requests_per_second,
                     max_user_id=args.max_user_id)
    except KeyboardInterrupt:
        return 130
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
