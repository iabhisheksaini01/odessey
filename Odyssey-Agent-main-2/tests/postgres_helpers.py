import secrets
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from local_stack import ENV_FILE, read_env_file
from psycopg import sql
from psycopg.conninfo import make_conninfo

HOST = "127.0.0.1"
PORT = 5432


def _conninfo(dbname: str, user: str, password: str) -> str:
    return make_conninfo(
        host=HOST, port=PORT, dbname=dbname, user=user, password=password, connect_timeout=5
    )


def superuser_conninfo(dbname: str = "postgres") -> str:
    return _conninfo(dbname, "postgres", read_env_file(ENV_FILE)["POSTGRES_SUPERUSER_PASSWORD"])


# A database per test, owned by the app role, so tests never see each other's ledger rows and
# never touch the real urmp database.
@contextmanager
def scratch_database() -> Iterator[str]:
    name = f"urmp_test_{secrets.token_hex(6)}"
    password = read_env_file(ENV_FILE)["URMP_DB_PASSWORD"]
    with psycopg.connect(superuser_conninfo(), autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} OWNER urmp").format(sql.Identifier(name)))
    # The admin step deploy/local/postgres/init does for urmp, as on a managed database: the app
    # role cannot create extensions.
    with psycopg.connect(superuser_conninfo(name), autocommit=True) as admin:
        admin.execute("CREATE EXTENSION IF NOT EXISTS vector")
    try:
        yield _conninfo(name, "urmp", password)
    finally:
        with psycopg.connect(superuser_conninfo(), autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )
