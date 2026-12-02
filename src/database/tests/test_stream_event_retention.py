"""Rolling stream_events retention: what is purged, and what must survive it."""

import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable
from sqlmodel import Session, SQLModel, create_engine, select

from src.database.interactions import stream_events
from src.database.models import LicensingCost, Movie, StreamEvent, User, UserMovieHistory
from src.database.retention import (
    DEFAULT_RETENTION_DAYS,
    MINIMUM_RETENTION_DAYS,
    purge_stream_events,
    retention_cutoff,
    retention_days,
)

MIGRATION_SQL = (
    Path(__file__).resolve().parents[1] / "migrations" / "add_stream_event_retention_schema.sql"
)


class StreamEventRetentionTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        event.listen(
            self.engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON")
        )
        SQLModel.metadata.create_all(self.engine)
        engine_patch = patch("src.database.database.get_engine", return_value=self.engine)
        engine_patch.start()
        self.addCleanup(engine_patch.stop)
        self.addCleanup(self.engine.dispose)
        self.now = datetime.now(UTC)
        with Session(self.engine) as session:
            session.add(User(user_id="1"))
            session.add(Movie(movie_id="m1", title="Movie", license_cost=Decimal("0.5")))
            session.commit()

    def _watch(self, minutes_ago, minute_index=0):
        return stream_events.create(
            user_id="1", event_type="watch", movie_id="m1", minute_index=minute_index,
            event_time=self.now - timedelta(minutes=minutes_ago),
        )

    def _age(self, event_ids, days):
        with Session(self.engine) as session:
            for event_id in event_ids:
                row = session.get(StreamEvent, event_id)
                row.stored_at = self.now - timedelta(days=days)
                session.add(row)
            session.commit()

    def test_purges_only_rows_stored_before_cutoff_across_batches(self):
        old = [self._watch(60 - minute, minute).event_id for minute in range(5)]
        recent = [self._watch(10 - minute, minute + 5).event_id for minute in range(2)]
        self._age(old, days=DEFAULT_RETENTION_DAYS + 1)

        deleted = purge_stream_events(self.engine, cutoff=retention_cutoff(self.now), batch_size=2)

        self.assertEqual(deleted, 5)
        with Session(self.engine) as session:
            remaining = set(session.exec(select(StreamEvent.event_id)).all())
        self.assertEqual(remaining, set(recent))
        self.assertEqual(purge_stream_events(self.engine, cutoff=retention_cutoff(self.now)), 0)

    def test_charge_and_history_survive_purge_of_their_source_event(self):
        watch = self._watch(30)
        self._age([watch.event_id], days=DEFAULT_RETENTION_DAYS + 1)

        self.assertEqual(purge_stream_events(self.engine, cutoff=retention_cutoff(self.now)), 1)

        with Session(self.engine) as session:
            self.assertIsNone(session.get(StreamEvent, watch.event_id))
            charges = session.exec(select(LicensingCost)).all()
            self.assertEqual([charge.source_event_id for charge in charges], [watch.event_id])
            self.assertIsNotNone(session.get(UserMovieHistory, ("1", "m1")))

    def test_replayed_purged_watch_does_not_charge_twice(self):
        watch = self._watch(30)
        self._age([watch.event_id], days=DEFAULT_RETENTION_DAYS + 1)
        purge_stream_events(self.engine, cutoff=retention_cutoff(self.now))

        stream_events.create_many([dict(
            event_id=watch.event_id, user_id="1", event_type="watch", movie_id="m1",
            minute_index=0, event_time=watch.event_time,
        )])

        with Session(self.engine) as session:
            self.assertEqual(len(session.exec(select(LicensingCost)).all()), 1)

    def test_retention_days_defaults_and_rejects_unsafe_values(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(retention_days(), DEFAULT_RETENTION_DAYS)
        with patch.dict("os.environ", {"STREAM_EVENTS_RETENTION_DAYS": "7"}):
            self.assertEqual(retention_days(), 7)
        for value in (MINIMUM_RETENTION_DAYS - 1, 0, -4, "four", ""):
            with self.subTest(value=value), self.assertRaises(ValueError):
                retention_days(value)
        self.assertEqual(retention_cutoff(self.now, 5), self.now - timedelta(days=5))

    def test_schema_has_no_source_event_foreign_key_or_single_column_event_indexes(self):
        ddl = str(CreateTable(LicensingCost.__table__).compile(dialect=postgresql.dialect()))
        self.assertNotIn("REFERENCES stream_events", ddl)
        self.assertIn("UNIQUE (source_event_id)", ddl)
        index_names = {index.name for index in StreamEvent.__table__.indexes}
        self.assertEqual(
            index_names,
            {"ix_stream_events_user_event_time", "ix_stream_events_event_time",
             "ix_stream_events_stored_at"},
        )

    def test_migration_drops_the_same_objects_idempotently(self):
        sql = MIGRATION_SQL.read_text(encoding="utf-8")
        for statement in (
            "DROP CONSTRAINT IF EXISTS licensing_costs_source_event_id_fkey",
            "DROP INDEX IF EXISTS ix_stream_events_user_id",
            "DROP INDEX IF EXISTS ix_stream_events_event_type",
            "DROP INDEX IF EXISTS ix_stream_events_movie_id",
            "ALTER TABLE IF EXISTS stream_events SET",
        ):
            self.assertIn(statement, sql)


if __name__ == "__main__":
    unittest.main()
