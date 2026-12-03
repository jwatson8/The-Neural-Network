"""Tests for the historical age backfill using SQLite and mocked HTTP."""

import json
from datetime import UTC, datetime, timedelta
from io import BytesIO
from email.utils import format_datetime
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from unittest.mock import Mock

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import create_engine

from src.database import backfill_user_ages as backfill
from src.database.interactions import users
from src.database.models import User

CUTOFF = datetime(2020, 1, 1, tzinfo=UTC)
URL_TEMPLATE = "https://users.example/bulk?ids={user_ids}"
APPLY = {"apply": True, "confirm_api_contract": True, "url_template": URL_TEMPLATE}


@pytest.fixture
def database(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool)
    User.__table__.create(engine)
    monkeypatch.setattr("src.database.database.get_engine", lambda: engine)
    yield engine
    engine.dispose()


def seed(*user_ids):
    users.create_missing_many({"user_id": user_id, "first_seen": CUTOFF} for user_id in user_ids)


def mock_response(monkeypatch, records):
    request = Mock(return_value=BytesIO(json.dumps({"users": records}).encode()))
    monkeypatch.setattr(backfill, "urlopen", request)
    return request


def test_missing_age_selection_uses_string_keyset_and_cutoff(database):
    seed("2", "10", "001", "1")
    users.create(user_id="0", age=0, first_seen=CUTOFF)
    users.create(user_id="3", first_seen=CUTOFF + timedelta(seconds=1))

    first = users.list_missing_age_ids(cutoff=CUTOFF, limit=2)
    assert first == ["001", "1"]
    users.fill_missing_ages(dict.fromkeys(first, 25))
    second = users.list_missing_age_ids(cutoff=CUTOFF, after=first[-1], limit=2)
    assert second == ["10", "2"]
    assert users.list_missing_age_ids(cutoff=CUTOFF, after=second[-1]) == []


def test_batch_update_preserves_existing_ages_and_other_columns(database):
    users.create(user_id="a", occupation="tester", first_seen=CUTOFF)
    seed("b", "c")
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["a", "b", "c"]

    # Another writer populates an age after the candidate query.
    users.update("b", age=45)
    assert users.fill_missing_ages({"a": 0, "b": 20, "c": 30, "absent": 33}) == 2
    assert users.get("a").age == 0
    assert users.get("a").occupation == "tester"
    assert users.get("b").age == 45
    assert users.get("c").age == 30
    assert users.get("absent") is None
    assert users.fill_missing_ages({"a": 50, "b": 50, "c": 50}) == 0


def test_update_rejects_invalid_batch_before_any_write(database):
    seed("a", "b")
    with pytest.raises(ValueError):
        users.fill_missing_ages({"a": 25, "b": True})
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["a", "b"]
    with pytest.raises(ValueError):
        users.fill_missing_ages({str(i): 25 for i in range(201)})


def test_bulk_request_url_auth_timeout_and_response_order(monkeypatch):
    ids = [" 001 ", "a/b,c?%"] + [str(i) for i in range(198)]
    request = mock_response(monkeypatch, [
        {"user_id": user_id, "age": age}
        for age, user_id in enumerate(reversed(ids))
    ])

    result = backfill.fetch_bulk_ages(ids, url_template=URL_TEMPLATE, bearer_token="test-token")
    request.assert_called_once()
    http_request, = request.call_args.args
    assert http_request.full_url.startswith(
        "https://users.example/bulk?ids=%20001%20,a%2Fb%2Cc%3F%25,0,1,"
    )
    assert len(http_request.full_url.split("ids=", 1)[1].split(",")) == 200
    assert http_request.get_method() == "GET"
    assert http_request.get_header("Authorization") == "Bearer test-token"
    assert http_request.get_header("Accept") == "application/json"
    assert request.call_args.kwargs == {"timeout": 3.0}
    assert result.ages == {user_id: age for age, user_id in enumerate(reversed(ids))}
    assert result.missing_users == result.missing_or_invalid_ages == 0
    with pytest.raises(ValueError):
        backfill.fetch_bulk_ages([*ids, "extra"], url_template=URL_TEMPLATE)
    with pytest.raises(ValueError):
        backfill.fetch_bulk_ages(["0", "0"], url_template=URL_TEMPLATE)
    request.assert_called_once()


def test_bulk_partial_response_and_invalid_ages(monkeypatch):
    ids = ["001", "absent", "missing_age", "null", "bool", "invalid", "negative", "huge"]
    request = mock_response(monkeypatch, [
        {"user_id": "001", "age": "25"},
        {"user_id": "missing_age"},
        {"user_id": "null", "age": None},
        {"user_id": "bool", "age": True},
        {"user_id": "invalid", "age": 2.5},
        {"user_id": "negative", "age": -1},
        {"user_id": "huge", "age": 2**31},
    ])
    result = backfill.fetch_bulk_ages(ids, url_template="https://users.example/{user_id}", timeout=1)
    assert result == backfill.BulkAges({"001": 25}, 6, 1, invalid_ages=4)
    assert request.call_args.kwargs == {"timeout": 1}
    assert request.call_args.args[0].get_header("Authorization") is None


@pytest.mark.parametrize("records", [
    [{"age": 25}],
    [{"user_id": "a", "age": 25}, {"user_id": "a", "age": 26}],
    [{"user_id": "other", "age": 25}],
    [{"user_id": " a ", "age": 25}],
    [{"user_id": 1, "age": 25}],
    [None],
])
def test_bulk_rejects_missing_duplicate_and_mismatched_response_ids(monkeypatch, records):
    mock_response(monkeypatch, records)
    with pytest.raises(backfill.BulkResponseError):
        backfill.fetch_bulk_ages(["a", "1"], url_template=URL_TEMPLATE)


@pytest.mark.parametrize("body", [b"", b"{}", b"[]", b'{"users": {}}',
                                  b'{"users": [{"user_id":"a","age":1,"age":2}]}'])
def test_bulk_rejects_invalid_payloads(monkeypatch, body):
    monkeypatch.setattr(backfill, "urlopen", Mock(return_value=BytesIO(body)))
    with pytest.raises(backfill.BulkResponseError):
        backfill.fetch_bulk_ages(["a"], url_template=URL_TEMPLATE)


def test_dry_run_and_default_preview_do_not_call_api_or_write(database, monkeypatch):
    seed("a", "b", "c", "d")
    request = Mock()
    update = Mock()
    monkeypatch.setattr(backfill, "urlopen", request)
    monkeypatch.setattr(users, "fill_missing_ages", update)
    assert backfill.run_backfill(batch_size=2).candidates_scanned == 2
    assert backfill.run_backfill(batch_size=2, limit=3).candidates_scanned == 3
    request.assert_not_called()
    update.assert_not_called()
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["a", "b", "c", "d"]


def test_apply_candidate_limit_and_report_counts(database, monkeypatch):
    seed("a", "b", "c", "d", "e")

    def lookup(page, **kwargs):
        if page == ["a", "b"]:
            # Simulate a serving write while HTTP is in progress.
            users.update("a", age=50)
            return backfill.BulkAges({"a": 20}, 1, 0)
        assert page == ["c"]
        return backfill.BulkAges({}, 0, 1)

    fetch = Mock(side_effect=lookup)
    monkeypatch.setattr(backfill, "fetch_bulk_ages", fetch)
    stats = backfill.run_backfill(batch_size=2, limit=3, **APPLY)
    assert stats.candidates_scanned == stats.candidates_processed == 3
    assert stats.api_requests == 2
    assert stats.api_retry_attempts == stats.rows_updated == stats.failed_batches == 0
    assert stats.ages_retrieved == stats.missing_or_invalid_ages == stats.missing_users == 1
    assert stats.updates_skipped == 1
    assert fetch.call_count == 2
    assert users.get("a").age == 50
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["b", "c", "d", "e"]


@pytest.mark.parametrize("status", [401, 403, 429, 503, None])
def test_api_failure_stops_scan_without_disclosing_error(database, monkeypatch, caplog, status):
    seed("a", "b")
    error = (HTTPError("https://users.example/private-id", status, "private-body", {}, None)
             if status else TimeoutError("private-body"))
    request = Mock(side_effect=error)
    monkeypatch.setattr(backfill, "urlopen", request)
    with caplog.at_level("INFO"), pytest.raises(type(error)):
        backfill.run_backfill(batch_size=1, api_retries=0, **APPLY)
    request.assert_called_once()
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["a", "b"]
    assert '"failed_batches": 1' in caplog.text
    assert "private-" not in caplog.text


def test_systemic_response_error_stops_without_partial_update(database, monkeypatch):
    seed("a", "b", "c")
    request = mock_response(monkeypatch, [
        {"user_id": "a", "age": 25}, {"user_id": "other", "age": 30},
    ])
    with pytest.raises(backfill.BulkResponseError):
        backfill.run_backfill(batch_size=2, **APPLY)
    request.assert_called_once()
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["a", "b", "c"]


def test_write_failure_stops_after_committed_page_and_rerun_is_safe(database, monkeypatch):
    seed("a", "b", "c")
    fetch = Mock(side_effect=lambda page, **kwargs: backfill.BulkAges({page[0]: 25}, 0, 0))
    monkeypatch.setattr(backfill, "fetch_bulk_ages", fetch)
    fill = users.fill_missing_ages

    def write(ages):
        if "a" in ages:
            return fill(ages)
        raise RuntimeError("write failure")

    with monkeypatch.context() as failing:
        failing.setattr(users, "fill_missing_ages", write)
        with pytest.raises(RuntimeError, match="write failure"):
            backfill.run_backfill(batch_size=1, **APPLY)

    assert users.get("a").age == 25
    assert [call.args[0] for call in fetch.call_args_list] == [["a"], ["b"]]
    fetch.reset_mock()
    assert backfill.run_backfill(batch_size=1, **APPLY).rows_updated == 2
    assert [call.args[0] for call in fetch.call_args_list] == [["b"], ["c"]]
    assert users.get("a").age == 25


def test_cli_requires_contract_confirmation_before_access(monkeypatch):
    read = Mock()
    monkeypatch.setattr(users, "list_missing_age_ids", read)
    monkeypatch.setenv("USER_LOOKUP_URL_TEMPLATE", URL_TEMPLATE)
    monkeypatch.setattr("sys.argv", ["backfill_user_ages", "--apply"])
    with pytest.raises(SystemExit) as error:
        backfill.main()
    assert error.value.code == 2
    read.assert_not_called()


@pytest.fixture
def clock(monkeypatch):
    current = 10.0

    def sleep(seconds):
        nonlocal current
        current += seconds

    clock = SimpleNamespace(monotonic=lambda: current, sleep=Mock(side_effect=sleep))
    monkeypatch.setattr(backfill, "time", clock)
    monkeypatch.setattr(backfill, "uniform", lambda low, high: high)
    return clock


@pytest.mark.parametrize("failure", [
    TimeoutError(), URLError(ConnectionResetError()),
    HTTPError("https://users.example", 502, "bad gateway", {}, None),
])
def test_transient_failure_retries_same_page(database, monkeypatch, clock, failure):
    seed("a", "b")
    response = Mock(side_effect=[
        failure, BytesIO(b'{"users":[{"user_id":"a","age":21}]}'),
    ])
    monkeypatch.setattr(backfill, "urlopen", response)
    stats = backfill.run_backfill(batch_size=1, limit=1, **APPLY)
    assert response.call_count == 2
    assert response.call_args_list[0].args[0].full_url == response.call_args_list[1].args[0].full_url
    assert stats.api_requests == 2
    assert stats.api_retry_attempts == stats.candidates_processed == stats.rows_updated == 1
    clock.sleep.assert_called_once_with(1.0)
    assert users.get("b").age is None


def test_retry_exhaustion_fails_batch_and_reports_attempts(database, monkeypatch, clock, caplog):
    seed("a", "b")
    request = Mock(side_effect=TimeoutError("private-id"))
    monkeypatch.setattr(backfill, "urlopen", request)
    with caplog.at_level("INFO"), pytest.raises(TimeoutError):
        backfill.run_backfill(batch_size=1, **APPLY)
    assert request.call_count == 3
    assert [call.args[0] for call in clock.sleep.call_args_list] == [1.0, 2.0]
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["a", "b"]
    assert '"api_requests": 3' in caplog.text
    assert '"api_retry_attempts": 2' in caplog.text
    assert '"failed_batches": 1' in caplog.text
    assert '"candidates_processed": 0' in caplog.text
    assert "private-id" not in caplog.text


@pytest.mark.parametrize(("header", "expected"), [("7", 7), ("300", 30), ("invalid", 1)])
def test_rate_limit_retry_after_is_bounded(database, monkeypatch, clock, header, expected):
    seed("a")
    error = HTTPError("https://users.example", 429, "slow down", {"Retry-After": header}, None)
    request = Mock(side_effect=[error, BytesIO(b'{"users":[]}')])
    monkeypatch.setattr(backfill, "urlopen", request)
    stats = backfill.run_backfill(**APPLY)
    clock.sleep.assert_called_once_with(expected)
    assert stats.api_requests == 2 and stats.missing_users == 1


def test_retry_after_accepts_http_date():
    value = format_datetime(datetime.now(UTC) + timedelta(minutes=1), usegmt=True)
    error = HTTPError("https://users.example", 503, "busy", {"Retry-After": value}, None)
    assert backfill._retry_after(error) == 30.0


@pytest.mark.parametrize("status", [301, 400, 401, 403, 404, 501])
def test_permanent_http_errors_are_not_retried(database, monkeypatch, clock, status):
    seed("a")
    request = Mock(side_effect=HTTPError("https://users.example", status, "error", {}, None))
    monkeypatch.setattr(backfill, "urlopen", request)
    with pytest.raises(HTTPError):
        backfill.run_backfill(**APPLY)
    request.assert_called_once()
    clock.sleep.assert_not_called()


def test_retry_and_next_page_share_request_pacing(database, monkeypatch, clock, caplog):
    seed("a", "b")
    starts = []

    def request(*args, **kwargs):
        starts.append(clock.monotonic())
        clock.sleep(0.25)  # Simulated request latency.
        if len(starts) == 1:
            raise TimeoutError()
        return BytesIO(b'{"users":[]}')

    monkeypatch.setattr(backfill, "urlopen", request)
    with caplog.at_level("INFO"):
        stats = backfill.run_backfill(batch_size=1, max_requests_per_second=0.5, **APPLY)
    assert starts == [10.0, 12.0, 14.0]
    assert stats.api_request_seconds == 0.75
    assert stats.api_requests == 3 and stats.api_retry_attempts == 1
    assert '"average_api_latency_seconds": 0.25' in caplog.text
    assert '"users_per_second": 0.47' in caplog.text


def test_verify_api_cli_reports_counts_and_does_not_write(database, monkeypatch, caplog):
    seed("private-id-1", "private-id-2", "private-id-3")
    request = mock_response(monkeypatch, [
        {"user_id": "private-id-1", "age": 9876543, "name": "private-name"},
        {"user_id": "private-id-2", "age": True},
    ])
    monkeypatch.setenv("USER_BULK_LOOKUP_URL_TEMPLATE", URL_TEMPLATE)
    monkeypatch.setenv("USER_API_BEARER_TOKEN", "private-token")
    monkeypatch.setattr("sys.argv", ["backfill_user_ages", "--verify-api", "--limit", "2"])
    write = Mock()
    monkeypatch.setattr(users, "fill_missing_ages", write)
    with caplog.at_level("INFO"):
        assert backfill.main() == 0
    write.assert_not_called()
    request.assert_called_once()
    assert "envelope=users_array matched_records=2" in caplog.text
    assert '"ages_retrieved": 1' in caplog.text
    assert '"invalid_ages": 1' in caplog.text
    assert '"average_api_latency_seconds":' in caplog.text
    assert "private-" not in caplog.text and "9876543" not in caplog.text


def test_verify_api_malformed_response_diagnostics_are_sanitized(database, monkeypatch, caplog):
    seed("private-id")
    request = mock_response(monkeypatch, [{"user_id": "private-unexpected", "age": 8134672}])
    monkeypatch.setenv("USER_BULK_LOOKUP_URL_TEMPLATE", URL_TEMPLATE)
    monkeypatch.setattr("sys.argv", ["backfill_user_ages", "--verify-api"])
    write = Mock()
    monkeypatch.setattr(users, "fill_missing_ages", write)
    with caplog.at_level("INFO"):
        assert backfill.main() == 1
    request.assert_called_once()
    write.assert_not_called()
    assert "response identity was not requested" in caplog.text
    assert "private-" not in caplog.text and "8134672" not in caplog.text


def test_verify_api_enforces_candidate_cap(database, monkeypatch):
    seed(*(f"user-{n:02d}" for n in range(21)))
    request = mock_response(monkeypatch, [])
    stats = backfill.run_backfill(verify_api=True, url_template=URL_TEMPLATE)
    assert stats.candidates_processed == 20
    request.assert_called_once()
    with pytest.raises(ValueError, match="cannot exceed 20"):
        backfill.run_backfill(verify_api=True, limit=21, url_template=URL_TEMPLATE)
    request.assert_called_once()


def test_age_validation_rejects_float_and_preserves_exact_identity(monkeypatch):
    mock_response(monkeypatch, [
        {"user_id": " ", "age": "001"},
        {"user_id": "b", "age": 20.0},
        {"user_id": "c", "age": "20.0"},
    ])
    result = backfill.fetch_bulk_ages([" ", "b", "c"], url_template=URL_TEMPLATE)
    assert result.ages == {" ": 1}
    assert result.invalid_ages == 2
