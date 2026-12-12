"""Add nullable feedback-policy provenance without rewriting serve history."""
from sqlalchemy import Engine


def migrate(engine: Engine):
    if engine.dialect.name != 'postgresql':
        raise ValueError('Feedback provenance migration requires PostgreSQL')
    with engine.begin() as connection:
        connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        connection.exec_driver_sql("SET LOCAL statement_timeout = '120s'")
        connection.exec_driver_sql('SELECT pg_advisory_xact_lock(739103006)')
        connection.exec_driver_sql('ALTER TABLE recommendation_serves '
                                   'ADD COLUMN IF NOT EXISTS feedback_metadata JSONB')
