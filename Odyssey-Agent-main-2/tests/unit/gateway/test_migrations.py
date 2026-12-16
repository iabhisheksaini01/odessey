from pathlib import Path

import pytest
from urmp_contracts.errors import MigrationError
from urmp_gateway.storage.migrations import GATEWAY_MIGRATIONS, Migration, load_migrations

pytestmark = pytest.mark.unit


def write(directory: Path, name: str, sql: str = "SELECT 1;") -> None:
    (directory / name).write_text(sql, encoding="utf-8")


def test_loads_in_version_order(tmp_path: Path) -> None:
    write(tmp_path, "0002_second.sql")
    write(tmp_path, "0001_first.sql")
    assert [(m.version, m.name) for m in load_migrations(tmp_path)] == [(1, "first"), (2, "second")]


def test_ignores_files_that_are_not_sql(tmp_path: Path) -> None:
    write(tmp_path, "0001_first.sql")
    write(tmp_path, "README.md", "notes")
    assert len(load_migrations(tmp_path)) == 1


@pytest.mark.parametrize("name", ["1_first.sql", "0001-first.sql", "0001_First.sql"])
def test_badly_named_sql_file_is_refused(tmp_path: Path, name: str) -> None:
    write(tmp_path, name)
    with pytest.raises(MigrationError, match="name"):
        load_migrations(tmp_path)


def test_gap_in_versions_is_refused(tmp_path: Path) -> None:
    write(tmp_path, "0001_first.sql")
    write(tmp_path, "0003_third.sql")
    with pytest.raises(MigrationError, match="0002"):
        load_migrations(tmp_path)


def test_duplicate_version_is_refused(tmp_path: Path) -> None:
    write(tmp_path, "0001_first.sql")
    write(tmp_path, "0001_again.sql")
    with pytest.raises(MigrationError, match="0001"):
        load_migrations(tmp_path)


def test_checksum_follows_the_sql_text() -> None:
    one = Migration(version=1, name="a", sql="SELECT 1;")
    assert one.checksum == Migration(version=1, name="a", sql="SELECT 1;").checksum
    assert one.checksum != Migration(version=1, name="a", sql="SELECT 2;").checksum


def test_packaged_gateway_migrations_start_with_the_ledger() -> None:
    first = GATEWAY_MIGRATIONS[0]
    assert (first.version, first.name) == (1, "tool_calls")
    assert "gateway.tool_calls" in first.sql
