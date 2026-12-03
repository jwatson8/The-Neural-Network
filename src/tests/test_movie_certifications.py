"""Content-certification enrichment is bounded, conservative, and replay-safe."""
from datetime import UTC, datetime
from decimal import Decimal
import io
import json
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from pydantic import ValidationError
import pytest
from sqlalchemy import update
from sqlmodel import Session, SQLModel, create_engine

from src.catalog.backfill import backfill_pass, main, status
from src.catalog.certifications import MovieAPI, LookupFailure, extract_us_certification, lookup_template
from src.database.interactions import movies
from src.database.models import Movie
from src.database.schemas import MovieCreate, MovieUpdate

NOW = datetime(2026, 12, 2, 12, tzinfo=UTC)


def payload(identifier='m', *ratings, country='US'):
    return {'id': identifier, 'release_dates': {'results': [
        {'iso_3166_1': country, 'release_dates': [{'certification': r} for r in ratings]}]}}


@pytest.mark.parametrize('ratings, expected', [
    (('G', '', 'G'), 'G'), (('PG', 'R', 'PG-13'), 'R'), (('R', 'NC-17'), 'NC-17'),
    ((' pg13 ',), 'PG-13'), (('', None), None), (('NR',), None),
    (('PG', 'Unrated'), None), (('R', 'NR'), 'R'), (('NC17',), 'NC-17'),
])
def test_extracts_conservative_us_certifications(ratings, expected):
    assert extract_us_certification(payload('m', *ratings)) == expected


def test_no_country_or_certification_is_not_inferred_safe_from_other_fields():
    assert extract_us_certification({'adult': False, 'vote_average': 9.5, 'genres': ['Family']}) is None
    assert extract_us_certification(payload('m', 'G', country='CA')) is None
    movie = payload('m', 'PG-13')
    movie['release_dates']['results'].extend(payload('m', 'R', country='GB')['release_dates']['results'])
    assert extract_us_certification(movie) == 'PG-13'


@pytest.mark.parametrize('dates', ['malformed', {'results': None}, {'results': [{'iso_3166_1': 'US', 'release_dates': 'R'}]}])
def test_malformed_release_metadata_is_not_a_successful_unknown_lookup(dates):
    with pytest.raises(ValueError):
        extract_us_certification({'release_dates': dates})


def test_bulk_api_matches_ids_not_response_order_and_preserves_plus():
    identifiers = ['toy+story+1995', 'trainspotting+1996']
    opener = Mock(return_value=io.BytesIO(json.dumps([payload(identifiers[1], 'R'), payload(identifiers[0], 'G')]).encode()))
    api = MovieAPI('http://course.test/movie/{movie_ids}', opener=opener)
    result = api.fetch(identifiers)
    assert extract_us_certification(result[identifiers[0]]) == 'G'
    assert opener.call_args.args[0].full_url.endswith('/movie/toy%2Bstory%2B1995,trainspotting%2B1996')


@pytest.mark.parametrize('response', [[payload('other', 'G')], [payload('m', 'G'), payload('m', 'R')], {'message': 'error'}])
def test_unexpected_or_duplicate_api_ids_are_rejected(response):
    api = MovieAPI('http://course.test/movie/{movie_ids}', opener=Mock(return_value=io.BytesIO(json.dumps(response).encode())))
    with pytest.raises(ValueError):
        api.fetch(['m'])


def test_omitted_bulk_record_gets_a_single_lookup_without_changing_existing_mapping():
    api = MovieAPI('http://course.test/movie/{movie_ids}', sleeper=lambda _: None)
    with patch.object(api, '_request', side_effect=[[payload('a', 'G')], payload('b', 'R')]) as request:
        result = api.fetch(['a', 'b'])
    assert set(result) == {'a', 'b'}
    assert request.call_args_list[1].args == (['b'],)


def test_rate_limit_is_an_error_not_a_successful_missing_certificate():
    opener = Mock(side_effect=HTTPError('http://course.test', 429, '', {}, io.BytesIO(b'{}')))
    api = MovieAPI('http://course.test/movie/{movie_ids}', opener=opener)
    with pytest.raises(LookupFailure) as error:
        api.fetch(['m'])
    assert error.value.status == 429


def test_not_found_is_unknown_and_other_bad_requests_are_errors():
    missing = HTTPError('http://course.test', 400, '', {}, io.BytesIO(b'{"message":"movie not found"}'))
    api = MovieAPI('http://course.test/movie/{movie_ids}', opener=Mock(side_effect=missing))
    assert api.fetch(['m']) == {'m': None}
    other = HTTPError('http://course.test', 400, '', {}, io.BytesIO(b'{"message":"bad request"}'))
    api = MovieAPI('http://course.test/movie/{movie_ids}', opener=Mock(side_effect=other))
    with pytest.raises(LookupFailure):
        api.fetch(['m'])


def test_template_uses_verified_movie_route_on_existing_api_host(monkeypatch):
    monkeypatch.delenv('MOVIE_LOOKUP_URL_TEMPLATE', raising=False)
    monkeypatch.setenv('USER_LOOKUP_URL_TEMPLATE', 'http://course.test:8080/user/{user_id}')
    assert lookup_template() == 'http://course.test:8080/movie/{movie_ids}'
    monkeypatch.setenv('MOVIE_LOOKUP_URL_TEMPLATE', 'https://other.test/movie/{movie_ids}')
    assert lookup_template() == 'https://other.test/movie/{movie_ids}'
    monkeypatch.setenv('MOVIE_LOOKUP_URL_TEMPLATE', 'http://course.test/movie/')
    with pytest.raises(ValueError):
        lookup_template()


@pytest.fixture
def engine():
    engine = create_engine('sqlite://')
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all([Movie(movie_id=identifier, title='Preserved title', license_cost=Decimal('.25'))
                         for identifier in ['a', 'b', 'c']])
        session.add(Movie(movie_id='known', title='Manual certification', us_certification='R', certification_source='manual'))
        session.commit()
    yield engine
    engine.dispose()


def test_backfill_is_paged_fill_only_and_preserves_unrelated_metadata(engine):
    api = Mock()
    api.fetch.side_effect = lambda ids: {i: payload(i, {'a': 'G', 'b': 'R', 'c': ''}[i]) for i in ids}
    result = backfill_pass(engine, api, batch_size=2, now=NOW)
    assert result == dict(requested=3, updated=3, certified=2, unknown=1, failed=0)
    assert [call.args[0] for call in api.fetch.call_args_list] == [['a', 'b'], ['c']]
    with Session(engine) as session:
        movie = session.get(Movie, 'a')
        assert movie.us_certification == 'G' and movie.certification_source == 'course_api'
        assert movie.title == 'Preserved title' and movie.license_cost == Decimal('.25')
        assert session.get(Movie, 'known').certification_source == 'manual'
    assert status(engine) == dict(total_movies=4, known=3, unknown=1,
                                 by_us_certification={'G': 1, 'R': 2})
    api.reset_mock()
    assert backfill_pass(engine, api, now=NOW)['requested'] == 1
    api.fetch.assert_called_once_with(['c'])  # An explicit rerun retries only the remaining unknown.


def test_failed_lookups_are_not_cached_and_later_batches_continue(engine):
    api = Mock()
    api.fetch.side_effect = [LookupFailure(500), {'b': payload('b', 'R')}, {'c': payload('c', 'G')}]
    result = backfill_pass(engine, api, batch_size=1, now=NOW)
    assert result['failed'] == 1 and result['updated'] == 2
    with Session(engine) as session:
        assert session.get(Movie, 'a').certification_checked_at is None
        assert session.get(Movie, 'a').us_certification is None


def test_rate_limit_pauses_the_pass_and_does_not_cache_errors(engine):
    api = Mock()
    api.fetch.side_effect = LookupFailure(429)
    result = backfill_pass(engine, api, batch_size=1, now=NOW)
    assert result['failed'] == 1 and api.fetch.call_count == 1
    with Session(engine) as session:
        assert session.get(Movie, 'a').certification_checked_at is None


def test_malformed_one_record_does_not_discard_the_valid_record(engine):
    api = Mock()
    api.fetch.return_value = {'a': {'id': 'a', 'release_dates': 'bad'}, 'b': payload('b', 'R')}
    result = backfill_pass(engine, api, limit=2, now=NOW)
    assert result['failed'] == 1 and result['certified'] == 1
    with Session(engine) as session:
        assert session.get(Movie, 'a').certification_checked_at is None


def test_concurrent_manual_change_cannot_be_downgraded(engine):
    def fetch(ids):
        with engine.begin() as connection:
            connection.execute(update(Movie).where(Movie.movie_id == 'a').values(
                us_certification='R', certification_source='manual'))
        return {'a': payload('a', 'PG')}
    backfill_pass(engine, Mock(fetch=fetch), limit=1, now=NOW)
    with Session(engine) as session:
        movie = session.get(Movie, 'a')
        assert movie.us_certification == 'R' and movie.certification_source == 'manual'


def test_bulk_reader_and_crud_support_the_filter_without_api_calls(engine):
    def run(operation):
        with Session(engine, expire_on_commit=False) as session:
            result = operation(session)
            session.commit()
            return result
    with patch.object(movies, 'run', side_effect=run):
        movies.update('a', us_certification='PG-13', certification_source='manual', certification_checked_at=NOW)
        assert movies.get_us_certifications(['a', 'b', 'known', 'absent']) == {'a': 'PG-13', 'b': None, 'known': 'R'}
    with patch.object(movies, 'run', side_effect=AssertionError('Empty lookup must not connect')):
        assert movies.get_us_certifications([]) == {}


def test_input_schemas_reject_fake_certificates_and_naive_evidence_times():
    assert MovieCreate(movie_id='m', title='Movie', us_certification='R').us_certification == 'R'
    for schema, fields in [(MovieCreate, dict(movie_id='m', title='Movie')), (MovieUpdate, {})]:
        with pytest.raises(ValidationError):
            schema(**fields, us_certification='NR')
        with pytest.raises(ValidationError):
            schema(**fields, certification_checked_at=datetime(2026, 12, 2))


def test_default_command_runs_once_prints_results_and_exits(engine, monkeypatch, capsys):
    api = Mock()
    api.fetch.side_effect = lambda ids: {i: payload(i, 'G') for i in ids}
    monkeypatch.setattr('sys.argv', ['backfill'])
    with patch('src.catalog.backfill.get_engine', return_value=engine), \
         patch('src.catalog.backfill.lookup_template', return_value='http://course.test/movie/{movie_ids}'), \
         patch('src.catalog.backfill.MovieAPI', return_value=api):
        with pytest.raises(SystemExit) as result:
            main()
    assert result.value.code == 0
    api.fetch.assert_called_once_with(['a', 'b', 'c'])
    assert json.loads(capsys.readouterr().out)['backfill']['certified'] == 3


def test_default_command_keeps_partial_progress_and_exits_nonzero_on_failure(engine, monkeypatch, capsys):
    api = Mock()
    api.fetch.side_effect = [LookupFailure(500), {'b': payload('b', 'G')}, {'c': payload('c', 'G')}]
    monkeypatch.setattr('sys.argv', ['backfill', '--batch-size', '1'])
    with patch('src.catalog.backfill.get_engine', return_value=engine), \
         patch('src.catalog.backfill.lookup_template', return_value='http://course.test/movie/{movie_ids}'), \
         patch('src.catalog.backfill.MovieAPI', return_value=api):
        with pytest.raises(SystemExit) as result:
            main()
    assert result.value.code == 1
    assert json.loads(capsys.readouterr().out)['backfill']['certified'] == 2


def test_status_command_does_not_call_the_movie_api(engine, monkeypatch, capsys):
    monkeypatch.setattr('sys.argv', ['backfill', '--status'])
    with patch('src.catalog.backfill.get_engine', return_value=engine), \
         patch('src.catalog.backfill.MovieAPI', side_effect=AssertionError('Status called external API')):
        main()
    assert json.loads(capsys.readouterr().out)['unknown'] == 3


@pytest.mark.parametrize('batch, limit', [(0, None), (201, None), (10, 0)])
def test_invalid_backfill_bounds_are_rejected_before_fetching(engine, batch, limit):
    api = Mock()
    with pytest.raises(ValueError):
        backfill_pass(engine, api, batch_size=batch, limit=limit)
    api.fetch.assert_not_called()
