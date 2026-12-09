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
APPLY = {"apply": True, "confirm_api_contract": True, "url_template": URL_TEMPLATE,
         "max_user_id": 1000}
NOT_FOUND = b'{"message": "user not found"}'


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
    request = Mock(return_value=BytesIO(json.dumps(records).encode()))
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


@pytest.mark.parametrize("body", [
    [{"user_id": 7, "age": 30}], {"user_id": 7, "age": 30}, {"user": {"user_id": 7, "age": 30}},
])
def test_single_id_accepts_list_object_or_wrapped_object(monkeypatch, body):
    mock_response(monkeypatch, body)
    assert backfill.fetch_bulk_ages(["7"], url_template=URL_TEMPLATE).ages == {"7": 30}


def test_object_response_is_rejected_for_several_ids(monkeypatch):
    mock_response(monkeypatch, {"user_id": 7, "age": 30})
    with pytest.raises(backfill.BulkResponseError):
        backfill.fetch_bulk_ages(["7", "8"], url_template=URL_TEMPLATE)


def not_found_error():
    return HTTPError("https://users.example", 400, "Bad Request", {}, BytesIO(NOT_FOUND))


def test_bulk_request_url_auth_timeout_and_response_order(monkeypatch):
    ids = [str(i) for i in range(1, 201)]
    request = mock_response(monkeypatch, [
        {"user_id": int(user_id), "age": age, "occupation": "ignored"}
        for age, user_id in enumerate(reversed(ids))
    ])

    result = backfill.fetch_bulk_ages(ids, url_template=URL_TEMPLATE, bearer_token="test-token")
    request.assert_called_once()
    http_request, = request.call_args.args
    assert http_request.full_url.startswith("https://users.example/bulk?ids=1,2,3,")
    assert len(http_request.full_url.split("ids=", 1)[1].split(",")) == 200
    assert http_request.get_method() == "GET"
    assert http_request.get_header("Authorization") == "Bearer test-token"
    assert http_request.get_header("Accept") == "application/json"
    assert request.call_args.kwargs == {"timeout": 3.0}
    assert result.ages == {user_id: age for age, user_id in enumerate(reversed(ids))}
    assert result.missing_users == result.missing_or_invalid_ages == 0
    for bad in ([*ids, "201"], ["1", "1"], ["001"], ["a"], [" 1"], ["-1"], ["0"]):
        with pytest.raises(ValueError):
            backfill.fetch_bulk_ages(bad, url_template=URL_TEMPLATE)
    request.assert_called_once()


def test_bulk_partial_response_and_invalid_ages(monkeypatch):
    ids = ["1", "2", "3", "4", "5", "6", "7", "8"]
    request = mock_response(monkeypatch, [
        {"user_id": 1, "age": "25"},
        {"user_id": 3},
        {"user_id": 4, "age": None},
        {"user_id": 5, "age": True},
        {"user_id": 6, "age": 2.5},
        {"user_id": 7, "age": -1},
        {"user_id": 8, "age": 2**31},
    ])
    result = backfill.fetch_bulk_ages(ids, url_template="https://users.example/{user_id}", timeout=1)
    assert result == backfill.BulkAges({"1": 25}, 6, 1, invalid_ages=4)
    assert request.call_args.kwargs == {"timeout": 1}
    assert request.call_args.args[0].get_header("Authorization") is None


@pytest.mark.parametrize("records", [
    [{"age": 25}],
    [{"user_id": 1, "age": 25}, {"user_id": 1, "age": 26}],
    [{"user_id": 3, "age": 25}],
    [{"user_id": "1", "age": 25}],
    [{"user_id": True, "age": 25}],
    [{"user_id": 1.0, "age": 25}],
    [None],
])
def test_bulk_rejects_missing_duplicate_and_mismatched_response_ids(monkeypatch, records):
    mock_response(monkeypatch, records)
    with pytest.raises(backfill.BulkResponseError):
        backfill.fetch_bulk_ages(["1", "2"], url_template=URL_TEMPLATE)


@pytest.mark.parametrize("body", [b"", b"{}", b'{"users": []}', b'"x"',
                                  b'[{"user_id":1,"age":1,"age":2}]'])
def test_bulk_rejects_invalid_payloads(monkeypatch, body):
    monkeypatch.setattr(backfill, "urlopen", Mock(return_value=BytesIO(body)))
    with pytest.raises(backfill.BulkResponseError):
        backfill.fetch_bulk_ages(["1"], url_template=URL_TEMPLATE)


def test_not_found_400_is_recognized_and_other_400s_are_not(monkeypatch):
    monkeypatch.setattr(backfill, "urlopen", Mock(side_effect=not_found_error()))
    with pytest.raises(backfill.BatchUserNotFoundError):
        backfill.fetch_bulk_ages(["1"], url_template=URL_TEMPLATE)
    other = HTTPError("https://users.example", 400, "Bad Request", {}, BytesIO(b'{"message":"x"}'))
    monkeypatch.setattr(backfill, "urlopen", Mock(side_effect=other))
    with pytest.raises(HTTPError):
        backfill.fetch_bulk_ages(["1"], url_template=URL_TEMPLATE)


def test_dry_run_and_default_preview_do_not_call_api_or_write(database, monkeypatch):
    seed("1", "2", "3", "4")
    request = Mock()
    update = Mock()
    monkeypatch.setattr(backfill, "urlopen", request)
    monkeypatch.setattr(users, "fill_missing_details", update)
    assert backfill.run_backfill(batch_size=2).candidates_scanned == 2
    assert backfill.run_backfill(batch_size=2, limit=3).candidates_scanned == 3
    request.assert_not_called()
    update.assert_not_called()
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["1", "2", "3", "4"]


def fake_api(monkeypatch, known_max):
    """A User API that knows IDs 1..known_max and rejects any request with others."""
    calls = []

    def request(http_request, timeout):
        ids = http_request.full_url.split("ids=", 1)[1].split(",")
        calls.append(ids)
        if any(int(i) > known_max for i in ids):
            raise not_found_error()
        return BytesIO(json.dumps([{"user_id": int(i), "age": 30} for i in ids]).encode())

    monkeypatch.setattr(backfill, "urlopen", request)
    return calls


@pytest.mark.parametrize("known_max", [1, 2, 992619, 2**31 - 2])
def test_max_id_probe_finds_largest_known_id(database, monkeypatch, caplog, known_max):
    calls = fake_api(monkeypatch, known_max)
    with caplog.at_level("INFO"):
        stats = backfill.run_backfill(**{**APPLY, "max_user_id": None})
    assert stats.max_user_id == known_max and stats.max_user_id_probed
    assert all(len(ids) == 1 for ids in calls)
    assert stats.api_requests == len(calls) <= 33
    assert f"user_age_max_id_probe max_user_id={known_max}" in caplog.text


def test_probed_max_filters_out_of_range_ids(database, monkeypatch):
    seed("5", "999", "1000", "1001", "2147067285")
    calls = fake_api(monkeypatch, 1000)
    stats = backfill.run_backfill(**{**APPLY, "max_user_id": None})
    assert calls[-1] == ["1000", "5", "999"]
    assert stats.ids_skipped_out_of_range == 2 and stats.batches_split == 0
    assert stats.rows_updated == 3
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["1001", "2147067285"]


def test_explicit_max_skips_probe_and_dry_run_never_probes(database, monkeypatch):
    seed("5")
    calls = fake_api(monkeypatch, 1000)
    stats = backfill.run_backfill(**APPLY)
    assert calls == [["5"]] and not stats.max_user_id_probed
    backfill.run_backfill()
    assert calls == [["5"]]


def test_probe_fails_when_api_does_not_know_user_one(database, monkeypatch):
    seed("5")
    fake_api(monkeypatch, 0)
    write = Mock()
    monkeypatch.setattr(users, "fill_missing_details", write)
    with pytest.raises(backfill.BulkResponseError, match="user 1"):
        backfill.run_backfill(**{**APPLY, "max_user_id": None})
    write.assert_not_called()


def test_junk_ids_are_skipped_without_requests(database, monkeypatch):
    seed("1", "abc", "007", "2000", "2", "78 8633")
    request = mock_response(monkeypatch, [{"user_id": 1, "age": 30, "gender": "F"},
                                          {"user_id": 2, "age": 40, "gender": "M"}])
    stats = backfill.run_backfill(**APPLY)
    request.assert_called_once()
    assert request.call_args.args[0].full_url.endswith("ids=1,2")
    assert stats.candidates_processed == 6
    assert stats.ids_skipped_noncanonical == 3
    assert stats.ids_skipped_out_of_range == 1
    assert stats.rows_updated == 2
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["007", "2000", "78 8633", "abc"]

    request.reset_mock()
    stats = backfill.run_backfill(**APPLY)
    request.assert_not_called()
    assert stats.candidates_processed == 4 and stats.api_requests == 0


def test_not_found_page_is_split_to_isolate_unknown_ids(database, monkeypatch):
    seed("1", "2", "3", "4")
    urls = []

    def request(http_request, timeout):
        ids = http_request.full_url.split("ids=", 1)[1].split(",")
        urls.append(ids)
        if "3" in ids:
            raise not_found_error()
        return BytesIO(json.dumps([{"user_id": int(i), "age": 20 + int(i)} for i in ids]).encode())

    monkeypatch.setattr(backfill, "urlopen", request)
    stats = backfill.run_backfill(**APPLY)
    assert urls == [["1", "2", "3", "4"], ["1", "2"], ["3", "4"], ["3"], ["4"]]
    assert stats.api_requests == 5 and stats.api_retry_attempts == 0
    assert stats.batches_split == 2
    assert stats.missing_users == 1
    assert stats.rows_updated == 3
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["3"]
    assert users.get("4").age == 24


def test_apply_candidate_limit_and_report_counts(database, monkeypatch):
    seed("1", "2", "3", "4", "5")

    def lookup(page, **kwargs):
        if page == ["1", "2"]:
            # Simulate a serving write while HTTP is in progress.
            users.update("1", age=50)
            return backfill.BulkAges({"1": 20}, 1, 0)
        assert page == ["3"]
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
    assert users.get("1").age == 50
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["2", "3", "4", "5"]


@pytest.mark.parametrize("status", [401, 403, 429, 503, None])
def test_api_failure_stops_scan_without_disclosing_error(database, monkeypatch, caplog, status):
    seed("1", "2")
    error = (HTTPError("https://users.example/private-id", status, "private-body", {}, None)
             if status else TimeoutError("private-body"))
    request = Mock(side_effect=error)
    monkeypatch.setattr(backfill, "urlopen", request)
    with caplog.at_level("INFO"), pytest.raises(type(error)):
        backfill.run_backfill(batch_size=1, api_retries=0, **APPLY)
    request.assert_called_once()
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["1", "2"]
    assert '"failed_batches": 1' in caplog.text
    assert "private-" not in caplog.text


def test_systemic_response_error_stops_without_partial_update(database, monkeypatch):
    seed("1", "2", "3")
    request = mock_response(monkeypatch, [
        {"user_id": 1, "age": 25}, {"user_id": 99, "age": 30},
    ])
    with pytest.raises(backfill.BulkResponseError):
        backfill.run_backfill(batch_size=2, **APPLY)
    request.assert_called_once()
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["1", "2", "3"]


def test_write_failure_stops_after_committed_page_and_rerun_is_safe(database, monkeypatch):
    seed("1", "2", "3")
    fetch = Mock(side_effect=lambda page, **kwargs: backfill.BulkAges(
        {page[0]: 25}, 0, 0, details={page[0]: {"gender": "F"}}))
    monkeypatch.setattr(backfill, "fetch_bulk_ages", fetch)
    fill = users.fill_missing_details

    def write(ages, details):
        if "1" in ages:
            return fill(ages, details)
        raise RuntimeError("write failure")

    with monkeypatch.context() as failing:
        failing.setattr(users, "fill_missing_details", write)
        with pytest.raises(RuntimeError, match="write failure"):
            backfill.run_backfill(batch_size=1, **APPLY)

    assert users.get("1").age == 25
    assert [call.args[0] for call in fetch.call_args_list] == [["1"], ["2"]]
    fetch.reset_mock()
    assert backfill.run_backfill(batch_size=1, **APPLY).rows_updated == 2
    assert [call.args[0] for call in fetch.call_args_list] == [["2"], ["3"]]
    assert users.get("1").age == 25


@pytest.mark.parametrize("argv", [
    ["--apply", "--max-user-id", "1000"],
    ["--verify-api", "--max-user-id", "0"],
])
def test_cli_requires_contract_confirmation_and_valid_max_id_before_access(monkeypatch, argv):
    read = Mock()
    monkeypatch.setattr(users, "list_unfetched_ids", read)
    monkeypatch.setenv("USER_LOOKUP_URL_TEMPLATE", URL_TEMPLATE)
    monkeypatch.setattr("sys.argv", ["backfill_user_ages", *argv])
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
    seed("1", "2")
    response = Mock(side_effect=[failure, BytesIO(b'[{"user_id":1,"age":21}]')])
    monkeypatch.setattr(backfill, "urlopen", response)
    stats = backfill.run_backfill(batch_size=1, limit=1, **APPLY)
    assert response.call_count == 2
    assert response.call_args_list[0].args[0].full_url == response.call_args_list[1].args[0].full_url
    assert stats.api_requests == 2
    assert stats.api_retry_attempts == stats.candidates_processed == stats.rows_updated == 1
    clock.sleep.assert_called_once_with(1.0)
    assert users.get("2").age is None


def test_retry_exhaustion_fails_batch_and_reports_attempts(database, monkeypatch, clock, caplog):
    seed("1", "2")
    request = Mock(side_effect=TimeoutError("private-id"))
    monkeypatch.setattr(backfill, "urlopen", request)
    with caplog.at_level("INFO"), pytest.raises(TimeoutError):
        backfill.run_backfill(batch_size=1, **APPLY)
    assert request.call_count == 3
    assert [call.args[0] for call in clock.sleep.call_args_list] == [1.0, 2.0]
    assert users.list_missing_age_ids(cutoff=CUTOFF) == ["1", "2"]
    assert '"api_requests": 3' in caplog.text
    assert '"api_retry_attempts": 2' in caplog.text
    assert '"failed_batches": 1' in caplog.text
    assert '"candidates_processed": 0' in caplog.text
    assert "private-id" not in caplog.text


@pytest.mark.parametrize(("header", "expected"), [("7", 7), ("300", 30), ("invalid", 1)])
def test_rate_limit_retry_after_is_bounded(database, monkeypatch, clock, header, expected):
    seed("1")
    error = HTTPError("https://users.example", 429, "slow down", {"Retry-After": header}, None)
    request = Mock(side_effect=[error, BytesIO(b"[]")])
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
    seed("1")
    request = Mock(side_effect=HTTPError("https://users.example", status, "error", {}, None))
    monkeypatch.setattr(backfill, "urlopen", request)
    with pytest.raises(HTTPError):
        backfill.run_backfill(**APPLY)
    request.assert_called_once()
    clock.sleep.assert_not_called()


def test_retry_and_next_page_share_request_pacing(database, monkeypatch, clock, caplog):
    seed("1", "2")
    starts = []

    def request(*args, **kwargs):
        starts.append(clock.monotonic())
        clock.sleep(0.25)  # Simulated request latency.
        if len(starts) == 1:
            raise TimeoutError()
        return BytesIO(b"[]")

    monkeypatch.setattr(backfill, "urlopen", request)
    with caplog.at_level("INFO"):
        stats = backfill.run_backfill(batch_size=1, max_requests_per_second=0.5, **APPLY)
    assert starts == [10.0, 12.0, 14.0]
    assert stats.api_request_seconds == 0.75
    assert stats.api_requests == 3 and stats.api_retry_attempts == 1
    assert '"average_api_latency_seconds": 0.25' in caplog.text
    assert '"users_per_second": 0.47' in caplog.text


def test_verify_api_cli_reports_counts_and_does_not_write(database, monkeypatch, caplog):
    seed("4242001", "4242002", "4242003")
    request = mock_response(monkeypatch, [
        {"user_id": 4242001, "age": 9876543, "occupation": "private-occupation"},
        {"user_id": 4242002, "age": True},
    ])
    monkeypatch.setenv("USER_BULK_LOOKUP_URL_TEMPLATE", URL_TEMPLATE)
    monkeypatch.setenv("USER_API_BEARER_TOKEN", "private-token")
    monkeypatch.setattr("sys.argv", ["backfill_user_ages", "--verify-api", "--limit", "2",
                                     "--max-user-id", "9999999"])
    write = Mock()
    monkeypatch.setattr(users, "fill_missing_details", write)
    with caplog.at_level("INFO"):
        assert backfill.main() == 0
    write.assert_not_called()
    request.assert_called_once()
    assert "envelope=array matched_records=2" in caplog.text
    assert '"ages_retrieved": 1' in caplog.text
    assert '"invalid_ages": 1' in caplog.text
    assert '"average_api_latency_seconds":' in caplog.text
    assert "private-" not in caplog.text and "9876543" not in caplog.text
    assert "4242" not in caplog.text


def test_verify_api_malformed_response_diagnostics_are_sanitized(database, monkeypatch, caplog):
    seed("4242001")
    request = mock_response(monkeypatch, [{"user_id": 4242999, "age": 8134672}])
    monkeypatch.setenv("USER_BULK_LOOKUP_URL_TEMPLATE", URL_TEMPLATE)
    monkeypatch.setattr("sys.argv", ["backfill_user_ages", "--verify-api",
                                     "--max-user-id", "9999999"])
    write = Mock()
    monkeypatch.setattr(users, "fill_missing_details", write)
    with caplog.at_level("INFO"):
        assert backfill.main() == 1
    request.assert_called_once()
    write.assert_not_called()
    assert "response identity was not requested" in caplog.text
    assert "4242" not in caplog.text and "8134672" not in caplog.text


def test_verify_api_enforces_candidate_cap(database, monkeypatch):
    seed(*(str(n) for n in range(10, 31)))
    request = mock_response(monkeypatch, [])
    stats = backfill.run_backfill(verify_api=True, url_template=URL_TEMPLATE, max_user_id=1000)
    assert stats.candidates_processed == 20
    request.assert_called_once()
    with pytest.raises(ValueError, match="cannot exceed 20"):
        backfill.run_backfill(verify_api=True, limit=21, url_template=URL_TEMPLATE,
                              max_user_id=1000)
    request.assert_called_once()


def test_age_validation_rejects_float_and_accepts_decimal_string(monkeypatch):
    mock_response(monkeypatch, [
        {"user_id": 1, "age": "001"},
        {"user_id": 2, "age": 20.0},
        {"user_id": 3, "age": "20.0"},
    ])
    result = backfill.fetch_bulk_ages(["1", "2", "3"], url_template=URL_TEMPLATE)
    assert result.ages == {"1": 1}
    assert result.invalid_ages == 2


DETAILS = {"occupation": "writer", "gender": "F",
           "self_description_likes": "space", "self_description_dislikes": "gore"}


def test_clean_details_checks_each_field_on_its_own():
    record = {"user_id": 1, "age": 30, "occupation": "x" * 256, "gender": "F",
              "self_description_likes": "nul\x00char", "self_description_dislikes": 7,
              "unrelated": "ignored"}
    assert users.clean_details(record) == ({"gender": "F"}, 3)
    assert users.clean_details({"gender": None, "occupation": ""}) == ({"occupation": ""}, 0)
    assert users.clean_details(DETAILS) == (DETAILS, 0)


def test_unfetched_selection_skips_users_with_any_stored_detail(database):
    seed("no-age")
    users.create(user_id="age-only", age=30, first_seen=CUTOFF)
    users.create(user_id="partial", age=30, gender="M", first_seen=CUTOFF)
    users.create(user_id="details-no-age", gender="M", first_seen=CUTOFF)
    users.create(user_id="complete", age=30, first_seen=CUTOFF, **DETAILS)
    assert users.list_unfetched_ids(cutoff=CUTOFF) == ["age-only", "details-no-age", "no-age"]
    assert users.list_unfetched_ids(cutoff=CUTOFF, after="age-only", limit=1) == ["details-no-age"]


def test_detail_fill_only_writes_null_columns(database):
    users.create(user_id="a", age=50, gender="M", first_seen=CUTOFF)
    seed("b")
    users.create(user_id="c", age=40, first_seen=CUTOFF, **DETAILS)
    changed = users.fill_missing_details(
        {"a": 20, "b": 21, "c": 22},
        {"a": DETAILS, "b": {"gender": "F"}, "c": {"occupation": "other"}, "absent": DETAILS},
    )
    assert changed == 2  # c had nothing NULL to fill; absent has no row.
    a, b, c = users.get("a"), users.get("b"), users.get("c")
    assert (a.age, a.gender, a.occupation, a.self_description_likes) == (50, "M", "writer", "space")
    assert (b.age, b.gender, b.occupation) == (21, "F", None)
    assert (c.age, c.occupation) == (40, "writer")
    assert users.fill_missing_details({"a": 1}, {"a": DETAILS}) == 0


@pytest.mark.parametrize("details", [
    {"a": {"gender": "x" * 51}}, {"a": {"gender": 5}}, {"a": {"unknown": "x"}},
    {"a": {"occupation": "nul\x00"}}, {str(i): {"gender": "F"} for i in range(201)},
])
def test_detail_fill_rejects_invalid_batch_before_any_write(database, details):
    seed("a")
    with pytest.raises(ValueError):
        users.fill_missing_details({"a": 25}, details)
    assert users.get("a").age is None


def test_bulk_response_carries_valid_details(monkeypatch):
    mock_response(monkeypatch, [
        {"user_id": 1, "age": 30, **DETAILS},
        {"user_id": 2, "age": 31, "gender": "x" * 51, "occupation": "nurse"},
        {"user_id": 3, "age": 32},
    ])
    result = backfill.fetch_bulk_ages(["1", "2", "3"], url_template=URL_TEMPLATE)
    assert result.ages == {"1": 30, "2": 31, "3": 32}
    assert result.details == {"1": DETAILS, "2": {"occupation": "nurse"}}
    assert result.invalid_details == 1


def test_backfill_fills_details_for_users_that_already_have_an_age(database, monkeypatch):
    users.create(user_id="1", age=50, first_seen=CUTOFF)  # Age from the earlier age-only run.
    users.create(user_id="2", age=60, gender="M", first_seen=CUTOFF)  # Stored by serving.
    seed("3")
    calls = []

    def request(http_request, timeout):
        ids = http_request.full_url.split("ids=", 1)[1].split(",")
        calls.append(ids)
        return BytesIO(json.dumps([{"user_id": int(i), "age": 20, **DETAILS} for i in ids]).encode())

    monkeypatch.setattr(backfill, "urlopen", request)
    stats = backfill.run_backfill(**APPLY)
    assert calls == [["1", "3"]]
    assert stats.rows_updated == 2 and stats.updates_skipped == 0
    assert stats.details_retrieved == dict.fromkeys(users.DETAIL_FIELDS, 2)
    first, third = users.get("1"), users.get("3")
    assert (first.age, first.gender, first.self_description_dislikes) == (50, "F", "gore")
    assert (third.age, third.occupation) == (20, "writer")
    assert users.get("2").occupation is None
    assert backfill.run_backfill(**APPLY).candidates_scanned == 0


def test_verify_api_reports_detail_counts_without_values(database, monkeypatch, caplog):
    seed("4242001", "4242002")
    mock_response(monkeypatch, [
        {"user_id": 4242001, "age": 30, "gender": "private-gender", "occupation": "x" * 300},
        {"user_id": 4242002, "age": 31, "self_description_likes": "private-likes"},
    ])
    monkeypatch.setenv("USER_BULK_LOOKUP_URL_TEMPLATE", URL_TEMPLATE)
    monkeypatch.setattr("sys.argv", ["backfill_user_ages", "--verify-api",
                                     "--max-user-id", "9999999"])
    write = Mock()
    monkeypatch.setattr(users, "fill_missing_details", write)
    with caplog.at_level("INFO"):
        assert backfill.main() == 0
    write.assert_not_called()
    assert ('"details_retrieved": {"occupation": 0, "gender": 1, '
            '"self_description_likes": 1, "self_description_dislikes": 0}') in caplog.text
    assert '"invalid_details": 1' in caplog.text
    assert "private-" not in caplog.text and "4242" not in caplog.text
