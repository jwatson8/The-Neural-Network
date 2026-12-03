"""Exercise the legacy catalog migration twice in an isolated CI PostgreSQL schema."""
import os
from uuid import uuid4

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from src.database.database import get_engine
from src.database.migrations.add_movie_certifications import migrate


def main():
    if os.getenv('CI_CERTIFICATION_SMOKE') != '1':
        raise RuntimeError('This check is restricted to the isolated CI database')
    server = get_engine()
    schema = 'certification_ci_' + uuid4().hex
    with server.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    engine = create_engine(server.url, connect_args={'options': f'-csearch_path={schema}'})
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql('CREATE TABLE movies (movie_id VARCHAR(255) PRIMARY KEY, '
                                      'title VARCHAR(500) NOT NULL, license_cost NUMERIC(16,10))')
            connection.exec_driver_sql("INSERT INTO movies VALUES ('legacy','Preserved title',0.25)")
        migrate(engine)
        migrate(engine)
        columns = {column['name'] for column in inspect(engine).get_columns('movies')}
        assert {'us_certification', 'certification_source', 'certification_checked_at'} <= columns
        with engine.connect() as connection:
            row = connection.execute(text('SELECT * FROM movies')).mappings().one()
            assert row['title'] == 'Preserved title' and float(row['license_cost']) == .25
            assert row['us_certification'] is None and row['certification_checked_at'] is None
        for value in ('G', 'PG', 'PG-13', 'R', 'NC-17', None):
            with engine.begin() as connection:
                connection.execute(text('UPDATE movies SET us_certification=:value'), {'value': value})
        try:
            with engine.begin() as connection:
                connection.exec_driver_sql("UPDATE movies SET us_certification='not a certificate'")
        except IntegrityError:
            pass
        else:
            raise AssertionError('Database accepted an invalid certification')
        print('PASS legacy movie migration: repeatable, data preserved, certification constraint enforced')
    finally:
        engine.dispose()
        with server.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')


if __name__ == '__main__':
    main()
