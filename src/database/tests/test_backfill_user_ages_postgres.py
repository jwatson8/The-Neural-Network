"""Age update races on an opt-in, disposable Unix-socket PostgreSQL cluster."""

import os
import subprocess
import tempfile
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import URL, event, text
from sqlmodel import create_engine

from src.database.interactions import users
from src.database.models import User

CUTOFF = datetime(2020, 1, 1, tzinfo=UTC)


@pytest.fixture(scope="module")
def postgres():
    bin_dir = os.getenv("TEST_POSTGRES_BIN_DIR")
    if not bin_dir:
        pytest.skip("set TEST_POSTGRES_BIN_DIR for a disposable local PostgreSQL cluster")
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}

    def command(binary, *args):
        subprocess.run([str(Path(bin_dir) / binary), *args], env=env, check=True,
                       text=True, capture_output=True, timeout=25)

    # Keep the socket path below macOS's Unix-domain socket path limit.
    with tempfile.TemporaryDirectory(prefix="agepg-", dir="/tmp") as directory:
        root = Path(directory)
        data = root / "data"
        socket_dir = root / "socket"
        socket_dir.mkdir()
        command("initdb", "-D", str(data), "-U", "agetest", "--auth=trust", "--no-locale",
                "--encoding=UTF8")
        command("pg_ctl", "-D", str(data), "-l", str(root / "postgres.log"),
                "-o", f'-F -h "" -k "{socket_dir}"', "-w", "-t", "10", "start")
        try:
            engine = create_engine(
                URL.create("postgresql+psycopg", username="agetest", database="postgres",
                           port=5432, query={"host": str(socket_dir)}),
                connect_args={"connect_timeout": 5, "options": "-c statement_timeout=10000"},
                isolation_level="READ COMMITTED",
            )
            try:
                User.__table__.create(engine)
                yield engine
            finally:
                engine.dispose()
        finally:
            command("pg_ctl", "-D", str(data), "-m", "immediate", "-w", "-t", "10", "stop")


@pytest.mark.parametrize("hold_lock", [False, True], ids=["committed", "blocked"])
def test_postgres_age_backfill_preserves_concurrent_write(postgres, monkeypatch, hold_lock):
    monkeypatch.setattr("src.database.database.get_engine", lambda: postgres)
    user_id = "blocked-user" if hold_lock else "committed-user"
    users.create(user_id=user_id, first_seen=CUTOFF)
    assert users.list_missing_age_ids(cutoff=CUTOFF) == [user_id]

    update_age = text("UPDATE users SET age = 45 WHERE user_id = :user_id")
    if hold_lock:
        backfill_pid = Future()

        def observe_update(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith("UPDATE users") and "RETURNING" in statement:
                backfill_pid.set_result(conn.connection.driver_connection.info.backend_pid)

        event.listen(postgres, "before_cursor_execute", observe_update)
        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                with postgres.begin() as writer:
                    writer.execute(update_age, {"user_id": user_id})
                    writer_pid = writer.scalar(text("SELECT pg_backend_pid()"))
                    backfill = executor.submit(users.fill_missing_ages, {user_id: 25})
                    pid = backfill_pid.result(timeout=4)
                    deadline = time.monotonic() + 4
                    while time.monotonic() < deadline:
                        blockers = writer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": pid})
                        if writer_pid in blockers:
                            break
                        time.sleep(0.01)
                    else:
                        pytest.fail("backfill did not wait on the writer's row lock")
                assert backfill.result(timeout=4) == 0
        finally:
            event.remove(postgres, "before_cursor_execute", observe_update)
    else:
        with postgres.begin() as writer:
            writer.execute(update_age, {"user_id": user_id})
        assert users.fill_missing_ages({user_id: 25}) == 0

    assert users.get(user_id).age == 45
