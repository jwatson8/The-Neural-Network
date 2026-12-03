"""Add US movie certifications to an existing PostgreSQL catalog, idempotently."""
import argparse
from pathlib import Path

from sqlalchemy import Engine


def migrate(engine: Engine) -> None:
    if engine.dialect.name != "postgresql":
        raise ValueError("Movie certification migration requires PostgreSQL")
    statements = Path(__file__).with_suffix('.sql').read_text(encoding='utf-8').split('\n-- next\n')
    with engine.begin() as connection:
        for statement in statements:
            connection.exec_driver_sql(statement)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', required=True)
    parser.parse_args()
    from src.database.database import get_engine
    migrate(get_engine())


if __name__ == '__main__':
    main()
