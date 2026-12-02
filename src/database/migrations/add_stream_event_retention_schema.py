"""Drop the stream_events constraints/indexes that block or bloat rolling retention."""

import argparse
from pathlib import Path

from sqlalchemy import Engine

SQL_PATH = Path(__file__).with_suffix(".sql")


def migrate(engine: Engine) -> None:
    """Remove the licensing FK and unneeded indexes; tune autovacuum. Idempotent."""
    if engine.dialect.name != "postgresql":
        raise ValueError("Stream event retention migration requires PostgreSQL")
    statements = SQL_PATH.read_text(encoding="utf-8").split("\n-- next\n")
    with engine.begin() as connection:
        for statement in statements:
            connection.exec_driver_sql(statement)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", required=True)
    parser.parse_args()
    from src.database.database import get_engine

    migrate(get_engine())


if __name__ == "__main__":
    main()
