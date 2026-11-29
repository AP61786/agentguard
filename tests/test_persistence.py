"""Persistence: restart survival, schema guarantees, and storage safety."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest

from agentguard import (
    ActionState,
    AgentGuard,
    InvalidConfigError,
    StorageError,
)


def test_records_survive_restart(db_path: Path) -> None:
    first = AgentGuard(db_path)
    first.execute_once("k", "send_email", lambda: {"id": 1})

    second = AgentGuard(db_path)
    record = second.get("k", action="send_email")
    assert record is not None
    assert record.state is ActionState.SUCCEEDED
    assert record.result == {"id": 1}
    assert record.result_available is True


def test_duplicate_is_blocked_after_restart(db_path: Path) -> None:
    calls: list[int] = []
    AgentGuard(db_path).execute_once("k", "send_email", lambda: calls.append(1) or "sent")
    assert AgentGuard(db_path).execute_once("k", "send_email", lambda: calls.append(2)) == "sent"
    assert calls == [1]


def test_database_uses_wal_and_expected_schema_version(db_path: Path) -> None:
    AgentGuard(db_path)
    with closing(sqlite3.connect(db_path)) as connection:
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        user_version = connection.execute("PRAGMA user_version").fetchone()[0]
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert journal_mode.lower() == "wal"
    assert user_version == 1
    assert "actions" in tables


def test_unique_constraint_is_enforced_by_sqlite(db_path: Path) -> None:
    guard = AgentGuard(db_path)
    guard.execute_once("k", "act", lambda: "x")

    with closing(sqlite3.connect(db_path)) as connection, pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
                INSERT INTO actions (
                    id, namespace, action, idempotency_key, fingerprint, state, attempt,
                    created_at, updated_at
                ) VALUES ('manual', 'default', 'act', 'k', 'fp', 'IN_PROGRESS', 1,
                          '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')
                """
        )


def test_sql_special_characters_are_stored_literally(guard: AgentGuard) -> None:
    key = "robert'); DROP TABLE actions; -- üñïçødé"

    guard.execute_once(key, "act", lambda: "safe")

    record = guard.get(key, action="act")
    assert record is not None
    assert record.idempotency_key == key
    assert record.result == "safe"
    assert len(guard.list_actions(limit=10)) == 1


def test_result_is_stored_as_plain_json_not_pickle(guard: AgentGuard, db_path: Path) -> None:
    guard.execute_once("k", "act", lambda: {"b": 2, "a": 1})

    with closing(sqlite3.connect(db_path)) as connection:
        raw = connection.execute("SELECT result_json FROM actions").fetchone()[0]

    assert raw == '{"a":1,"b":2}'
    assert json.loads(raw) == {"a": 1, "b": 2}


def test_timestamps_are_utc(guard: AgentGuard, db_path: Path) -> None:
    guard.execute_once("k", "act", lambda: "x")
    record = guard.get("k", action="act")
    assert record is not None
    assert record.created_at.utcoffset() == timedelta(0)
    assert record.updated_at.utcoffset() == timedelta(0)
    assert record.completed_at is not None
    assert record.completed_at.utcoffset() == timedelta(0)

    with closing(sqlite3.connect(db_path)) as connection:
        raw = connection.execute("SELECT created_at FROM actions").fetchone()[0]
    assert raw.endswith("Z")


def test_record_metadata_is_payload_free(guard: AgentGuard) -> None:
    guard.execute_once("k", "act", lambda: "x")
    record = guard.get("k", action="act")
    assert record is not None
    assert record.metadata.get("created_by") == "agentguard"
    assert len(record.fingerprint) == 64


def test_database_directory_is_created(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "deeper" / "agentguard.db"
    guard = AgentGuard(path)
    guard.execute_once("k", "act", lambda: 1)
    assert path.exists()


def test_missing_parent_without_create_parents_raises(tmp_path: Path) -> None:
    path = tmp_path / "missing" / "agentguard.db"
    with pytest.raises(StorageError):
        AgentGuard(path, create_parent_dirs=False)


def test_corrupt_database_file_raises_storage_error(tmp_path: Path) -> None:
    path = tmp_path / "corrupt.db"
    path.write_bytes(b"this is definitely not a sqlite database" * 20)
    with pytest.raises(StorageError):
        AgentGuard(path)


def test_newer_schema_version_is_refused(db_path: Path) -> None:
    AgentGuard(db_path)
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("PRAGMA user_version = 99")
        connection.commit()

    with pytest.raises(StorageError, match="schema version"):
        AgentGuard(db_path)


@pytest.mark.parametrize("path", [":memory:", "file:agentguard?mode=memory&cache=shared"])
def test_non_file_database_paths_are_rejected(path: str) -> None:
    with pytest.raises(InvalidConfigError):
        AgentGuard(path)


def test_directory_database_path_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(InvalidConfigError):
        AgentGuard(tmp_path)


def test_multiple_guards_share_one_file(db_path: Path) -> None:
    first = AgentGuard(db_path)
    second = AgentGuard(db_path)
    first.execute_once("k", "act", lambda: "one")
    assert second.execute_once("k", "act", lambda: "two") == "one"
