"""The PostgreSQL database that tests and benchmarks create and drop tables in.

They drop tables by name, including Django's own ``auth_*`` and
``django_content_type``, so they must never share a database with anything else.
"""

import os

REQUIRED_PREFIX = "stochelo"
MAINTENANCE_DATABASE = "postgres"


def get_postgres_test_database() -> str:
    """Return the database to use, refusing one that may hold other data."""
    return require_own_database(os.environ.get("PGDATABASE") or "stochelo_test")


def require_own_database(name: str) -> str:
    if not name.startswith(REQUIRED_PREFIX):
        raise RuntimeError(
            f"Database {name!r} may hold other data, and these tests drop tables. "
            f"Unset PGDATABASE to use 'stochelo_test', or name a database that starts "
            f"with {REQUIRED_PREFIX!r}."
        )
    return name


def create_postgres_test_database() -> None:
    """Create the test database when a server is reachable and it is missing."""
    try:
        import psycopg
        from psycopg import sql
    except ImportError:
        return
    try:
        connection = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            dbname=MAINTENANCE_DATABASE,
            connect_timeout=2,
            autocommit=True,
        )
    except psycopg.OperationalError:
        return
    with connection:
        try:
            connection.execute(
                sql.SQL("CREATE DATABASE {}").format(
                    sql.Identifier(POSTGRES_TEST_DATABASE)
                )
            )
        except psycopg.errors.DuplicateDatabase:
            pass


POSTGRES_TEST_DATABASE = get_postgres_test_database()
os.environ["PGDATABASE"] = POSTGRES_TEST_DATABASE
create_postgres_test_database()
