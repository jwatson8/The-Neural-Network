"""Verify an existing serve table gains nullable provenance and retains rows."""
import os
from uuid import uuid4
from sqlalchemy import create_engine, text
from src.database.database import get_engine
from src.database.migrations.add_feedback_metadata import migrate


def main():
    if os.getenv('CI_FEEDBACK_SMOKE') != '1':
        raise RuntimeError('Isolated CI only')
    server = get_engine()
    schema = 'feedback_ci_' + uuid4().hex
    with server.begin() as c:
        c.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    engine = create_engine(server.url, connect_args={'options': f'-csearch_path={schema}'})
    try:
        with engine.begin() as c:
            c.exec_driver_sql('CREATE TABLE recommendation_serves (request_id UUID PRIMARY KEY, note TEXT)')
            c.execute(text('INSERT INTO recommendation_serves VALUES (:id, :note)'),
                      {'id': uuid4(), 'note': 'preserve'})
        migrate(engine)
        migrate(engine)
        with engine.begin() as c:
            row = c.execute(text('SELECT * FROM recommendation_serves')).mappings().one()
            assert row['note'] == 'preserve' and row['feedback_metadata'] is None
            c.exec_driver_sql('''UPDATE recommendation_serves SET feedback_metadata='{"applied":true}'::jsonb''')
            assert c.execute(text("SELECT feedback_metadata->>'applied' FROM recommendation_serves")).scalar() == 'true'
        print('PASS feedback metadata legacy upgrade: idempotent, rows preserved, JSON provenance writable')
    finally:
        engine.dispose()
        with server.begin() as c:
            c.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')


if __name__ == '__main__':
    main()
