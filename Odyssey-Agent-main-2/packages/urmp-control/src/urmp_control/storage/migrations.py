import re
from dataclasses import dataclass
from importlib.resources import files
from importlib.resources.abc import Traversable

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from urmp_contracts.digest import sha256_digest
from urmp_contracts.errors import MigrationError

# The control plane's own schema and migrations (ADR-029). Deployables do not import each other
# (ADR-001), so this follows urmp_gateway.storage.migrations rather than sharing it; a third
# copy moves both into a shared package.
MIGRATION_FILE = re.compile(r"^(?P<version>\d{4})_(?P<name>[a-z0-9_]+)\.sql$")


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return sha256_digest(self.sql.encode("utf-8"))


def load_migrations(directory: Traversable) -> tuple[Migration, ...]:
    found: dict[int, Migration] = {}
    for entry in directory.iterdir():
        if not entry.name.endswith(".sql"):
            continue
        match = MIGRATION_FILE.match(entry.name)
        if match is None:
            raise MigrationError(f"migration file name {entry.name!r} must be NNNN_name.sql")
        version = int(match["version"])
        if version in found:
            raise MigrationError(f"migration {version:04d} appears twice")
        found[version] = Migration(version, match["name"], entry.read_text(encoding="utf-8"))
    for expected, version in enumerate(sorted(found), start=1):
        if version != expected:
            raise MigrationError(f"migration {expected:04d} is missing")
    return tuple(found[v] for v in sorted(found))


CONTROL_MIGRATIONS = load_migrations(files("urmp_control.storage") / "sql")

_BOOKKEEPING = """
CREATE SCHEMA IF NOT EXISTS control;
CREATE TABLE IF NOT EXISTS control.schema_migrations (
    version    integer PRIMARY KEY,
    name       text NOT NULL,
    checksum   text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
);
"""


# One transaction for the whole run, under an advisory lock taken before any DDL; see the
# gateway's runner for why.
async def apply_migrations(
    conn: AsyncConnection[TupleRow],
    migrations: tuple[Migration, ...] = CONTROL_MIGRATIONS,
) -> list[int]:
    known = {m.version: m for m in migrations}
    applied: list[int] = []
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('urmp.control.migrations'))")
        await conn.execute(_BOOKKEEPING)
        cursor = await conn.execute("SELECT version, checksum FROM control.schema_migrations")
        done = {int(version): str(checksum) for version, checksum in await cursor.fetchall()}
        for version, checksum in sorted(done.items()):
            if version not in known:
                raise MigrationError(f"database has migration {version:04d}, the code does not")
            if known[version].checksum != checksum:
                raise MigrationError(f"migration {version:04d} changed after it was applied")
        for migration in migrations:
            if migration.version in done:
                continue
            await conn.execute(migration.sql.encode("utf-8"))
            await conn.execute(
                "INSERT INTO control.schema_migrations (version, name, checksum)"
                " VALUES (%s, %s, %s)",
                (migration.version, migration.name, migration.checksum),
            )
            applied.append(migration.version)
    return applied
